from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import IntegrityError, models, transaction
from django.db.models import Count, Min, Prefetch, Q, Sum
from django.utils import timezone

from organizations.notification_service import notify_organization

from .models import (
    AllocationRule,
    EncounterAllocation,
    EncounterFinancialRecord,
    FinancialAuditLog,
    PartnerContract,
    PricingRule,
    ServiceAllowance,
    ServiceAllowanceReservation,
    FinanceControlAudit,
    ServicePartnerEarning,
    ServicePartnerAdjustment,
    ServicePartnerCorrectionRequest,
    ServicePartnerSettlementBatch,
    ServicePartnerSettlementItem,
    EncounterSponsorship,
    SponsorshipEvent,
    TreasuryTransfer,
    TreasuryTransferEvent,
    FounderFundedExpense,
    FounderFundedExpenseEvent,
    TreasuryExpenseCategory,
    FinanceServiceCode,
    EncounterChargeComponent,
    HistoricalAssessmentFinance,
    canonical_finance_service_code,
    is_sentinel_treasury_organization,
    OrganizationWallet,
    WalletLedgerEntry,
)


def _service_partner_report_complete(encounter):
    report = getattr(encounter, "structured_report", None)
    if not report or report.report_status not in {"issued", "clinic_issued"}:
        return False
    referral = getattr(encounter, "hospital_referral", None)
    if referral:
        from reports.release_control import is_report_released_to_hospital
        return is_report_released_to_hospital(report, referral)
    return True


@transaction.atomic
def recognize_service_partner_earning(financial_record, trigger_source="financial_capture"):
    """Converge payment and report completion into one immutable partner earning."""
    record = EncounterFinancialRecord.objects.select_for_update(of=("self",)).select_related(
        "encounter", "encounter__service_session",
    ).get(pk=financial_record.pk)
    if record.disposition == record.Disposition.COMPLIMENTARY:
        return None
    encounter = record.encounter
    snapshot = encounter.service_delivery_snapshot or {}
    if (
        not record.financially_releasable
        or record.captured_at is None
        or record.status not in {
            EncounterFinancialRecord.Status.CAPTURED,
            EncounterFinancialRecord.Status.READY_FOR_RELEASE,
            EncounterFinancialRecord.Status.SETTLED,
        }
        or not encounter.service_session_id
        or snapshot.get("provider_type") != "service_partner"
        or not snapshot.get("service_partner_id")
        or not _service_partner_report_complete(encounter)
    ):
        return None
    partner = encounter.service_session.service_partner
    if (
        not partner
        or partner.pk != snapshot.get("service_partner_id")
        or partner.organization_type != "service_partner"
    ):
        return None
    amount = Decimal(str(snapshot.get("camera_team_rate", "0"))).quantize(Decimal("0.01"))
    currency = str(snapshot.get("currency") or "").upper()
    if amount <= 0 or len(currency) != 3:
        return None
    defaults = {
        "service_partner": partner,
        "encounter": encounter,
        "service_session": encounter.service_session,
        "assessment_date": encounter.encounter_date,
        "session_reference": str(snapshot.get("session_reference") or encounter.service_session.session_reference),
        "provider_type": "service_partner",
        "amount": amount,
        "currency": currency,
        "rate_snapshot": {
            "camera_team_rate": str(amount),
            "currency": currency,
            "provider_type": "service_partner",
            "service_partner_id": partner.pk,
            "configuration_version": snapshot.get("configuration_version"),
        },
        "trigger_source": trigger_source,
        "earned_at": timezone.now(),
    }
    try:
        earning, _ = ServicePartnerEarning.objects.get_or_create(
            financial_record=record, defaults=defaults,
        )
    except IntegrityError:
        earning = ServicePartnerEarning.objects.get(financial_record=record)
    return earning


def service_partner_payable_summary(queryset=None):
    qs = queryset if queryset is not None else ServicePartnerEarning.objects.all()
    rows = list(qs.values("service_partner_id", "service_partner__name", "currency").annotate(
        total_earned=Sum("amount"),
        unpaid_assessments=Count("id", filter=Q(status__in=[
            ServicePartnerEarning.Status.AVAILABLE,
            ServicePartnerEarning.Status.SETTLEMENT_PENDING,
        ])),
        oldest_outstanding_date=Min("assessment_date", filter=Q(status__in=[
            ServicePartnerEarning.Status.AVAILABLE,
            ServicePartnerEarning.Status.SETTLEMENT_PENDING,
        ])),
    ).order_by("service_partner__name", "currency"))
    for row in rows:
        adjustments = ServicePartnerAdjustment.objects.filter(
            service_partner_id=row["service_partner_id"], currency=row["currency"],
        )
        posted = adjustments.aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
        carried = adjustments.filter(status=ServicePartnerAdjustment.Status.AVAILABLE).aggregate(
            total=Sum("amount")
        )["total"] or Decimal("0.00")
        row["total_adjustments"] = posted
        row["carried_forward_adjustment"] = carried
        row["total_paid"] = ServicePartnerSettlementBatch.objects.filter(
            service_partner_id=row["service_partner_id"], currency=row["currency"],
            status=ServicePartnerSettlementBatch.Status.PAID,
        ).aggregate(total=Sum("final_amount"))["total"] or Decimal("0.00")
        row["outstanding"] = row["total_earned"] + posted - row["total_paid"]
    return rows


def _partner_audit(action, actor, batch, before, after, metadata=None):
    audit_metadata = {"service_partner_settlement_id": batch.pk if batch else None}
    audit_metadata.update(metadata or {})
    FinanceControlAudit.objects.create(
        action=action, actor=actor, before_state=before, after_state=after,
        metadata=audit_metadata,
    )


@transaction.atomic
def prepare_service_partner_settlement(*, service_partner, assessment_date, actor, session=None):
    earnings = ServicePartnerEarning.objects.select_for_update().filter(
        service_partner=service_partner, assessment_date=assessment_date,
        status=ServicePartnerEarning.Status.AVAILABLE, active_settlement__isnull=True,
    )
    if session is not None:
        earnings = earnings.filter(service_session=session)
    selected = list(earnings.order_by("id"))
    if not selected:
        raise ValidationError("No eligible unpaid earnings exist for this selection.")
    currencies = {item.currency for item in selected}
    if len(currencies) != 1:
        raise ValidationError("A settlement cannot mix currencies.")
    currency = next(iter(currencies))
    adjustments = list(ServicePartnerAdjustment.objects.select_for_update().filter(
        service_partner=service_partner, currency=currency,
        status=ServicePartnerAdjustment.Status.AVAILABLE, active_settlement__isnull=True,
    ).order_by("id"))
    total = sum((item.amount for item in selected), Decimal("0.00")) + sum(
        (item.amount for item in adjustments), Decimal("0.00")
    )
    if total <= 0:
        raise ValidationError("Carried-forward adjustments equal or exceed this day's earnings; no cash settlement was created.")
    batch = ServicePartnerSettlementBatch.objects.create(
        service_partner=service_partner, assessment_date=assessment_date,
        currency=currency, assessment_count=len(selected),
        gross_amount=total, final_amount=total, prepared_by=actor,
    )
    ServicePartnerSettlementItem.objects.bulk_create([
        ServicePartnerSettlementItem(batch=batch, earning=item, amount=item.amount, currency=item.currency)
        for item in selected
    ] + [
        ServicePartnerSettlementItem(batch=batch, adjustment=item, amount=item.amount, currency=item.currency)
        for item in adjustments
    ])
    ServicePartnerEarning.objects.filter(pk__in=[item.pk for item in selected]).update(
        status=ServicePartnerEarning.Status.SETTLEMENT_PENDING, active_settlement=batch,
    )
    ServicePartnerAdjustment.objects.filter(pk__in=[item.pk for item in adjustments]).update(
        status=ServicePartnerAdjustment.Status.SETTLEMENT_PENDING, active_settlement=batch,
    )
    _partner_audit("service_partner_settlement_prepared", actor, batch, {}, {"status": batch.status})
    return batch


@transaction.atomic
def decide_service_partner_settlement(batch, *, actor, approve, reason=""):
    batch = ServicePartnerSettlementBatch.objects.select_for_update().get(pk=batch.pk)
    if batch.status != batch.Status.DRAFT:
        raise ValidationError("Only a draft settlement may be approved or rejected.")
    if batch.prepared_by_id == actor.pk:
        raise ValidationError("The preparer cannot approve or reject this settlement.")
    before = {"status": batch.status}
    now = timezone.now()
    if approve:
        batch.status, batch.approved_by, batch.approved_at = batch.Status.APPROVED, actor, now
        fields = ["status", "approved_by", "approved_at", "updated_at"]
        action = "service_partner_settlement_approved"
    else:
        if not reason.strip():
            raise ValidationError("A rejection reason is required.")
        batch.status, batch.rejected_by, batch.rejected_at = batch.Status.REJECTED, actor, now
        batch.rejection_reason = reason.strip()
        fields = ["status", "rejected_by", "rejected_at", "rejection_reason", "updated_at"]
        ServicePartnerEarning.objects.filter(active_settlement=batch).update(
            status=ServicePartnerEarning.Status.AVAILABLE, active_settlement=None,
        )
        ServicePartnerAdjustment.objects.filter(active_settlement=batch).update(
            status=ServicePartnerAdjustment.Status.AVAILABLE, active_settlement=None,
        )
        action = "service_partner_settlement_rejected"
    batch.save(update_fields=fields)
    _partner_audit(action, actor, batch, before, {"status": batch.status})
    return batch


@transaction.atomic
def cancel_service_partner_settlement(batch, *, actor, reason):
    batch = ServicePartnerSettlementBatch.objects.select_for_update().get(pk=batch.pk)
    if batch.status != batch.Status.DRAFT:
        raise ValidationError("Only a draft settlement may be cancelled.")
    if not reason.strip():
        raise ValidationError("A cancellation reason is required.")
    before = {"status": batch.status}
    batch.status, batch.cancelled_by, batch.cancelled_at = batch.Status.CANCELLED, actor, timezone.now()
    batch.cancellation_reason = reason.strip()
    batch.save(update_fields=["status", "cancelled_by", "cancelled_at", "cancellation_reason", "updated_at"])
    ServicePartnerEarning.objects.filter(active_settlement=batch).update(
        status=ServicePartnerEarning.Status.AVAILABLE, active_settlement=None,
    )
    ServicePartnerAdjustment.objects.filter(active_settlement=batch).update(
        status=ServicePartnerAdjustment.Status.AVAILABLE, active_settlement=None,
    )
    _partner_audit("service_partner_settlement_cancelled", actor, batch, before, {"status": batch.status})
    return batch


@transaction.atomic
def mark_service_partner_settlement_paid(batch, *, actor, payment_date, external_reference, evidence=None):
    batch = ServicePartnerSettlementBatch.objects.select_for_update().get(pk=batch.pk)
    if batch.status == batch.Status.PAID:
        if batch.external_reference == external_reference:
            return batch
        raise ValidationError("This settlement has already been paid.")
    if batch.status != batch.Status.APPROVED:
        raise ValidationError("Only an approved settlement may be marked paid.")
    if not payment_date or not external_reference.strip():
        raise ValidationError("Payment date and external reference are required.")
    before = {"status": batch.status}
    batch.status, batch.paid_by, batch.paid_at = batch.Status.PAID, actor, timezone.now()
    batch.payment_date, batch.external_reference = payment_date, external_reference.strip()
    if evidence is not None:
        batch.payment_evidence = evidence
    batch.save()
    ServicePartnerEarning.objects.filter(active_settlement=batch).update(
        status=ServicePartnerEarning.Status.PAID, paid_at=batch.paid_at,
    )
    ServicePartnerAdjustment.objects.filter(active_settlement=batch).update(
        status=ServicePartnerAdjustment.Status.APPLIED, applied_at=batch.paid_at,
    )
    _partner_audit("service_partner_settlement_paid", actor, batch, before, {"status": batch.status})
    return batch


@transaction.atomic
def request_service_partner_correction(*, earning, amount, reason, actor):
    earning = ServicePartnerEarning.objects.select_for_update().get(pk=earning.pk)
    amount = Decimal(str(amount)).quantize(Decimal("0.01"))
    if amount <= 0 or amount > earning.amount:
        raise ValidationError("Correction amount must be greater than zero and no more than the original earning.")
    reserved = earning.correction_requests.filter(
        status__in=[
            ServicePartnerCorrectionRequest.Status.PENDING,
            ServicePartnerCorrectionRequest.Status.APPROVED,
        ]
    ).aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
    if reserved + amount > earning.amount:
        raise ValidationError("Pending and approved corrections cannot exceed the original earning.")
    if not str(reason or "").strip():
        raise ValidationError("A correction reason is required.")
    correction = ServicePartnerCorrectionRequest.objects.create(
        earning=earning, amount=amount, reason=str(reason).strip(), requested_by=actor,
    )
    _partner_audit(
        "service_partner_correction_requested", actor,
        earning.active_settlement, {},
        {"status": correction.status},
        {"service_partner_correction_id": correction.pk, "earning_id": earning.pk},
    )
    return correction


@transaction.atomic
def decide_service_partner_correction(correction, *, actor, approve, reason=""):
    correction = ServicePartnerCorrectionRequest.objects.select_for_update().select_related(
        "earning", "earning__financial_record", "earning__encounter", "earning__service_partner",
    ).get(pk=correction.pk)
    if correction.status == correction.Status.APPROVED:
        return correction
    if correction.status != correction.Status.PENDING:
        raise ValidationError("Only a pending correction may be decided.")
    if correction.requested_by_id == actor.pk:
        raise ValidationError("The requesting operator cannot decide this correction.")
    if not approve and not str(reason or "").strip():
        raise ValidationError("A rejection reason is required.")
    now = timezone.now()
    correction.status = correction.Status.APPROVED if approve else correction.Status.REJECTED
    correction.decided_by = actor
    correction.decided_at = now
    correction.decision_reason = str(reason or "").strip()
    correction.save(update_fields=["status", "decided_by", "decided_at", "decision_reason", "updated_at"])
    if approve:
        earning = correction.earning
        adjustment_status = ServicePartnerAdjustment.Status.AVAILABLE
        if earning.status == ServicePartnerEarning.Status.AVAILABLE and correction.amount == earning.amount:
            earning.status = ServicePartnerEarning.Status.REVERSED
            earning.save(update_fields=["status", "updated_at"])
            adjustment_status = ServicePartnerAdjustment.Status.OFFSET_WITHOUT_PAYMENT
        adjustment, _ = ServicePartnerAdjustment.objects.get_or_create(
            correction_request=correction,
            defaults={
                "original_earning": earning, "service_partner": earning.service_partner,
                "encounter": earning.encounter, "financial_record": earning.financial_record,
                "amount": -correction.amount, "currency": earning.currency,
                "reason": correction.reason, "status": adjustment_status, "posted_at": now,
                "applied_at": now if adjustment_status == ServicePartnerAdjustment.Status.OFFSET_WITHOUT_PAYMENT else None,
            },
        )
    _partner_audit(
        "service_partner_correction_approved" if approve else "service_partner_correction_rejected",
        actor, correction.earning.active_settlement,
        {"status": "pending"}, {"status": correction.status},
        {
            "service_partner_correction_id": correction.pk,
            "earning_id": correction.earning_id,
            "service_partner_adjustment_id": adjustment.pk if approve else None,
        },
    )
    return correction


def infer_financial_identity(encounter):
    """Return stable finance dimensions without treating pathway as payer."""
    pathway = (
        EncounterFinancialRecord.ServicePathway.CLINIC_DIRECT
        if encounter.source_type == "clinic_direct"
        else EncounterFinancialRecord.ServicePathway.HOSPITAL_REFERRED
    )
    responsibility = (encounter.payment_responsibility or "").strip()
    if responsibility == "patient":
        payer_type = EncounterFinancialRecord.PayerType.PATIENT
        origin = getattr(encounter, "originating_organization", None)
        if origin and origin.organization_type == "clinic":
            collector_type = EncounterFinancialRecord.CollectorType.CLINIC
        elif origin and origin.organization_type == "hospital":
            collector_type = EncounterFinancialRecord.CollectorType.HOSPITAL
        else:
            collector_type = EncounterFinancialRecord.CollectorType.SENTINEL
        payment_method = EncounterFinancialRecord.PaymentMethod.PAYSTACK
    elif responsibility in {"hospital", "clinic"}:
        payer_type = EncounterFinancialRecord.PayerType.ORGANIZATION
        collector_type = EncounterFinancialRecord.CollectorType.NONE
        payment_method = EncounterFinancialRecord.PaymentMethod.WALLET
    elif responsibility == "programme":
        payer_type = EncounterFinancialRecord.PayerType.PROGRAMME
        collector_type = EncounterFinancialRecord.CollectorType.PROGRAMME
        payment_method = EncounterFinancialRecord.PaymentMethod.UNSET
    else:
        payer_type = EncounterFinancialRecord.PayerType.WAIVED
        collector_type = EncounterFinancialRecord.CollectorType.NONE
        payment_method = EncounterFinancialRecord.PaymentMethod.WAIVED
    return pathway, payer_type, collector_type, payment_method


def resolve_allocation_beneficiary(encounter, allocation_rule):
    source = allocation_rule.beneficiary_source
    if source == AllocationRule.BeneficiarySource.REFERRING_HOSPITAL:
        referral = getattr(encounter, "hospital_referral", None)
        return getattr(referral, "source_hospital", None)
    if source == AllocationRule.BeneficiarySource.TESTING_CLINIC:
        referral = getattr(encounter, "hospital_referral", None)
        matched_clinic = getattr(referral, "matched_clinic", None)
        if matched_clinic is not None:
            return matched_clinic
        origin = encounter.originating_organization
        if origin is not None and origin.organization_type == "clinic":
            return origin
        return None
    return allocation_rule.beneficiary_organization


def _active_for_date(queryset, value):
    return queryset.filter(effective_from__lte=value).filter(
        Q(effective_to__isnull=True) | Q(effective_to__gte=value)
    )


def resolve_payer_organization(encounter):
    """Return the organisation that should fund the encounter.

    Hospital referrals are paid from the referring hospital wallet when the
    payment responsibility is hospital. Clinic-direct activity is paid from
    the originating clinic wallet when responsibility is clinic. Patient and
    waived pathways do not use an organisation wallet.
    """
    responsibility = (encounter.payment_responsibility or "").strip()

    if responsibility == "hospital":
        referral = getattr(encounter, "hospital_referral", None)

        if referral and getattr(referral, "source_hospital_id", None):
            return referral.source_hospital

        # Backward-compatible fallback:
        # older and directly-created hospital encounters may not have a
        # linked HospitalReferral record, but their originating organisation
        # is still the hospital responsible for payment.
        return encounter.originating_organization

    if responsibility in {"clinic", "programme"}:
        return encounter.originating_organization

    return None


def resolve_contract(encounter):
    # Contract pricing belongs to the organisation delivering/owning the service,
    # even when the patient is the payer. Payer identity remains separate on the
    # financial record.
    organization = (
        encounter.originating_organization
        if (encounter.payment_responsibility or "").strip() == "patient"
        else resolve_payer_organization(encounter)
    )
    if organization is None:
        raise ValidationError("Encounter has no organisation available for contract pricing.")

    contracts = PartnerContract.objects.filter(
        organization=organization,
        programme=encounter.programme,
        status=PartnerContract.Status.ACTIVE,
    )
    return _active_for_date(contracts, encounter.encounter_date).order_by("-effective_from", "-id").first()


def resolve_pricing_rule(encounter, contract):
    canonical_service = canonical_finance_service_code(encounter)
    legacy_aliases = {
        FinanceServiceCode.DIABETIC_RETINAL_ASSESSMENT: {"retinal_assessment", "diabetic_eye_screening"},
        FinanceServiceCode.COMBINED_DIABETIC_EYE_HEALTH: {"combined_assessment"},
        FinanceServiceCode.EYE_HEALTH_SCREENING: {"eye_health_screening"},
        FinanceServiceCode.OCULAR_ASSESSMENT: {"ocular_assessment"},
    }
    service_types = {canonical_service, *legacy_aliases.get(canonical_service, set())}
    candidates = _active_for_date(
        contract.pricing_rules.filter(
            is_active=True,
            service_type__in=service_types,
        ),
        encounter.encounter_date,
    )

    month_volume = EncounterFinancialRecord.objects.filter(
        payer_organization=contract.organization,
        encounter__encounter_date__year=encounter.encounter_date.year,
        encounter__encounter_date__month=encounter.encounter_date.month,
    ).exclude(status=EncounterFinancialRecord.Status.CANCELLED).exclude(encounter=encounter).count() + 1

    # Empty rule dimensions are wildcards. Exact matches and narrower volume tiers win.
    valid = []
    dimensions = {
        "source_type": encounter.source_type,
        "workflow_route": encounter.workflow_route,
        "payment_responsibility": encounter.payment_responsibility,
    }
    for rule in candidates.prefetch_related("allocation_rules"):
        if rule.min_monthly_volume is not None and month_volume < rule.min_monthly_volume:
            continue
        if rule.max_monthly_volume is not None and month_volume > rule.max_monthly_volume:
            continue
        score = 0
        matches = True
        for field, encounter_value in dimensions.items():
            rule_value = getattr(rule, field)
            if rule_value:
                if rule_value != encounter_value:
                    matches = False
                    break
                score += 1
        if matches:
            tier_specificity = int(rule.min_monthly_volume is not None) + int(rule.max_monthly_volume is not None)
            valid.append((score, tier_specificity, -rule.priority, rule.effective_from, rule.version, rule.id, rule))

    if not valid:
        return None
    valid.sort(reverse=True)
    return valid[0][-1]


@transaction.atomic
def ensure_financial_record(encounter):
    record, _ = EncounterFinancialRecord.objects.get_or_create(encounter=encounter)
    return record


def _control_snapshot(action_request):
    wallet = action_request.wallet
    return {
        "request_status": action_request.status,
        "wallet_available": str(wallet.available_balance),
        "wallet_reserved": str(wallet.reserved_balance),
        "financial_status": (
            action_request.financial_record.status if action_request.financial_record_id else None
        ),
    }


def _requires_controlled_treasury_correction(entry):
    return entry is not None and (
        entry.metadata.get("sentinel_treasury_prefunding") is True
        or entry.metadata.get("direction") in {"captured_prefunding_return", "unused_prefunding_debit", "unused_prefunding_return"}
        or TreasuryTransfer.objects.filter(ledger_entry=entry).exists()
    )


@transaction.atomic
def create_finance_action_request(
    *, action_type, wallet, amount, reason, external_reference, idempotency_key,
    requested_by, financial_record=None, related_entry=None, evidence=None,
):
    from .models import FinanceActionRequest, FinanceControlAudit, OrganizationWallet

    prefunding_return = action_type == FinanceActionRequest.ActionType.PREFUNDING_RETURN
    if action_type == FinanceActionRequest.ActionType.TREASURY_REVERSAL or (
        not prefunding_return and _requires_controlled_treasury_correction(related_entry)
    ):
        raise ValidationError("Use the controlled Treasury reversal request lifecycle.")
    if prefunding_return:
        from .complimentary import require_role
        from .prefunding import lock_prefunding_wallets, returnable_prefunding

        require_role(requested_by, "operator")
        if not related_entry or financial_record is not None:
            raise ValidationError("Select an original Treasury prefunding credit without an encounter charge.")
        wallet, treasury = lock_prefunding_wallets(wallet.pk, related_entry)
    key = _require_idempotency_key(idempotency_key)
    existing = FinanceActionRequest.objects.filter(idempotency_key=key).first()
    if existing:
        if prefunding_return and (
            existing.action_type != action_type or existing.wallet_id != wallet.pk
            or existing.related_entry_id != related_entry.pk or existing.requested_by_id != requested_by.pk
            or existing.amount != _money(amount) or existing.reason != str(reason or "").strip()
            or existing.external_reference != str(external_reference or "").strip()
        ):
            raise ValidationError("The request identifier already belongs to a different finance action.")
        return existing
    if not prefunding_return:
        wallet = OrganizationWallet.objects.select_for_update().get(pk=wallet.pk)
    request = FinanceActionRequest(
        action_type=action_type, wallet=wallet, financial_record=financial_record,
        related_entry=related_entry, amount=Decimal(str(amount)).quantize(Decimal("0.01")),
        currency=wallet.currency, reason=str(reason or "").strip(),
        external_reference=str(external_reference or "").strip(), evidence=evidence,
        idempotency_key=key, requested_by=requested_by,
    )
    request.full_clean()
    if prefunding_return:
        if request.amount <= 0 or request.amount > returnable_prefunding(related_entry, wallet, treasury):
            raise ValidationError("Return amount exceeds verified unused Treasury prefunding.")
    if action_type == FinanceActionRequest.ActionType.REVERSAL and related_entry is None:
        raise ValidationError("A reversal must identify the ledger entry being reversed.")
    if financial_record and financial_record.allocations.filter(
        status=EncounterAllocation.Status.SETTLED
    ).exists():
        raise ValidationError(
            "This encounter has paid allocations. Cancel or recover the affected settlement before correction."
        )
    request.save()
    FinanceControlAudit.objects.create(
        action="finance_action_requested", actor=requested_by, wallet=wallet,
        financial_record=financial_record, action_request=request,
        after_state=_control_snapshot(request),
        metadata={"type": action_type, "amount": str(request.amount), "reason": request.reason},
    )
    return request


@transaction.atomic
def approve_finance_action_request(action_request, *, decided_by):
    from .models import FinanceActionRequest, FinanceControlAudit, OrganizationWallet, WalletLedgerEntry

    if FinanceActionRequest.objects.filter(pk=action_request.pk, action_type="treasury_reversal").exists():
        from .treasury_reversals import approve_reversal
        return approve_reversal(action_request, actor=decided_by)
    record_id = FinanceActionRequest.objects.values_list("financial_record_id", flat=True).get(pk=action_request.pk)
    if record_id:
        EncounterFinancialRecord.objects.select_for_update().get(pk=record_id)
    request = FinanceActionRequest.objects.select_for_update(of=("self",)).select_related(
        "wallet", "financial_record", "related_entry"
    ).get(pk=action_request.pk)
    prefunding_return = request.action_type == FinanceActionRequest.ActionType.PREFUNDING_RETURN
    if prefunding_return:
        from .complimentary import require_role
        from .prefunding import lock_prefunding_wallets, post_prefunding_return

        require_role(decided_by, "approver")
    elif _requires_controlled_treasury_correction(request.related_entry):
        raise ValidationError("Use the controlled Treasury reversal request lifecycle.")
    if request.status == FinanceActionRequest.Status.APPROVED:
        return request
    if request.status != FinanceActionRequest.Status.PENDING:
        raise ValidationError("Only a pending request can be approved.")
    if request.requested_by_id == getattr(decided_by, "id", None):
        raise ValidationError("Maker-checker control: the requester cannot approve this action.")
    if prefunding_return:
        if not request.related_entry_id or request.financial_record_id:
            raise ValidationError("An original prefunding credit is required without an encounter charge.")
        wallet, treasury = lock_prefunding_wallets(request.wallet_id, request.related_entry)
        before = _control_snapshot(request)
        entry, treasury_entry = post_prefunding_return(request, wallet, treasury, decided_by)
    else:
        wallet = OrganizationWallet.objects.select_for_update().get(pk=request.wallet_id)
        before = _control_snapshot(request)
        entry = _post_standard_finance_correction(request, wallet, decided_by)

    return _record_finance_action_approval(
        request, wallet, entry, decided_by, before, treasury_entry=treasury_entry if prefunding_return else None,
    )


def _post_standard_finance_correction(request, wallet, decided_by):
    from .models import FinanceActionRequest, WalletLedgerEntry
    if request.action_type == FinanceActionRequest.ActionType.REFUND:
        delta = request.amount
        entry_type = WalletLedgerEntry.EntryType.REFUND
    elif request.action_type == FinanceActionRequest.ActionType.REVERSAL:
        delta = -request.amount
        entry_type = WalletLedgerEntry.EntryType.REVERSAL
    else:
        delta = request.amount
        entry_type = WalletLedgerEntry.EntryType.ADJUSTMENT
    if wallet.available_balance + wallet.credit_limit + delta < 0:
        raise ValidationError("This correction would exceed the wallet credit limit.")
    return WalletLedgerEntry.objects.create(
        wallet=wallet, entry_type=entry_type, available_delta=delta,
        reserved_delta=Decimal("0.00"), currency=wallet.currency,
        financial_record=request.financial_record, related_entry=request.related_entry,
        idempotency_key=f"finance-action:{request.pk}:posted",
        reference=request.external_reference,
        description=f"Approved {request.get_action_type_display().lower()}: {request.reason[:160]}",
        metadata={"finance_action_request_id": request.pk}, actor=decided_by,
    )


def _record_finance_action_approval(request, wallet, entry, decided_by, before, *, treasury_entry):
    from .models import FinanceActionRequest

    request.status = FinanceActionRequest.Status.APPROVED
    request.decided_by = decided_by
    request.decided_at = timezone.now()
    request.posted_entry = entry
    fields = ["status", "decided_by", "decided_at", "posted_entry", "updated_at"]
    if treasury_entry:
        request.approved_snapshot = {"operating_debit_id": entry.pk, "treasury_credit_id": treasury_entry.pk}
        fields.append("approved_snapshot")
    request.save(update_fields=fields)
    record = request.financial_record
    if record and request.action_type in {
        FinanceActionRequest.ActionType.REFUND, FinanceActionRequest.ActionType.REVERSAL,
    }:
        record.status = (
            EncounterFinancialRecord.Status.REFUNDED
            if request.action_type == FinanceActionRequest.ActionType.REFUND
            else EncounterFinancialRecord.Status.EXCEPTION
        )
        record.financially_releasable = False
        record.exception_reason = request.reason if request.action_type == FinanceActionRequest.ActionType.REVERSAL else ""
        record.allocations.filter(status=EncounterAllocation.Status.EARNED).update(
            status=EncounterAllocation.Status.REVERSED, reversed_at=timezone.now()
        )
        record.save(update_fields=["status", "financially_releasable", "exception_reason", "updated_at"])
    metadata = {"ledger_entry_id": entry.pk}
    if treasury_entry:
        metadata["treasury_ledger_entry_id"] = treasury_entry.pk
    FinanceControlAudit.objects.create(
        action="finance_action_approved", actor=decided_by, wallet=wallet,
        financial_record=record, action_request=request, before_state=before,
        after_state=_control_snapshot(request), metadata=metadata,
    )
    return request


@transaction.atomic
def reject_finance_action_request(action_request, *, decided_by, reason):
    from .models import FinanceActionRequest, FinanceControlAudit

    if FinanceActionRequest.objects.filter(pk=action_request.pk, action_type="treasury_reversal").exists():
        from .treasury_reversals import reject_reversal
        return reject_reversal(action_request, actor=decided_by, reason=reason)
    request = FinanceActionRequest.objects.select_for_update().select_related("wallet").get(pk=action_request.pk)
    if request.status != FinanceActionRequest.Status.PENDING:
        raise ValidationError("Only a pending request can be rejected.")
    if request.requested_by_id == getattr(decided_by, "id", None):
        raise ValidationError("Maker-checker control: the requester cannot decide this action.")
    reason = str(reason or "").strip()
    if not reason:
        raise ValidationError("A rejection reason is required.")
    before = _control_snapshot(request)
    request.status = FinanceActionRequest.Status.REJECTED
    request.decided_by = decided_by
    request.decided_at = timezone.now()
    request.decision_reason = reason
    request.save(update_fields=["status", "decided_by", "decided_at", "decision_reason", "updated_at"])
    FinanceControlAudit.objects.create(
        action="finance_action_rejected", actor=decided_by, wallet=request.wallet,
        financial_record=request.financial_record, action_request=request,
        before_state=before, after_state=_control_snapshot(request), metadata={"reason": reason},
    )
    return request


def reconcile_finance_controls():
    """Return discrepancies without mutating financial data."""
    from payments.models import PaymentTransaction
    from .models import OrganizationWallet, WalletLedgerEntry, WalletReservation, SettlementBatch, SettlementItem
    from .prefunding import CREDIT, PrefundingAttributionError, returnable_prefunding

    issues = []
    for wallet in OrganizationWallet.objects.all():
        ledger_reserved = wallet.reserved_balance
        reservation_reserved = sum(
            (item.remaining_amount for item in wallet.reservations.filter(
                status__in=[WalletReservation.Status.ACTIVE, WalletReservation.Status.PARTIALLY_CAPTURED,
                            WalletReservation.Status.PARTIALLY_RELEASED]
            )), Decimal("0.00")
        )
        if ledger_reserved != reservation_reserved:
            issues.append({
                "code": "WALLET_RESERVED_MISMATCH", "wallet_id": wallet.pk,
                "ledger_reserved": str(ledger_reserved),
                "reservation_reserved": str(reservation_reserved),
            })
    for record in EncounterFinancialRecord.objects.prefetch_related("allocations"):
        allocation_total = sum((a.amount for a in record.allocations.all()), Decimal("0.00"))
        if record.allocated_amount != allocation_total:
            issues.append({
                "code": "ALLOCATION_TOTAL_MISMATCH", "financial_record_id": record.pk,
                "record_total": str(record.allocated_amount), "allocation_total": str(allocation_total),
            })
    paid_allocations = {}
    for batch in SettlementBatch.objects.prefetch_related(Prefetch(
        "items", queryset=SettlementItem.objects.select_related("allocation"),
    )):
        item_total = sum((item.amount for item in batch.items.all()), Decimal("0.00"))
        if batch.total_amount != item_total:
            issues.append({
                "code": "SETTLEMENT_TOTAL_MISMATCH", "settlement_batch_id": batch.pk,
                "batch_total": str(batch.total_amount), "item_total": str(item_total),
            })
        if batch.status != SettlementBatch.Status.PAID:
            continue
        if not (batch.external_reference and batch.payment_evidence and batch.paid_at and batch.items.all()):
            issues.append({"code": "SETTLEMENT_PAYMENT_EVIDENCE_MISSING", "settlement_batch_id": batch.pk})
        for item in batch.items.all():
            allocation = item.allocation
            if (
                item.amount != allocation.amount or item.currency != allocation.currency
                or item.currency != batch.currency
                or allocation.beneficiary_organization_id != batch.beneficiary_organization_id
                or allocation.status != EncounterAllocation.Status.SETTLED
            ):
                issues.append({
                    "code": "SETTLEMENT_PAID_ALLOCATION_MISMATCH", "settlement_batch_id": batch.pk,
                    "allocation_id": allocation.pk,
                })
            previous_batch = paid_allocations.setdefault(allocation.pk, batch.pk)
            if previous_batch != batch.pk:
                issues.append({
                    "code": "SETTLEMENT_ALLOCATION_PAID_TWICE", "settlement_batch_id": batch.pk,
                    "previous_batch_id": previous_batch, "allocation_id": allocation.pk,
                })
    manual_postings = {
        payment.pk: payment for payment in PaymentTransaction.objects.filter(provider="sentinel_manual")
    }
    for audit in FinancialAuditLog.objects.filter(action="verified_patient_receipt").iterator():
        payment = manual_postings.pop(audit.details.get("payment_transaction_id"), None)
        if payment is None:
            issues.append({
                "code": "DIRECT_RECEIPT_MISSING_POSTING", "financial_record_id": audit.financial_record_id,
                "audit_id": audit.pk,
            })
        elif (
            payment.financial_record_id != audit.financial_record_id
            or payment.metadata.get("external_reference") != audit.details.get("reference")
            or payment.currency != audit.details.get("currency")
            or payment.status != PaymentTransaction.Status.POSTED
            or payment.received_amount is None or payment.received_amount != payment.expected_amount
            or audit.details.get("amount") != str(payment.received_amount)
        ):
            issues.append({
                "code": "DIRECT_RECEIPT_POSTING_MISMATCH", "financial_record_id": audit.financial_record_id,
                "audit_id": audit.pk, "payment_transaction_id": payment.pk,
            })
    for payment in manual_postings.values():
        issues.append({
            "code": "DIRECT_RECEIPT_MISSING_AUDIT", "financial_record_id": payment.financial_record_id,
            "payment_transaction_id": payment.pk,
        })
    for credit in WalletLedgerEntry.objects.filter(
        metadata__direction=CREDIT, metadata__sentinel_treasury_prefunding=True,
    ).select_related("wallet", "related_entry", "related_entry__wallet__organization"):
        try:
            if not credit.related_entry_id:
                raise PrefundingAttributionError("The original Treasury debit is missing.")
            returnable_prefunding(credit, credit.wallet, credit.related_entry.wallet)
        except PrefundingAttributionError:
            issues.append({
                "code": "PREFUNDING_OWNERSHIP_UNVERIFIED", "wallet_id": credit.wallet_id,
                "prefunding_credit_entry_id": credit.pk,
            })
        except ValidationError:
            # Open reservations block a return but are normal operating state.
            continue
    return {"ok": not issues, "issue_count": len(issues), "issues": issues}


@transaction.atomic
def price_encounter(encounter, actor=None, force=False, contract_override=None):
    record = EncounterFinancialRecord.objects.select_for_update().filter(encounter=encounter).first()
    if record is None:
        record = EncounterFinancialRecord.objects.create(encounter=encounter)

    if record.disposition == record.Disposition.COMPLIMENTARY:
        raise ValidationError("Approved complimentary service cannot be repriced.")
    if record.captured_at or record.settled_at:
        raise ValidationError("Captured or settled pricing is immutable. Use the controlled finance correction workflow.")

    if record.status not in {
        EncounterFinancialRecord.Status.UNPRICED,
        EncounterFinancialRecord.Status.PRICED,
        EncounterFinancialRecord.Status.AWAITING_PAYMENT,
        EncounterFinancialRecord.Status.EXCEPTION,
    } and not force:
        raise ValidationError("This financial record has progressed beyond the safe repricing stage.")

    contract = contract_override or resolve_contract(encounter)
    if contract is None:
        record.status = EncounterFinancialRecord.Status.EXCEPTION
        record.exception_reason = (
            f"No active partner contract covers the assessment date {encounter.encounter_date.isoformat()}. "
            "Finance must verify the agreement effective on that date before retrying pricing."
        )
        record.save(update_fields=["status", "exception_reason", "updated_at"])
        raise ValidationError(record.exception_reason)

    rule = resolve_pricing_rule(encounter, contract)
    if rule is None:
        record.status = EncounterFinancialRecord.Status.EXCEPTION
        record.contract = contract
        record.exception_reason = (
            f"No active pricing rule matches the assessment date {encounter.encounter_date.isoformat()} "
            "and recorded service terms. Verify the agreed pricing before retrying."
        )
        record.save(update_fields=["status", "contract", "exception_reason", "updated_at"])
        raise ValidationError(record.exception_reason)

    allocations = []
    allocated_total = Decimal("0.00")
    for allocation_rule in rule.allocation_rules.filter(is_active=True).order_by("priority", "id"):
        amount = allocation_rule.calculate(rule.gross_amount)
        beneficiary = resolve_allocation_beneficiary(encounter, allocation_rule)
        if (
            allocation_rule.beneficiary_source != AllocationRule.BeneficiarySource.FIXED
            and beneficiary is None
        ):
            raise ValidationError(
                f"Could not resolve the {allocation_rule.get_beneficiary_source_display().lower()} "
                "for this encounter."
            )
        allocated_total += amount
        allocations.append((allocation_rule, beneficiary, amount))

    if allocated_total != rule.gross_amount:
        raise ValidationError(
            f"Allocation rules total {allocated_total} {contract.currency}; expected {rule.gross_amount}."
        )

    previous_status = record.status
    record.allocations.all().delete()
    record.contract = contract
    record.pricing_rule = rule
    record.payer_organization = resolve_payer_organization(encounter)
    (
        record.service_pathway,
        record.payer_type,
        record.collector_type,
        record.payment_method,
    ) = infer_financial_identity(encounter)
    record.collecting_organization = (
        encounter.originating_organization
        if record.payer_type == EncounterFinancialRecord.PayerType.PATIENT
        and getattr(encounter, "originating_organization_id", None)
        else None
    )
    record.currency = contract.currency
    record.gross_amount = rule.gross_amount
    record.allocated_amount = allocated_total
    record.outstanding_amount = rule.gross_amount
    record.status = EncounterFinancialRecord.Status.AWAITING_PAYMENT
    record.financially_releasable = False
    record.exception_reason = ""
    record.priced_at = timezone.now()
    record.pricing_snapshot = {
        "contract_id": contract.id,
        "contract_name": contract.name,
        "programme": contract.programme,
        "pricing_rule_id": rule.id,
        "pricing_rule_name": rule.name,
        "pricing_rule_version": rule.version,
        "pricing_rule_supersedes_id": rule.supersedes_id,
        "service_code": canonical_finance_service_code(encounter),
        "service_type": rule.service_type,
        "source_type": rule.source_type,
        "workflow_route": rule.workflow_route,
        "payment_responsibility": rule.payment_responsibility,
        "gross_amount": str(rule.gross_amount),
        "min_monthly_volume": rule.min_monthly_volume,
        "max_monthly_volume": rule.max_monthly_volume,
        "currency": contract.currency,
        "service_pathway": record.service_pathway,
        "payer_type": record.payer_type,
        "collector_type": record.collector_type,
        "payment_method": record.payment_method,
    }
    record.save()

    EncounterChargeComponent.objects.update_or_create(
        idempotency_key=f"encounter:{encounter.pk}:base-service",
        defaults={
            "financial_record": record,
            "service_code": canonical_finance_service_code(encounter),
            "description": rule.name,
            "quantity": 1,
            "unit_amount": rule.gross_amount,
            "gross_amount": rule.gross_amount,
            "currency": contract.currency,
            "pricing_rule": rule,
            "pricing_snapshot": dict(record.pricing_snapshot),
            "status": EncounterChargeComponent.Status.OPEN,
        },
    )

    EncounterAllocation.objects.bulk_create(
        [
            EncounterAllocation(
                financial_record=record,
                allocation_rule=allocation_rule,
                beneficiary_role=allocation_rule.beneficiary_role,
                beneficiary_organization=beneficiary,
                beneficiary_source=allocation_rule.beneficiary_source,
                label=allocation_rule.label,
                amount=amount,
                currency=contract.currency,
                rule_snapshot={
                    "allocation_rule_id": allocation_rule.id,
                    "beneficiary_source": allocation_rule.beneficiary_source,
                    "beneficiary_organization_id": beneficiary.id if beneficiary else None,
                    "calculation_type": allocation_rule.calculation_type,
                    "fixed_amount": str(allocation_rule.fixed_amount) if allocation_rule.fixed_amount is not None else None,
                    "percentage": str(allocation_rule.percentage) if allocation_rule.percentage is not None else None,
                },
            )
            for allocation_rule, beneficiary, amount in allocations
        ]
    )

    FinancialAuditLog.objects.create(
        financial_record=record,
        action="encounter_priced",
        previous_status=previous_status,
        new_status=record.status,
        actor=actor,
        details={"gross_amount": str(record.gross_amount), "currency": record.currency},
    )
    return record


def _require_idempotency_key(value):
    value = str(value or "").strip()
    if not value:
        raise ValidationError("An idempotency key is required.")
    return value


def _money(value):
    value = Decimal(str(value)).quantize(Decimal("0.01"))
    if value <= 0:
        raise ValidationError("Amount must be greater than zero.")
    return value


def _audit(record, action, actor=None, previous_status="", details=None):
    FinancialAuditLog.objects.create(
        financial_record=record,
        action=action,
        previous_status=previous_status,
        new_status=record.status,
        actor=actor,
        details=details or {},
    )


@transaction.atomic
def top_up_wallet(wallet, amount, idempotency_key, actor=None, reference="", description="", metadata=None):
    from .models import OrganizationWallet, WalletLedgerEntry

    amount = _money(amount)
    idempotency_key = _require_idempotency_key(idempotency_key)
    wallet = OrganizationWallet.objects.select_for_update().get(pk=wallet.pk)
    existing = WalletLedgerEntry.objects.filter(idempotency_key=idempotency_key).first()
    if existing:
        return existing
    return WalletLedgerEntry.objects.create(
        wallet=wallet,
        entry_type=WalletLedgerEntry.EntryType.TOP_UP,
        available_delta=amount,
        reserved_delta=Decimal("0.00"),
        currency=wallet.currency,
        idempotency_key=idempotency_key,
        reference=reference,
        description=description or "Wallet top up",
        metadata=metadata or {},
        actor=actor,
    )


@transaction.atomic
def submit_bank_transfer_proof(funding_request, proof, actor=None):
    from .models import BankTransferFundingRequest

    funding_request = BankTransferFundingRequest.objects.select_for_update().get(pk=funding_request.pk)
    if funding_request.status not in {
        BankTransferFundingRequest.Status.AWAITING_TRANSFER,
        BankTransferFundingRequest.Status.PROOF_SUBMITTED,
    }:
        raise ValidationError("Proof cannot be submitted in the current status.")
    if funding_request.expires_at and funding_request.expires_at <= timezone.now():
        funding_request.status = BankTransferFundingRequest.Status.EXPIRED
        funding_request.save(update_fields=["status", "updated_at"])
        raise ValidationError("This funding request has expired.")
    if not proof:
        raise ValidationError("Transfer proof is required.")
    funding_request.proof = proof
    funding_request.proof_submitted_at = timezone.now()
    funding_request.status = BankTransferFundingRequest.Status.PROOF_SUBMITTED
    funding_request.save(update_fields=["proof", "proof_submitted_at", "status", "updated_at"])
    return funding_request


@transaction.atomic
def verify_bank_transfer(funding_request, received_amount, bank_transaction_reference, value_date, actor=None, notes=""):
    from .models import BankTransferFundingRequest

    funding_request = BankTransferFundingRequest.objects.select_for_update().get(pk=funding_request.pk)
    if funding_request.status not in {
        BankTransferFundingRequest.Status.PROOF_SUBMITTED,
        BankTransferFundingRequest.Status.UNDER_VERIFICATION,
    }:
        raise ValidationError("This funding request is not awaiting verification.")
    received_amount = _money(received_amount)
    bank_transaction_reference = str(bank_transaction_reference or "").strip()
    if not bank_transaction_reference:
        raise ValidationError("The bank transaction reference is required.")
    if BankTransferFundingRequest.objects.exclude(pk=funding_request.pk).filter(
        bank_transaction_reference=bank_transaction_reference
    ).exists():
        raise ValidationError("This bank transaction reference has already been used.")
    if not value_date:
        raise ValidationError("The bank value date is required.")

    funding_request.received_amount = received_amount
    funding_request.bank_transaction_reference = bank_transaction_reference
    funding_request.value_date = value_date
    funding_request.verified_by = actor
    funding_request.verified_at = timezone.now()
    funding_request.notes = notes or funding_request.notes
    if received_amount < funding_request.requested_amount:
        funding_request.status = BankTransferFundingRequest.Status.UNDERPAID
    elif received_amount > funding_request.requested_amount:
        funding_request.status = BankTransferFundingRequest.Status.OVERPAID
    else:
        funding_request.status = BankTransferFundingRequest.Status.VERIFIED
    funding_request.save()
    return funding_request


@transaction.atomic
def approve_bank_transfer(funding_request, actor=None):
    import uuid
    from .models import BankTransferFundingRequest, WalletLedgerEntry

    funding_request = BankTransferFundingRequest.objects.select_for_update().select_related("wallet").get(
        pk=funding_request.pk
    )
    if funding_request.status == BankTransferFundingRequest.Status.CREDITED:
        return funding_request
    if funding_request.status not in {
        BankTransferFundingRequest.Status.VERIFIED,
        BankTransferFundingRequest.Status.UNDERPAID,
        BankTransferFundingRequest.Status.OVERPAID,
    }:
        raise ValidationError("Only a verified transfer can be approved.")
    if funding_request.received_amount is None:
        raise ValidationError("The received amount has not been verified.")
    if actor is not None and funding_request.verified_by_id == getattr(actor, "id", None):
        raise ValidationError("Maker-checker control: the verifier cannot approve this transfer.")

    entry = top_up_wallet(
        wallet=funding_request.wallet,
        amount=funding_request.received_amount,
        idempotency_key=f"bank-transfer:{funding_request.pk}:credit",
        actor=actor,
        reference=funding_request.bank_transaction_reference,
        description=f"Approved bank transfer {funding_request.request_reference}",
        metadata={"bank_transfer_funding_request_id": funding_request.pk},
    )
    funding_request.status = BankTransferFundingRequest.Status.CREDITED
    funding_request.approved_by = actor
    funding_request.approved_at = timezone.now()
    funding_request.ledger_entry = entry
    if not funding_request.receipt_reference:
        prefix = (funding_request.billing_snapshot or {}).get("receipt_prefix", "SEN-RCPT")
        funding_request.receipt_reference = f"{prefix}-{uuid.uuid4().hex[:12].upper()}"
    funding_request.save(update_fields=["status", "approved_by", "approved_at", "ledger_entry", "receipt_reference", "updated_at"])
    organization = funding_request.wallet.organization
    finance_path = "/hospital/finance" if organization.organization_type == "hospital" else "/finance"
    notify_organization(
        organization=organization,
        notification_type="wallet_credited",
        title="Wallet credited and receipt ready",
        message=(
            f"Bank transfer {funding_request.request_reference} has been approved. "
            f"Receipt {funding_request.receipt_reference} is ready to download."
        ),
        action_path=finance_path,
        deduplication_key=f"bank-transfer:{funding_request.pk}:credited",
        level="success",
        entity_type="bank_transfer_funding_request",
        entity_id=funding_request.pk,
        email_subject="Sentinel wallet credited — receipt ready",
        email_message=(
            f"Your bank transfer {funding_request.request_reference} has been verified and "
            f"credited to your organisation wallet. Receipt {funding_request.receipt_reference} "
            "is now available in the Sentinel Finance page."
        ),
    )
    return funding_request


@transaction.atomic
def reject_bank_transfer(funding_request, reason, actor=None):
    from .models import BankTransferFundingRequest

    funding_request = BankTransferFundingRequest.objects.select_for_update().get(pk=funding_request.pk)
    if funding_request.status in {
        BankTransferFundingRequest.Status.CREDITED,
        BankTransferFundingRequest.Status.REVERSED,
    }:
        raise ValidationError("A credited or reversed funding request cannot be rejected.")
    reason = str(reason or "").strip()
    if not reason:
        raise ValidationError("A rejection reason is required.")
    funding_request.status = BankTransferFundingRequest.Status.REJECTED
    funding_request.rejection_reason = reason
    funding_request.verified_by = actor
    funding_request.verified_at = timezone.now()
    funding_request.save(update_fields=["status", "rejection_reason", "verified_by", "verified_at", "updated_at"])
    organization = funding_request.wallet.organization
    finance_path = "/hospital/finance" if organization.organization_type == "hospital" else "/finance"
    notify_organization(
        organization=organization,
        notification_type="bank_transfer_rejected",
        title="Bank-transfer funding needs attention",
        message=(
            f"Funding request {funding_request.request_reference} was not approved. "
            "Open Finance to review the reason and create a new request if needed."
        ),
        action_path=finance_path,
        deduplication_key=f"bank-transfer:{funding_request.pk}:rejected",
        level="warning",
        entity_type="bank_transfer_funding_request",
        entity_id=funding_request.pk,
        email_subject="Sentinel bank-transfer funding needs attention",
        email_message=(
            f"Funding request {funding_request.request_reference} was not approved. "
            "Please sign in to Sentinel Finance to review the status."
        ),
    )
    return funding_request


@transaction.atomic
def adjust_wallet(wallet, available_delta, idempotency_key, actor=None, reference="", description="", metadata=None):
    from .models import OrganizationWallet, WalletLedgerEntry

    available_delta = Decimal(str(available_delta)).quantize(Decimal("0.01"))
    if available_delta == 0:
        raise ValidationError("Adjustment amount cannot be zero.")
    idempotency_key = _require_idempotency_key(idempotency_key)
    wallet = OrganizationWallet.objects.select_for_update().get(pk=wallet.pk)
    existing = WalletLedgerEntry.objects.filter(idempotency_key=idempotency_key).first()
    if existing:
        return existing
    if wallet.available_balance + wallet.credit_limit + available_delta < 0:
        raise ValidationError("Adjustment would exceed the wallet credit limit.")
    return WalletLedgerEntry.objects.create(
        wallet=wallet,
        entry_type=WalletLedgerEntry.EntryType.ADJUSTMENT,
        available_delta=available_delta,
        reserved_delta=Decimal("0.00"),
        currency=wallet.currency,
        idempotency_key=idempotency_key,
        reference=reference,
        description=description or "Wallet adjustment",
        metadata=metadata or {},
        actor=actor,
    )


@transaction.atomic
def prefund_wallet_from_sentinel_treasury(*, treasury_wallet, target_wallet, amount, idempotency_key, actor=None, reference="", description=""):
    """Move existing Sentinel cash into an operating wallet without creating new cash.

    The paired immutable ledger entries are explicitly tagged as Sentinel Treasury
    prefunding. Only captures backed by this tagged pool are returned to Treasury.
    """
    from .models import OrganizationWallet, WalletLedgerEntry

    amount = _money(amount)
    if amount <= 0:
        raise ValidationError("Prefunding amount must be greater than zero.")
    base_key = _require_idempotency_key(idempotency_key)
    if treasury_wallet.pk == target_wallet.pk:
        raise ValidationError("Treasury and target wallets must be different.")

    wallet_ids = sorted([treasury_wallet.pk, target_wallet.pk])
    locked = {w.pk: w for w in OrganizationWallet.objects.select_for_update(of=("self",)).select_related(
        "organization",
    ).filter(pk__in=wallet_ids).order_by("pk")}
    treasury = locked.get(treasury_wallet.pk)
    target = locked.get(target_wallet.pk)
    if not treasury or not target:
        raise ValidationError("Treasury or target wallet does not exist.")
    if not is_eligible_sentinel_treasury_wallet(treasury):
        raise ValidationError("The source wallet is not the active Sentinel Treasury wallet.")
    if not target.is_active:
        raise ValidationError("The target wallet is inactive.")
    if treasury.currency != target.currency:
        raise ValidationError("Treasury and target wallet currencies do not match.")

    debit_key = f"{base_key}:treasury-debit"
    credit_key = f"{base_key}:target-credit"
    debit = WalletLedgerEntry.objects.filter(idempotency_key=debit_key).first()
    credit = WalletLedgerEntry.objects.filter(idempotency_key=credit_key).first()
    if debit or credit:
        if not (debit and credit):
            raise ValidationError("Incomplete prior prefunding transfer detected; manual review required.")
        if (debit.wallet_id != treasury.pk or credit.wallet_id != target.pk or credit.related_entry_id != debit.pk
                or debit.available_delta != -amount or credit.available_delta != amount
                or debit.currency != treasury.currency or credit.currency != target.currency
                or not debit.metadata.get("sentinel_treasury_prefunding") or not credit.metadata.get("sentinel_treasury_prefunding")
                or debit.metadata.get("direction") != "treasury_to_operating_debit"
                or credit.metadata.get("direction") != "treasury_to_operating_credit"):
            raise ValidationError("This prefunding request identifier is already bound to a different transfer.")
        return debit, credit
    if treasury.available_balance < amount:
        raise ValidationError("Sentinel Treasury does not have enough available funds for this prefunding transfer.")

    common = {
        "sentinel_treasury_prefunding": True,
        "treasury_wallet_id": treasury.pk,
        "target_wallet_id": target.pk,
        "amount": str(amount),
        "base_idempotency_key": base_key,
    }
    debit = WalletLedgerEntry.objects.create(
        wallet=treasury, entry_type=WalletLedgerEntry.EntryType.TRANSFER,
        available_delta=-amount, reserved_delta=Decimal("0.00"), currency=treasury.currency,
        idempotency_key=debit_key, reference=reference,
        description=description or f"Sentinel Treasury prefunding to {target.organization.name}",
        metadata={**common, "direction": "treasury_to_operating_debit"}, actor=actor,
    )
    credit = WalletLedgerEntry.objects.create(
        wallet=target, entry_type=WalletLedgerEntry.EntryType.TRANSFER,
        available_delta=amount, reserved_delta=Decimal("0.00"), currency=target.currency,
        related_entry=debit, idempotency_key=credit_key, reference=reference,
        description=description or f"Sentinel Treasury prefunding from {treasury.organization.name}",
        metadata={**common, "direction": "treasury_to_operating_credit"}, actor=actor,
    )
    return debit, credit


def _return_prefunded_capture_to_sentinel_treasury(*, reservation, capture_entry, amount, actor=None):
    """Return only explicitly Treasury-prefunded captured value to Treasury.

    Ordinary wallet funding is untouched. The prefunding credit is the source-of-truth
    pool and each return is linked to both that credit and the capture in metadata.
    """
    from .models import WalletLedgerEntry
    from .prefunding import remaining_prefunding

    remaining_capture = _money(amount)
    if remaining_capture <= 0:
        return Decimal("0.00")

    prefunding_credits = WalletLedgerEntry.objects.select_for_update().filter(
        wallet_id=reservation.wallet_id,
        entry_type=WalletLedgerEntry.EntryType.TRANSFER,
        available_delta__gt=0,
        metadata__sentinel_treasury_prefunding=True,
        metadata__direction="treasury_to_operating_credit",
    ).order_by("created_at", "id")

    returned_total = Decimal("0.00")
    for credit in prefunding_credits:
        if remaining_capture <= 0:
            break
        pool_remaining = remaining_prefunding(credit)
        if pool_remaining <= 0:
            continue
        return_amount = min(remaining_capture, pool_remaining)
        treasury_wallet_id = credit.metadata.get("treasury_wallet_id")
        treasury = OrganizationWallet.objects.select_for_update().select_related("organization").filter(pk=treasury_wallet_id).first()
        if not is_eligible_sentinel_treasury_wallet(treasury):
            raise ValidationError("The Sentinel Treasury wallet for this prefunding pool is unavailable.")
        key = f"prefunding-return:capture:{capture_entry.pk}:credit:{credit.pk}"
        existing = WalletLedgerEntry.objects.filter(idempotency_key=key).first()
        if existing:
            returned = _money(existing.available_delta)
        else:
            entry = WalletLedgerEntry.objects.create(
                wallet=treasury, entry_type=WalletLedgerEntry.EntryType.TRANSFER,
                available_delta=return_amount, reserved_delta=Decimal("0.00"), currency=treasury.currency,
                financial_record=reservation.financial_record, reservation=reservation,
                related_entry=credit, idempotency_key=key, reference=capture_entry.reference,
                description=f"Return of captured Sentinel-prefunded service funds for {reservation.financial_record}",
                metadata={
                    "direction": "captured_prefunding_return",
                    "prefunding_credit_entry_id": credit.pk,
                    "capture_entry_id": capture_entry.pk,
                    "source_wallet_id": reservation.wallet_id,
                }, actor=actor,
            )
            returned = _money(entry.available_delta)
        returned_total += returned
        remaining_capture -= returned
    return returned_total


@transaction.atomic
def reserve_wallet_funds(wallet, financial_record, amount, idempotency_key, actor=None, reference=""):
    from .models import OrganizationWallet, WalletLedgerEntry, WalletReservation

    amount = _money(amount)
    idempotency_key = _require_idempotency_key(idempotency_key)
    financial_record = EncounterFinancialRecord.objects.select_for_update().get(pk=financial_record.pk)
    wallet = OrganizationWallet.objects.select_for_update().get(pk=wallet.pk)

    existing = WalletReservation.objects.filter(idempotency_key=idempotency_key).first()
    if existing:
        return existing
    if not wallet.is_active:
        raise ValidationError("This wallet is inactive.")
    if wallet.currency != financial_record.currency:
        raise ValidationError("Wallet and financial record currencies do not match.")
    if financial_record.status not in {
        EncounterFinancialRecord.Status.AWAITING_PAYMENT,
        EncounterFinancialRecord.Status.PRICED,
    }:
        raise ValidationError("This financial record is not eligible for wallet reservation.")
    if amount > financial_record.outstanding_amount:
        raise ValidationError("Reservation cannot exceed the outstanding amount.")
    if wallet.spendable_balance < amount:
        raise ValidationError("Insufficient wallet balance and credit limit.")

    reservation = WalletReservation.objects.create(
        wallet=wallet,
        financial_record=financial_record,
        amount=amount,
        currency=wallet.currency,
        status=WalletReservation.Status.ACTIVE,
        idempotency_key=idempotency_key,
        reference=reference,
    )
    WalletLedgerEntry.objects.create(
        wallet=wallet,
        entry_type=WalletLedgerEntry.EntryType.SERVICE_RESERVATION,
        available_delta=-amount,
        reserved_delta=amount,
        currency=wallet.currency,
        financial_record=financial_record,
        reservation=reservation,
        idempotency_key=f"{idempotency_key}:ledger",
        reference=reference,
        description=f"Funds reserved for {financial_record}",
        actor=actor,
    )
    previous_status = financial_record.status
    financial_record.status = EncounterFinancialRecord.Status.WALLET_RESERVED
    financial_record.financially_releasable = False
    financial_record.save(update_fields=["status", "financially_releasable", "updated_at"])
    _audit(
        financial_record,
        "wallet_funds_reserved",
        actor=actor,
        previous_status=previous_status,
        details={"reservation_id": reservation.id, "amount": str(amount), "wallet_id": wallet.id},
    )
    return reservation


@transaction.atomic
def capture_wallet_reservation(reservation, amount=None, idempotency_key=None, actor=None, reference=""):
    from .models import WalletLedgerEntry, WalletReservation

    record_id = WalletReservation.objects.values_list("financial_record_id", flat=True).get(pk=reservation.pk)
    EncounterFinancialRecord.objects.select_for_update().get(pk=record_id)
    reservation = WalletReservation.objects.select_for_update(of=("self",)).select_related(
        "wallet", "financial_record"
    ).get(pk=reservation.pk)
    OrganizationWallet.objects.select_for_update().get(pk=reservation.wallet_id)
    if idempotency_key:
        existing = WalletLedgerEntry.objects.filter(idempotency_key=idempotency_key).first()
        if existing:
            recognize_service_partner_earning(
                reservation.financial_record, trigger_source="wallet_capture_retry"
            )
            return reservation
    amount = _money(amount if amount is not None else reservation.remaining_amount)
    if amount > reservation.remaining_amount:
        raise ValidationError("Capture amount exceeds the remaining reservation.")
    if reservation.status in {WalletReservation.Status.RELEASED, WalletReservation.Status.CAPTURED}:
        raise ValidationError("This reservation is already closed.")

    capture_entry = WalletLedgerEntry.objects.create(
        wallet=reservation.wallet,
        entry_type=WalletLedgerEntry.EntryType.SERVICE_CAPTURE,
        available_delta=Decimal("0.00"),
        reserved_delta=-amount,
        currency=reservation.currency,
        financial_record=reservation.financial_record,
        reservation=reservation,
        idempotency_key=idempotency_key or f"capture:{reservation.id}:{reservation.captured_amount}:{amount}",
        reference=reference or reservation.reference,
        description=f"Captured wallet funds for {reservation.financial_record}",
        actor=actor,
    )
    reservation.captured_amount += amount
    if reservation.remaining_amount == 0:
        reservation.status = WalletReservation.Status.CAPTURED
        reservation.captured_at = timezone.now()
    else:
        reservation.status = WalletReservation.Status.PARTIALLY_CAPTURED
    reservation.save(update_fields=["captured_amount", "status", "captured_at", "updated_at"])

    _return_prefunded_capture_to_sentinel_treasury(
        reservation=reservation, capture_entry=capture_entry, amount=amount, actor=actor
    )

    record = reservation.financial_record
    previous_status = record.status
    record.outstanding_amount = max(Decimal("0.00"), record.outstanding_amount - amount)
    if record.outstanding_amount == 0:
        record.status = EncounterFinancialRecord.Status.CAPTURED
        record.financially_releasable = True
        record.captured_at = timezone.now()
        record.secured_at = record.secured_at or timezone.now()
    else:
        record.status = EncounterFinancialRecord.Status.WALLET_RESERVED
    record.save(update_fields=[
        "outstanding_amount", "status", "financially_releasable", "captured_at", "secured_at", "updated_at"
    ])
    _audit(
        record,
        "wallet_reservation_captured",
        actor=actor,
        previous_status=previous_status,
        details={"reservation_id": reservation.id, "amount": str(amount)},
    )
    if record.financially_releasable:
        recognize_service_partner_earning(record, trigger_source="wallet_capture")
    return reservation


@transaction.atomic
def release_wallet_reservation(reservation, amount=None, idempotency_key=None, actor=None, reference=""):
    from .models import WalletLedgerEntry, WalletReservation

    record_id = WalletReservation.objects.values_list("financial_record_id", flat=True).get(pk=reservation.pk)
    EncounterFinancialRecord.objects.select_for_update().get(pk=record_id)
    reservation = WalletReservation.objects.select_for_update(of=("self",)).select_related(
        "wallet", "financial_record"
    ).get(pk=reservation.pk)
    OrganizationWallet.objects.select_for_update().get(pk=reservation.wallet_id)
    if idempotency_key:
        existing = WalletLedgerEntry.objects.filter(idempotency_key=idempotency_key).first()
        if existing:
            return reservation
    amount = _money(amount if amount is not None else reservation.remaining_amount)
    if amount > reservation.remaining_amount:
        raise ValidationError("Release amount exceeds the remaining reservation.")
    if reservation.status in {WalletReservation.Status.RELEASED, WalletReservation.Status.CAPTURED}:
        raise ValidationError("This reservation is already closed.")

    WalletLedgerEntry.objects.create(
        wallet=reservation.wallet,
        entry_type=WalletLedgerEntry.EntryType.RESERVATION_RELEASE,
        available_delta=amount,
        reserved_delta=-amount,
        currency=reservation.currency,
        financial_record=reservation.financial_record,
        reservation=reservation,
        idempotency_key=idempotency_key or f"release:{reservation.id}:{reservation.released_amount}:{amount}",
        reference=reference or reservation.reference,
        description=f"Released wallet reservation for {reservation.financial_record}",
        actor=actor,
    )
    reservation.released_amount += amount
    if reservation.remaining_amount == 0:
        reservation.status = WalletReservation.Status.RELEASED
        reservation.released_at = timezone.now()
    else:
        reservation.status = WalletReservation.Status.PARTIALLY_RELEASED
    reservation.save(update_fields=["released_amount", "status", "released_at", "updated_at"])

    record = reservation.financial_record
    previous_status = record.status
    if record.outstanding_amount > 0:
        record.status = EncounterFinancialRecord.Status.AWAITING_PAYMENT
        record.financially_releasable = False
        record.save(update_fields=["status", "financially_releasable", "updated_at"])
    _audit(
        record,
        "wallet_reservation_released",
        actor=actor,
        previous_status=previous_status,
        details={"reservation_id": reservation.id, "amount": str(amount)},
    )
    return reservation


@transaction.atomic
def refund_to_wallet(wallet, amount, idempotency_key, financial_record=None, actor=None, reference="", related_entry=None):
    from .models import OrganizationWallet, WalletLedgerEntry

    amount = _money(amount)
    idempotency_key = _require_idempotency_key(idempotency_key)
    wallet = OrganizationWallet.objects.select_for_update().get(pk=wallet.pk)
    existing = WalletLedgerEntry.objects.filter(idempotency_key=idempotency_key).first()
    if existing:
        return existing
    entry = WalletLedgerEntry.objects.create(
        wallet=wallet,
        entry_type=WalletLedgerEntry.EntryType.REFUND,
        available_delta=amount,
        reserved_delta=Decimal("0.00"),
        currency=wallet.currency,
        financial_record=financial_record,
        related_entry=related_entry,
        idempotency_key=idempotency_key,
        reference=reference,
        description="Wallet refund",
        actor=actor,
    )
    if financial_record:
        previous_status = financial_record.status
        financial_record.status = EncounterFinancialRecord.Status.REFUNDED
        financial_record.financially_releasable = False
        financial_record.save(update_fields=["status", "financially_releasable", "updated_at"])
        _audit(
            financial_record,
            "wallet_refund_recorded",
            actor=actor,
            previous_status=previous_status,
            details={"amount": str(amount), "wallet_id": wallet.id},
        )
    return entry


@transaction.atomic
def reserve_financial_record_from_originating_wallet(financial_record, actor=None, reference=""):
    from .models import OrganizationWallet, WalletReservation

    record = EncounterFinancialRecord.objects.select_for_update(of=("self",)).select_related(
        "encounter", "encounter__originating_organization",
        "payer_organization"
    ).get(pk=financial_record.pk)
    if record.status not in {
        EncounterFinancialRecord.Status.AWAITING_PAYMENT,
        EncounterFinancialRecord.Status.PRICED,
    }:
        existing = record.wallet_reservations.filter(
            status__in=[
                WalletReservation.Status.ACTIVE,
                WalletReservation.Status.PARTIALLY_CAPTURED,
            ]
        ).first()
        if existing:
            return existing
        raise ValidationError("This financial record is not eligible for an automatic wallet reservation.")
    organization = record.payer_organization or resolve_payer_organization(record.encounter)
    if organization is None:
        raise ValidationError("No organisation wallet applies to this payment pathway.")
    try:
        wallet = OrganizationWallet.objects.get(
            organization=organization, currency=record.currency, is_active=True
        )
    except OrganizationWallet.DoesNotExist as exc:
        raise ValidationError("The originating organisation has no active wallet for this currency.") from exc
    return reserve_wallet_funds(
        wallet=wallet,
        financial_record=record,
        amount=record.outstanding_amount,
        idempotency_key=f"financial-record:{record.id}:auto-reserve",
        actor=actor,
        reference=reference or f"EFR-{record.id}",
    )


@transaction.atomic
def approve_service_allowance(allowance, actor=None):
    allowance = ServiceAllowance.objects.select_for_update().get(pk=allowance.pk)
    if allowance.status == ServiceAllowance.Status.ACTIVE:
        return allowance
    if allowance.status != ServiceAllowance.Status.DRAFT:
        raise ValidationError("Only a draft allowance can be approved.")
    allowance.full_clean()
    if allowance.expires_at <= timezone.now():
        raise ValidationError("An expired allowance cannot be approved.")
    allowance.status = ServiceAllowance.Status.ACTIVE
    allowance.approved_by = actor
    allowance.approved_at = timezone.now()
    allowance.save(update_fields=["status", "approved_by", "approved_at", "updated_at"])
    return allowance


@transaction.atomic
def reserve_service_allowance(financial_record, actor=None):
    """Reserve non-cash service authority; never mark a record releasable."""
    record = EncounterFinancialRecord.objects.select_for_update(of=("self",)).select_related(
        "contract", "payer_organization"
    ).get(pk=financial_record.pk)
    existing = ServiceAllowanceReservation.objects.select_for_update().filter(
        financial_record=record, status=ServiceAllowanceReservation.Status.ACTIVE
    ).first()
    if existing:
        return existing
    if record.status not in {
        EncounterFinancialRecord.Status.AWAITING_PAYMENT,
        EncounterFinancialRecord.Status.PRICED,
        EncounterFinancialRecord.Status.APPROVED_CREDIT,
    }:
        raise ValidationError("This financial record is not eligible for a service allowance.")
    if not record.payer_organization_id:
        raise ValidationError("A service allowance requires an organisation payer.")

    today = timezone.localdate()
    ServiceAllowance.objects.select_for_update().filter(
        organization=record.payer_organization,
        status=ServiceAllowance.Status.ACTIVE,
        expires_at__lte=timezone.now(),
    ).update(status=ServiceAllowance.Status.EXPIRED)
    candidates = ServiceAllowance.objects.select_for_update().filter(
        organization=record.payer_organization,
        currency=record.currency,
        status=ServiceAllowance.Status.ACTIVE,
        valid_from__lte=today,
        expires_at__gt=timezone.now(),
    ).filter(Q(contract__isnull=True) | Q(contract=record.contract)).order_by("expires_at", "id")

    amount = record.outstanding_amount
    for allowance in candidates:
        active = allowance.reservations.filter(status=ServiceAllowanceReservation.Status.ACTIVE)
        used_amount = active.aggregate(total=models.Sum("amount"))["total"] or Decimal("0.00")
        used_patients = active.count()
        if allowance.monetary_limit is not None and used_amount + amount > allowance.monetary_limit:
            continue
        if allowance.patient_limit is not None and used_patients + 1 > allowance.patient_limit:
            continue
        reservation = ServiceAllowanceReservation.objects.create(
            allowance=allowance, financial_record=record, amount=amount,
            currency=record.currency, actor=actor,
        )
        amount_exhausted = (
            allowance.monetary_limit is not None
            and used_amount + amount >= allowance.monetary_limit
        )
        patients_exhausted = (
            allowance.patient_limit is not None
            and used_patients + 1 >= allowance.patient_limit
        )
        if amount_exhausted or patients_exhausted:
            allowance.status = ServiceAllowance.Status.EXHAUSTED
            allowance.save(update_fields=["status", "updated_at"])
        previous_status = record.status
        record.status = EncounterFinancialRecord.Status.APPROVED_CREDIT
        record.secured_at = record.secured_at or timezone.now()
        record.financially_releasable = False
        record.exception_reason = "Service permitted under allowance; genuine funding is still required."
        record.save(update_fields=[
            "status", "secured_at", "financially_releasable", "exception_reason", "updated_at"
        ])
        _audit(record, "service_allowance_reserved", actor=actor, previous_status=previous_status,
               details={"allowance_id": allowance.id, "reservation_id": reservation.id})
        return reservation
    raise ValidationError("No active service allowance has sufficient monetary and patient capacity.")


@transaction.atomic
def fund_allowance_reservation(financial_record, actor=None, reference=""):
    """Replace an allowance with cash already present in the organisation wallet."""
    record = EncounterFinancialRecord.objects.select_for_update().get(pk=financial_record.pk)
    allowance_reservation = ServiceAllowanceReservation.objects.select_for_update().filter(
        financial_record=record, status=ServiceAllowanceReservation.Status.ACTIVE
    ).first()
    if not allowance_reservation:
        return reserve_financial_record_from_originating_wallet(record, actor=actor, reference=reference)
    previous_status = record.status
    record.status = EncounterFinancialRecord.Status.AWAITING_PAYMENT
    record.save(update_fields=["status", "updated_at"])
    wallet_reservation = reserve_financial_record_from_originating_wallet(
        record, actor=actor, reference=reference
    )
    allowance_reservation.status = ServiceAllowanceReservation.Status.FUNDED
    allowance_reservation.closed_at = timezone.now()
    allowance_reservation.save(update_fields=["status", "closed_at", "updated_at"])
    allowance = ServiceAllowance.objects.select_for_update().get(pk=allowance_reservation.allowance_id)
    if allowance.status == ServiceAllowance.Status.EXHAUSTED and allowance.expires_at > timezone.now():
        allowance.status = ServiceAllowance.Status.ACTIVE
        allowance.save(update_fields=["status", "updated_at"])
    record.exception_reason = ""
    record.save(update_fields=["exception_reason", "updated_at"])
    _audit(record, "service_allowance_funded", actor=actor, previous_status=previous_status,
           details={"allowance_reservation_id": allowance_reservation.id,
                    "wallet_reservation_id": wallet_reservation.id})
    return wallet_reservation


@transaction.atomic
def capture_financial_record_wallet_reservation(financial_record, actor=None, reference=""):
    from .models import WalletReservation

    record = EncounterFinancialRecord.objects.select_for_update().get(pk=financial_record.pk)
    sponsorship = EncounterSponsorship.objects.select_for_update().filter(
        financial_record=record,
        status=EncounterSponsorship.Status.APPROVED,
    ).first()
    if sponsorship:
        capture_encounter_sponsorship(sponsorship, actor=actor)
        return WalletReservation.objects.get(pk=sponsorship.reservation_id)
    reservation = record.wallet_reservations.filter(
        status__in=[WalletReservation.Status.ACTIVE, WalletReservation.Status.PARTIALLY_CAPTURED]
    ).order_by("created_at").first()
    if not reservation:
        raise ValidationError("No active wallet reservation exists for this financial record.")
    return capture_wallet_reservation(
        reservation,
        amount=reservation.remaining_amount,
        idempotency_key=f"financial-record:{record.id}:auto-capture",
        actor=actor,
        reference=reference or reservation.reference,
    )


@transaction.atomic
def earn_financial_record_allocations(financial_record, actor=None):
    """Mark frozen shares as earned exactly once; callers decide the clinical trigger."""
    record = EncounterFinancialRecord.objects.select_for_update().get(pk=financial_record.pk)
    if record.disposition == record.Disposition.COMPLIMENTARY:
        return record
    if not record.financially_releasable:
        raise ValidationError("This financial record is not covered and cannot earn allocations.")
    pending = record.allocations.select_for_update().filter(
        status=EncounterAllocation.Status.PENDING_SERVICE
    )
    if not pending.exists():
        recognize_service_partner_earning(record, trigger_source="allocation_earning")
        return record
    earned_at = timezone.now()
    count = pending.update(status=EncounterAllocation.Status.EARNED, earned_at=earned_at)
    _audit(
        record,
        "allocations_earned",
        actor=actor,
        previous_status=record.status,
        details={"allocation_count": count, "earned_at": earned_at.isoformat()},
    )
    recognize_service_partner_earning(record, trigger_source="allocation_earning")
    return record


@transaction.atomic
def capture_finance_for_hospital_publication(encounter, actor=None):
    """Cover and earn a hospital-referred service at the publication boundary.

    Report submission/clinical completion must never capture a hospital-funded
    service. The controlled Ops release endpoint is the only automatic capture
    boundary for this pathway.
    """
    record = EncounterFinancialRecord.objects.select_for_update().filter(
        encounter=encounter
    ).first()
    if record is None:
        record = price_encounter(encounter, actor=actor)
    else:
        record.refresh_from_db()

    if record.service_pathway != EncounterFinancialRecord.ServicePathway.HOSPITAL_REFERRED:
        raise ValidationError("This financial trigger only applies to hospital-referred services.")

    if record.status == EncounterFinancialRecord.Status.APPROVED_CREDIT:
        try:
            fund_allowance_reservation(
                record, actor=actor, reference=f"EFR-{record.id}-HOSPITAL-FUNDING"
            )
        except ValidationError as exc:
            raise ValidationError(
                "PAYMENT_REQUIRED: This report is on financial hold until its service is fully funded."
            ) from exc
        record.refresh_from_db()

    if record.status == EncounterFinancialRecord.Status.WALLET_RESERVED:
        capture_financial_record_wallet_reservation(
            record,
            actor=actor,
            reference=f"EFR-{record.id}-HOSPITAL-PUBLICATION",
        )
        record.refresh_from_db()

    if not record.financially_releasable:
        raise ValidationError(
            "PAYMENT_REQUIRED: This report is on financial hold until its service is fully funded."
        )

    earn_financial_record_allocations(record, actor=actor)
    record.refresh_from_db()
    return record


@transaction.atomic
def create_settlement_batch(beneficiary_organization, period_start, period_end, currency="NGN", actor=None):
    from .complimentary import require_role
    require_role(actor, "operator")
    from .models import EncounterAllocation, SettlementBatch, SettlementItem

    if not period_start or not period_end:
        raise ValidationError("Valid settlement period_start and period_end dates are required.")
    if period_end < period_start:
        raise ValidationError("Settlement period end cannot precede its start.")
    from organizations.models import Organization
    Organization.objects.select_for_update().get(pk=beneficiary_organization.pk)
    allocations = EncounterAllocation.objects.select_for_update(of=("self",)).filter(
        beneficiary_organization=beneficiary_organization,
        currency=currency,
        status=EncounterAllocation.Status.EARNED,
        financial_record__financially_releasable=True,
        financial_record__captured_at__date__gte=period_start,
        financial_record__captured_at__date__lte=period_end,
    ).exclude(
        settlement_items__batch__status__in=[
            SettlementBatch.Status.DRAFT,
            SettlementBatch.Status.APPROVED,
            SettlementBatch.Status.PAID,
        ]
    ).order_by("pk")
    allocations = list(allocations)
    if not allocations:
        raise ValidationError("No unsettled allocations were found for this beneficiary and period.")
    batch = SettlementBatch.objects.create(
        beneficiary_organization=beneficiary_organization,
        currency=currency,
        period_start=period_start,
        period_end=period_end,
        prepared_by=actor,
    )
    items = [
        SettlementItem(batch=batch, allocation=a, amount=a.amount, currency=a.currency)
        for a in allocations
    ]
    SettlementItem.objects.bulk_create(items)
    batch.total_amount = sum((item.amount for item in items), Decimal("0.00"))
    batch.save(update_fields=["total_amount", "updated_at"])
    return batch


@transaction.atomic
def approve_settlement_batch(batch, actor=None):
    from .complimentary import require_role
    require_role(actor, "approver")
    from .models import EncounterAllocation, SettlementBatch

    batch = SettlementBatch.objects.select_for_update().get(pk=batch.pk)
    if actor is not None and batch.prepared_by_id == getattr(actor, "id", None):
        raise ValidationError("Maker-checker control: the preparer cannot approve this settlement.")
    if batch.status == SettlementBatch.Status.APPROVED:
        return batch
    if batch.status != SettlementBatch.Status.DRAFT:
        raise ValidationError("Only draft settlement batches can be approved.")
    batch.status = SettlementBatch.Status.APPROVED
    batch.approved_by = actor
    batch.approved_at = timezone.now()
    batch.save(update_fields=["status", "approved_by", "approved_at", "updated_at"])
    EncounterAllocation.objects.filter(
        settlement_items__batch=batch,
        status=EncounterAllocation.Status.EARNED,
    ).update(status=EncounterAllocation.Status.SETTLEMENT_PENDING)
    return batch


@transaction.atomic
def mark_settlement_batch_paid(batch, external_reference, actor=None, payment_evidence=None):
    from .complimentary import require_role
    require_role(actor, "operator")
    from .models import EncounterAllocation, EncounterFinancialRecord, SettlementBatch

    batch = SettlementBatch.objects.select_for_update().prefetch_related(
        "items__allocation__financial_record"
    ).get(pk=batch.pk)
    if batch.status == SettlementBatch.Status.PAID:
        if str(external_reference or "").strip() == batch.external_reference:
            return batch
        raise ValidationError("Settlement was already paid with a different reference.")
    if batch.status != SettlementBatch.Status.APPROVED:
        raise ValidationError("Only approved settlement batches can be marked paid.")
    external_reference = str(external_reference or "").strip()
    if not external_reference:
        raise ValidationError("An external settlement reference is required.")
    if SettlementBatch.objects.exclude(pk=batch.pk).filter(external_reference=external_reference).exists():
        raise ValidationError("This external settlement reference has already been used.")
    if payment_evidence is None:
        raise ValidationError("Payment evidence is required before a settlement can be marked paid.")
    # Match earning/correction paths: financial records before allocation updates.
    record_ids = {item.allocation.financial_record_id for item in batch.items.all()}
    records = list(EncounterFinancialRecord.objects.select_for_update().filter(id__in=record_ids).order_by("pk"))
    batch.status = SettlementBatch.Status.PAID
    batch.external_reference = external_reference
    batch.payment_evidence = payment_evidence
    batch.paid_by = actor
    batch.paid_at = timezone.now()
    batch.save(update_fields=["status", "external_reference", "payment_evidence", "paid_by", "paid_at", "updated_at"])
    EncounterAllocation.objects.filter(settlement_items__batch=batch).update(
        status=EncounterAllocation.Status.SETTLED,
        settled_at=batch.paid_at,
    )

    for record in records:
        if not record.allocations.exclude(settlement_items__batch__status=SettlementBatch.Status.PAID).exists():
            previous_status = record.status
            record.status = EncounterFinancialRecord.Status.SETTLED
            record.settled_at = timezone.now()
            record.save(update_fields=["status", "settled_at", "updated_at"])
            _audit(
                record,
                "settlement_paid",
                actor=actor,
                previous_status=previous_status,
                details={"settlement_batch_id": batch.id, "external_reference": external_reference},
            )
    return batch


@transaction.atomic
def cancel_settlement_batch(batch, reason, actor=None):
    from .complimentary import require_role
    require_role(actor, "operator")
    from .models import EncounterAllocation, SettlementBatch

    batch = SettlementBatch.objects.select_for_update().get(pk=batch.pk)
    if batch.status != SettlementBatch.Status.DRAFT:
        raise ValidationError("Only draft settlement batches can be cancelled.")
    reason = str(reason or "").strip()
    if not reason:
        raise ValidationError("A settlement cancellation reason is required.")
    EncounterAllocation.objects.filter(
        settlement_items__batch=batch,
        status=EncounterAllocation.Status.SETTLEMENT_PENDING,
    ).update(status=EncounterAllocation.Status.EARNED)
    batch.status = SettlementBatch.Status.CANCELLED
    batch.cancelled_by = actor
    batch.cancelled_at = timezone.now()
    batch.cancellation_reason = reason
    batch.save(update_fields=["status", "cancelled_by", "cancelled_at", "cancellation_reason", "updated_at"])
    return batch


@transaction.atomic
def approve_financial_record_credit(financial_record, actor=None):
    record = EncounterFinancialRecord.objects.select_for_update(of=("self",)).select_related("contract").get(
        pk=financial_record.pk
    )
    if record.disposition == record.Disposition.COMPLIMENTARY:
        raise ValidationError("Complimentary service cannot receive credit.")
    if not record.contract or not record.contract.credit_allowed:
        raise ValidationError("The active contract does not permit credit.")
    previous_status = record.status
    record.status = EncounterFinancialRecord.Status.APPROVED_CREDIT
    record.secured_at = record.secured_at or timezone.now()
    record.financially_releasable = False
    record.exception_reason = ""
    record.save(update_fields=[
        "status", "secured_at", "financially_releasable", "exception_reason", "updated_at"
    ])
    _audit(record, "credit_approved", actor=actor, previous_status=previous_status)
    return record


@transaction.atomic
def cancel_financial_record(financial_record, actor=None, reason="Encounter cancelled"):
    from .models import WalletReservation

    record = EncounterFinancialRecord.objects.select_for_update().get(pk=financial_record.pk)
    if record.disposition == record.Disposition.COMPLIMENTARY:
        raise ValidationError("Approved complimentary disposition cannot be cancelled here.")
    allowance_reservation = ServiceAllowanceReservation.objects.select_for_update().filter(
        financial_record=record, status=ServiceAllowanceReservation.Status.ACTIVE
    ).first()
    if allowance_reservation:
        allowance_reservation.status = ServiceAllowanceReservation.Status.RELEASED
        allowance_reservation.closed_at = timezone.now()
        allowance_reservation.save(update_fields=["status", "closed_at", "updated_at"])
        allowance = ServiceAllowance.objects.select_for_update().get(pk=allowance_reservation.allowance_id)
        if allowance.status == ServiceAllowance.Status.EXHAUSTED and allowance.expires_at > timezone.now():
            allowance.status = ServiceAllowance.Status.ACTIVE
            allowance.save(update_fields=["status", "updated_at"])
    for reservation in record.wallet_reservations.filter(
        status__in=[WalletReservation.Status.ACTIVE, WalletReservation.Status.PARTIALLY_CAPTURED]
    ):
        if reservation.remaining_amount > 0:
            release_wallet_reservation(
                reservation,
                amount=reservation.remaining_amount,
                idempotency_key=f"financial-record:{record.id}:cancel-release:{reservation.id}",
                actor=actor,
                reference=f"EFR-{record.id}-CANCEL",
            )
    previous_status = record.status
    record.refresh_from_db()
    if record.status != EncounterFinancialRecord.Status.CAPTURED:
        record.status = EncounterFinancialRecord.Status.CANCELLED
        record.financially_releasable = False
        record.exception_reason = reason
        record.save(update_fields=["status", "financially_releasable", "exception_reason", "updated_at"] )
        _audit(record, "encounter_finance_cancelled", actor=actor, previous_status=previous_status, details={"reason": reason})
    return record


@transaction.atomic
def sync_encounter_finance_lifecycle(encounter, actor=None):
    """Idempotently align finance with the encounter clinical lifecycle.

    scheduled/in-progress: price and secure by wallet or approved credit
    clinic-direct completed: capture and earn the service
    hospital-referred completed: retain the reservation until Ops publication
    cancelled: release unused reservation and cancel finance record

    Clinical work is not deleted when finance cannot progress. Instead the
    financial record is placed in exception for Ops follow-up.
    """
    record = ensure_financial_record(encounter)

    if record.disposition == record.Disposition.COMPLIMENTARY:
        return record

    if encounter.screening_status == "cancelled":
        return cancel_financial_record(record, actor=actor)

    if record.status in {
        EncounterFinancialRecord.Status.UNPRICED,
        EncounterFinancialRecord.Status.EXCEPTION,
    }:
        record = price_encounter(encounter, actor=actor, force=True)

    responsibility = (encounter.payment_responsibility or "").strip()
    if responsibility == "waived":
        previous_status = record.status
        record.status = EncounterFinancialRecord.Status.FINANCIALLY_SECURED
        record.outstanding_amount = Decimal("0.00")
        record.secured_at = record.secured_at or timezone.now()
        record.exception_reason = ""
        record.save(update_fields=["status", "outstanding_amount", "secured_at", "exception_reason", "updated_at"] )
        _audit(record, "payment_waived", actor=actor, previous_status=previous_status)
        return record

    if responsibility in {"hospital", "clinic", "programme"} and record.status in {
        EncounterFinancialRecord.Status.AWAITING_PAYMENT,
        EncounterFinancialRecord.Status.PRICED,
    }:
        try:
            reserve_financial_record_from_originating_wallet(
                record, actor=actor, reference=f"EFR-{record.id}-AUTO"
            )
        except ValidationError:
            try:
                reserve_service_allowance(record, actor=actor)
            except ValidationError as funding_exc:
                if record.contract and record.contract.credit_allowed:
                    approve_financial_record_credit(record, actor=actor)
                else:
                    # Pricing is a durable fact even when funding is unavailable.
                    # Do not let the surrounding atomic lifecycle roll back the
                    # contract/rule/charge/allocation snapshot: Ops needs that
                    # priced state for sponsorship or complimentary disposition.
                    record.refresh_from_db()
                    previous_status = record.status
                    record.status = EncounterFinancialRecord.Status.EXCEPTION
                    record.financially_releasable = False
                    messages = getattr(funding_exc, "messages", None) or [str(funding_exc)]
                    record.exception_reason = "; ".join(str(message) for message in messages)
                    record.save(update_fields=[
                        "status", "financially_releasable", "exception_reason", "updated_at"
                    ])
                    _audit(
                        record,
                        "automatic_funding_unavailable",
                        actor=actor,
                        previous_status=previous_status,
                        details={"reason": record.exception_reason},
                    )
                    return record
        record.refresh_from_db()

    if (
        encounter.screening_status == "completed"
        and record.service_pathway == EncounterFinancialRecord.ServicePathway.CLINIC_DIRECT
    ):
        if record.status == EncounterFinancialRecord.Status.APPROVED_CREDIT:
            try:
                fund_allowance_reservation(
                    record, actor=actor, reference=f"EFR-{record.id}-COMPLETION-FUNDING"
                )
            except ValidationError:
                pass
            record.refresh_from_db()
        if record.status == EncounterFinancialRecord.Status.WALLET_RESERVED:
            capture_financial_record_wallet_reservation(
                record, actor=actor, reference=f"EFR-{record.id}-COMPLETE"
            )
            record.refresh_from_db()
        record.refresh_from_db()
        if record.financially_releasable:
            earn_financial_record_allocations(record, actor=actor)

    return record


def _session_snapshot(session):
    branch = session.service_branch
    partner = session.service_partner
    return {
        "session_reference": session.session_reference,
        "service_date": session.service_date.isoformat(),
        "location_type": session.location_type,
        "participating_organization_id": session.participating_organization_id,
        "participating_organization_code": session.participating_organization.clinic_id,
        "participating_organization_name": session.participating_organization.name,
        "service_branch_id": session.service_branch_id,
        "service_branch_name": branch.name if branch else "",
        "provider_type": session.provider_type,
        "service_partner_id": session.service_partner_id,
        "service_partner_code": partner.clinic_id if partner else "",
        "service_partner_name": partner.name if partner else "",
        "camera_team_rate": str(session.camera_team_rate),
        "sentinel_arranged_transport": session.sentinel_arranged_transport,
        "logistics_allocation_rate": str(session.logistics_allocation_rate),
        "currency": session.currency,
        "configuration_version": session.configuration_version,
    }


@transaction.atomic
def attach_encounter_to_service_session(encounter, session, actor):
    from encounters.models import AssessmentServiceSession, ScreeningEncounter
    from .models import FinanceControlAudit

    session = AssessmentServiceSession.objects.select_for_update(of=("self",)).select_related(
        "participating_organization", "service_branch", "service_partner"
    ).get(pk=session.pk)
    encounter = ScreeningEncounter.objects.select_for_update().get(pk=encounter.pk)
    if encounter.service_session_id == session.id and encounter.service_delivery_snapshot:
        return encounter
    if encounter.service_session_id or encounter.service_delivery_snapshot:
        raise ValidationError("This encounter already has an immutable service-session snapshot.")
    if session.status != AssessmentServiceSession.Status.ACTIVE:
        raise ValidationError("Only an active service session can accept encounters.")
    if encounter.encounter_date != session.service_date:
        raise ValidationError("Encounter date must match the service-session date.")
    if encounter.originating_organization_id != session.participating_organization_id:
        raise ValidationError("Encounter does not belong to the participating organisation.")
    if session.service_branch_id:
        if encounter.service_branch_id != session.service_branch_id:
            raise ValidationError("Encounter branch must match the service-session branch.")
    elif encounter.service_branch_id:
        raise ValidationError("A branch-specific encounter requires a branch-specific service session.")
    snapshot = _session_snapshot(session)
    ScreeningEncounter.objects.filter(pk=encounter.pk).update(
        service_session=session,
        service_delivery_snapshot=snapshot,
        updated_at=timezone.now(),
    )
    encounter.service_session = session
    encounter.service_delivery_snapshot = snapshot
    FinanceControlAudit.objects.create(
        action="service_session_encounter_attached", actor=actor,
        metadata={
            "session_id": session.id,
            "session_reference": session.session_reference,
            "encounter_id": encounter.id,
            "encounter_reference": encounter.encounter_id,
            "configuration_version": session.configuration_version,
        },
    )
    return encounter


def _sponsorship_event(sponsorship, action, actor, source, target, key, reason="", metadata=None):
    return SponsorshipEvent.objects.create(
        sponsorship=sponsorship, action=action, actor=actor,
        source_status=source, target_status=target, reason=str(reason or "").strip(),
        idempotency_key=key, metadata=metadata or {},
    )


@transaction.atomic
def create_encounter_sponsorship(*, encounter, sponsor_wallet, category, reason,
                                 idempotency_key, actor):
    key = _require_idempotency_key(idempotency_key)
    existing = EncounterSponsorship.objects.filter(idempotency_key=key).first()
    if existing:
        return existing
    if EncounterSponsorship.objects.filter(encounter=encounter).exists():
        raise ValidationError("This encounter already has a sponsorship record.")
    if not is_eligible_sentinel_treasury_wallet(sponsor_wallet):
        raise ValidationError("Sponsorship requires an eligible Sentinel treasury wallet.")
    record = ensure_financial_record(encounter)
    if record.status in {EncounterFinancialRecord.Status.UNPRICED, EncounterFinancialRecord.Status.EXCEPTION}:
        contract_override = None
        if not resolve_payer_organization(encounter) and encounter.originating_organization_id:
            contract_override = _active_for_date(
                PartnerContract.objects.filter(
                    organization=encounter.originating_organization,
                    programme=encounter.programme,
                    status=PartnerContract.Status.ACTIVE,
                ),
                encounter.encounter_date,
            ).order_by("-effective_from", "-id").first()
        record = price_encounter(
            encounter, actor=actor, force=True, contract_override=contract_override
        )
    if not record.pricing_rule_id or record.gross_amount <= 0:
        raise ValidationError("Approved standard pricing is required before sponsorship.")
    if record.captured_at or record.status in {
        EncounterFinancialRecord.Status.CAPTURED,
        EncounterFinancialRecord.Status.SETTLED,
    }:
        raise ValidationError("This encounter has already been financially captured.")
    if record.wallet_reservations.exclude(status__in=["released", "cancelled"]).exists():
        raise ValidationError("This encounter already has a wallet reservation.")
    allocations = [
        {
            "role": allocation.beneficiary_role,
            "organization_id": allocation.beneficiary_organization_id,
            "organization": allocation.beneficiary_organization.name if allocation.beneficiary_organization else "",
            "label": allocation.label,
            "amount": str(allocation.amount),
        }
        for allocation in record.allocations.select_related("beneficiary_organization").order_by("id")
    ]
    sponsorship = EncounterSponsorship(
        encounter=encounter, financial_record=record, sponsor_wallet=sponsor_wallet,
        category=category, reason=str(reason or "").strip(), currency=record.currency,
        patient_amount=Decimal("0.00"), gross_service_value=record.gross_amount,
        pricing_snapshot=record.pricing_snapshot, allocation_snapshot=allocations,
        idempotency_key=key, created_by=actor,
    )
    sponsorship.full_clean()
    try:
        with transaction.atomic():
            sponsorship.save()
    except IntegrityError as exc:
        existing = EncounterSponsorship.objects.filter(idempotency_key=key).first()
        if existing:
            return existing
        if EncounterSponsorship.objects.filter(encounter=encounter).exists():
            raise ValidationError("This encounter already has a sponsorship record.") from exc
        raise ValidationError("The sponsorship request conflicted with another update; refresh and retry.") from exc
    _sponsorship_event(
        sponsorship, "created", actor, "", sponsorship.status,
        f"sponsorship:{sponsorship.pk}:created",
        reason=sponsorship.reason,
        metadata={"encounter_reference": encounter.encounter_id, "gross_service_value": str(record.gross_amount)},
    )
    return sponsorship


@transaction.atomic
def submit_encounter_sponsorship(sponsorship, *, actor):
    sponsorship = EncounterSponsorship.objects.select_for_update().get(pk=sponsorship.pk)
    if sponsorship.status == EncounterSponsorship.Status.SUBMITTED:
        return sponsorship
    if sponsorship.status != EncounterSponsorship.Status.DRAFT:
        raise ValidationError("Only a draft sponsorship can be submitted.")
    source = sponsorship.status
    sponsorship.status = EncounterSponsorship.Status.SUBMITTED
    sponsorship.submitted_at = timezone.now()
    sponsorship.save(update_fields=["status", "submitted_at", "updated_at"])
    _sponsorship_event(sponsorship, "submitted", actor, source, sponsorship.status,
                       f"sponsorship:{sponsorship.pk}:submitted", reason=sponsorship.reason)
    return sponsorship


@transaction.atomic
def decide_encounter_sponsorship(sponsorship, *, actor, approve, reason=""):
    record_id = EncounterSponsorship.objects.values_list("financial_record_id", flat=True).get(pk=sponsorship.pk)
    EncounterFinancialRecord.objects.select_for_update().get(pk=record_id)
    sponsorship = EncounterSponsorship.objects.select_for_update(of=("self",)).select_related(
        "sponsor_wallet__organization", "financial_record", "encounter"
    ).get(pk=sponsorship.pk)
    if approve and sponsorship.status == EncounterSponsorship.Status.APPROVED:
        return sponsorship
    if sponsorship.status != EncounterSponsorship.Status.SUBMITTED:
        raise ValidationError("Only a submitted sponsorship can be decided.")
    if sponsorship.created_by_id == getattr(actor, "id", None):
        raise ValidationError("Maker-checker control: the creator cannot decide this sponsorship.")
    decision_reason = str(reason or "").strip()
    if not approve and not decision_reason:
        raise ValidationError("A rejection reason is required.")
    source = sponsorship.status
    if approve:
        wallet = OrganizationWallet.objects.select_for_update().get(pk=sponsorship.sponsor_wallet_id)
        record = EncounterFinancialRecord.objects.select_for_update().get(pk=sponsorship.financial_record_id)
        if not is_eligible_sentinel_treasury_wallet(wallet):
            raise ValidationError("The Sentinel sponsor wallet is unavailable.")
        if record.captured_at or record.status not in {
            EncounterFinancialRecord.Status.PRICED,
            EncounterFinancialRecord.Status.AWAITING_PAYMENT,
        }:
            raise ValidationError("The encounter is no longer eligible for sponsorship.")
        if record.gross_amount != sponsorship.gross_service_value or not record.pricing_rule_id:
            raise ValidationError("The approved pricing snapshot no longer matches this sponsorship.")
        if wallet.available_balance < sponsorship.gross_service_value:
            raise ValidationError("Insufficient genuine Sentinel funds for this sponsorship.")
        record.payer_type = EncounterFinancialRecord.PayerType.PROGRAMME
        record.payer_organization = wallet.organization
        record.collector_type = EncounterFinancialRecord.CollectorType.SENTINEL
        record.payment_method = EncounterFinancialRecord.PaymentMethod.WALLET
        record.outstanding_amount = sponsorship.gross_service_value
        record.save(update_fields=[
            "payer_type", "payer_organization", "collector_type", "payment_method",
            "outstanding_amount", "updated_at",
        ])
        reservation = reserve_wallet_funds(
            wallet, record, sponsorship.gross_service_value,
            f"sponsorship:{sponsorship.pk}:reservation", actor=actor,
            reference=sponsorship.sponsorship_reference,
        )
        sponsorship.status = EncounterSponsorship.Status.APPROVED
        sponsorship.reservation = reservation
    else:
        sponsorship.status = EncounterSponsorship.Status.REJECTED
    sponsorship.decided_by = actor
    sponsorship.decided_at = timezone.now()
    sponsorship.decision_reason = decision_reason
    sponsorship.save(update_fields=[
        "status", "reservation", "decided_by", "decided_at", "decision_reason", "updated_at"
    ])
    _sponsorship_event(
        sponsorship, "approved" if approve else "rejected", actor, source,
        sponsorship.status, f"sponsorship:{sponsorship.pk}:decision",
        reason=decision_reason or sponsorship.reason,
        metadata={"reservation_id": sponsorship.reservation_id},
    )
    return sponsorship


@transaction.atomic
def capture_encounter_sponsorship(sponsorship, *, actor):
    record_id = EncounterSponsorship.objects.values_list("financial_record_id", flat=True).get(pk=sponsorship.pk)
    EncounterFinancialRecord.objects.select_for_update().get(pk=record_id)
    sponsorship = EncounterSponsorship.objects.select_for_update(of=("self",)).select_related(
        "reservation", "financial_record"
    ).get(pk=sponsorship.pk)
    if sponsorship.status == EncounterSponsorship.Status.CAPTURED:
        return sponsorship
    if sponsorship.status != EncounterSponsorship.Status.APPROVED or not sponsorship.reservation_id:
        raise ValidationError("Only an approved sponsorship can be captured.")
    capture_wallet_reservation(
        sponsorship.reservation, amount=sponsorship.gross_service_value,
        idempotency_key=f"sponsorship:{sponsorship.pk}:capture",
        actor=actor, reference=sponsorship.sponsorship_reference,
    )
    source = sponsorship.status
    sponsorship.status = EncounterSponsorship.Status.CAPTURED
    sponsorship.captured_at = timezone.now()
    sponsorship.save(update_fields=["status", "captured_at", "updated_at"])
    _sponsorship_event(sponsorship, "captured", actor, source, sponsorship.status,
                       f"sponsorship:{sponsorship.pk}:captured", reason=sponsorship.reason)
    return sponsorship


@transaction.atomic
def cancel_encounter_sponsorship(sponsorship, *, actor, reason):
    record_id = EncounterSponsorship.objects.values_list("financial_record_id", flat=True).get(pk=sponsorship.pk)
    EncounterFinancialRecord.objects.select_for_update().get(pk=record_id)
    sponsorship = EncounterSponsorship.objects.select_for_update(of=("self",)).select_related("reservation").get(pk=sponsorship.pk)
    if sponsorship.status == EncounterSponsorship.Status.CANCELLED:
        return sponsorship
    if sponsorship.status not in {
        EncounterSponsorship.Status.DRAFT,
        EncounterSponsorship.Status.SUBMITTED,
        EncounterSponsorship.Status.APPROVED,
    }:
        raise ValidationError("A captured or rejected sponsorship cannot be cancelled.")
    reason = str(reason or "").strip()
    if not reason:
        raise ValidationError("A cancellation reason is required.")
    if sponsorship.reservation_id and sponsorship.reservation.remaining_amount > 0:
        release_wallet_reservation(
            sponsorship.reservation, amount=sponsorship.reservation.remaining_amount,
            idempotency_key=f"sponsorship:{sponsorship.pk}:cancel-release",
            actor=actor, reference=sponsorship.sponsorship_reference,
        )
    source = sponsorship.status
    sponsorship.status = EncounterSponsorship.Status.CANCELLED
    sponsorship.cancelled_by = actor
    sponsorship.cancelled_at = timezone.now()
    sponsorship.cancellation_reason = reason
    sponsorship.save(update_fields=[
        "status", "cancelled_by", "cancelled_at", "cancellation_reason", "updated_at"
    ])
    _sponsorship_event(sponsorship, "cancelled", actor, source, sponsorship.status,
                       f"sponsorship:{sponsorship.pk}:cancelled", reason=reason)
    return sponsorship


def _founder_expense_event(expense, action, actor, source, target, key, reason="", metadata=None):
    return FounderFundedExpenseEvent.objects.create(
        expense=expense, action=action, actor=actor, source_status=source, target_status=target,
        reason=str(reason or "").strip(), idempotency_key=key, metadata=metadata or {},
    )


@transaction.atomic
def create_founder_funded_expense(*, expense_date, category, supplier_payee, description, amount,
                                  currency, evidence, funding_treatment, idempotency_key, actor):
    key = _require_idempotency_key(idempotency_key)
    existing = FounderFundedExpense.objects.filter(idempotency_key=key).first()
    if existing:
        return existing
    expense = FounderFundedExpense(
        expense_date=expense_date, category=category, supplier_payee=str(supplier_payee or "").strip(),
        description=str(description or "").strip(), amount=_money(amount),
        currency=str(currency or "NGN").strip().upper(), evidence=evidence,
        funding_treatment=funding_treatment, idempotency_key=key, created_by=actor,
    )
    expense.full_clean()
    try:
        expense.save()
    except IntegrityError as exc:
        existing = FounderFundedExpense.objects.filter(idempotency_key=key).first()
        if existing:
            return existing
        raise ValidationError("The founder-expense record conflicted with another update; refresh and retry.") from exc
    _founder_expense_event(expense, "created", actor, "", expense.status,
                           f"founder-expense:{expense.pk}:created")
    return expense


@transaction.atomic
def submit_founder_funded_expense(expense, *, actor):
    expense = FounderFundedExpense.objects.select_for_update().get(pk=expense.pk)
    if expense.status == FounderFundedExpense.Status.SUBMITTED:
        return expense
    if expense.status != FounderFundedExpense.Status.DRAFT:
        raise ValidationError("Only a draft founder expense can be submitted.")
    source = expense.status
    expense.status = FounderFundedExpense.Status.SUBMITTED
    expense.submitted_at = timezone.now()
    expense.save(update_fields=["status", "submitted_at", "updated_at"])
    _founder_expense_event(expense, "submitted", actor, source, expense.status,
                           f"founder-expense:{expense.pk}:submitted")
    return expense


@transaction.atomic
def decide_founder_funded_expense(expense, *, actor, approve, reason=""):
    expense = FounderFundedExpense.objects.select_for_update().get(pk=expense.pk)
    if approve and expense.status == FounderFundedExpense.Status.APPROVED:
        return expense
    if expense.status != FounderFundedExpense.Status.SUBMITTED:
        raise ValidationError("Only a submitted founder expense can be decided.")
    if expense.created_by_id == getattr(actor, "id", None):
        raise ValidationError("Maker-checker control: the creator cannot decide this founder expense.")
    reason = str(reason or "").strip()
    if not approve and not reason:
        raise ValidationError("A rejection reason is required.")
    source = expense.status
    expense.status = FounderFundedExpense.Status.APPROVED if approve else FounderFundedExpense.Status.REJECTED
    expense.decided_by = actor
    expense.decided_at = timezone.now()
    expense.decision_reason = reason
    expense.save(update_fields=["status", "decided_by", "decided_at", "decision_reason", "updated_at"])
    _founder_expense_event(expense, "approved" if approve else "rejected", actor, source, expense.status,
                           f"founder-expense:{expense.pk}:decision", reason=reason)
    return expense


def eligible_sentinel_treasury_wallets(*, active_only=True):
    queryset = OrganizationWallet.objects.select_related("organization").filter(
        organization__is_active=True,
        organization__is_sentinel_treasury=True,
    )
    if active_only:
        queryset = queryset.filter(is_active=True)
    return queryset


def is_eligible_sentinel_treasury_wallet(wallet):
    return bool(wallet and wallet.is_active and is_sentinel_treasury_organization(wallet.organization))


def sentinel_treasury_summary():
    sentinel_wallets = eligible_sentinel_treasury_wallets()
    wallet_ids = sentinel_wallets.values_list("id", flat=True)
    available = sentinel_wallets.annotate(
        value=models.Sum("ledger_entries__available_delta")
    ).aggregate(total=Sum("value"))["total"] or Decimal("0.00")
    reserved = sentinel_wallets.annotate(
        value=models.Sum("ledger_entries__reserved_delta")
    ).aggregate(total=Sum("value"))["total"] or Decimal("0.00")
    approved_transfers = TreasuryTransfer.objects.filter(
        wallet_id__in=wallet_ids, status=TreasuryTransfer.Status.APPROVED
    ).aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
    transferable = max(Decimal("0.00"), available - approved_transfers)
    return {
        "available": available,
        "reserved": reserved,
        "approved_transfer_commitments": approved_transfers,
        "transferable_surplus": transferable,
        "calculated_at": timezone.now(),
        "formula": "Sentinel wallet available balance minus approved, unexecuted treasury transfers; pending funding is excluded and existing wallet reservations/captures are already reflected in available balance.",
    }


@transaction.atomic
def post_opening_balance(*, wallet, amount, idempotency_key, actor=None, reference="", description="", metadata=None):
    amount = _money(amount)
    if amount <= 0:
        raise ValidationError("Opening balance must be greater than zero.")
    existing = WalletLedgerEntry.objects.filter(idempotency_key=_require_idempotency_key(idempotency_key)).first()
    if existing:
        return existing
    wallet = OrganizationWallet.objects.select_for_update().get(pk=wallet.pk)
    return WalletLedgerEntry.objects.create(
        wallet=wallet, entry_type=WalletLedgerEntry.EntryType.OPENING_BALANCE,
        available_delta=amount, reserved_delta=Decimal("0.00"), currency=wallet.currency,
        idempotency_key=idempotency_key, reference=str(reference or "").strip(),
        description=str(description or "Opening balance").strip()[:255],
        metadata=metadata or {}, actor=actor,
    )


@transaction.atomic
def record_historical_assessment_finance(*, encounter, service_code, assessment_date, payment_state, amount,
                                         amount_paid, collecting_organization, payment_method, payment_reference,
                                         source_note, idempotency_key, actor):
    key = _require_idempotency_key(idempotency_key)
    existing = HistoricalAssessmentFinance.objects.filter(idempotency_key=key).first()
    if existing:
        return existing
    item = HistoricalAssessmentFinance(
        encounter=encounter, service_code=service_code, assessment_date=assessment_date,
        payment_state=payment_state, amount=_money(amount), amount_paid=_money(amount_paid),
        currency="NGN", collecting_organization=collecting_organization,
        payment_method=str(payment_method or "").strip(),
        payment_reference=str(payment_reference or "").strip(),
        source_note=str(source_note or "").strip(), idempotency_key=key, imported_by=actor,
    )
    item.full_clean()
    item.save()
    record = ensure_financial_record(encounter)
    if record.status == EncounterFinancialRecord.Status.UNPRICED:
        record.currency = item.currency
        record.gross_amount = item.amount
        record.outstanding_amount = max(Decimal("0.00"), item.amount - item.amount_paid)
        record.collecting_organization = item.collecting_organization
        record.payer_type = EncounterFinancialRecord.PayerType.PATIENT
        record.collector_type = (
            EncounterFinancialRecord.CollectorType.CLINIC
            if item.collecting_organization and item.collecting_organization.organization_type == "clinic"
            else EncounterFinancialRecord.CollectorType.HOSPITAL
            if item.collecting_organization and item.collecting_organization.organization_type == "hospital"
            else EncounterFinancialRecord.CollectorType.NONE
        )
        record.payment_method = EncounterFinancialRecord.PaymentMethod.UNSET
        record.status = (
            EncounterFinancialRecord.Status.CAPTURED
            if item.payment_state == HistoricalAssessmentFinance.PaymentState.PAID and record.outstanding_amount == 0
            else EncounterFinancialRecord.Status.AWAITING_PAYMENT
        )
        record.financially_releasable = record.status == EncounterFinancialRecord.Status.CAPTURED
        if record.financially_releasable:
            record.captured_at = timezone.now()
        record.pricing_snapshot = {
            "historical_import": True, "service_code": item.service_code,
            "historical_assessment_date": str(item.assessment_date),
            "payment_state": item.payment_state, "amount_paid": str(item.amount_paid),
        }
        record.save()
        EncounterChargeComponent.objects.get_or_create(
            idempotency_key=f"historical:{item.pk}:service",
            defaults={
                "financial_record": record, "service_code": item.service_code,
                "description": f"Historical {item.get_service_code_display()}", "quantity": 1,
                "unit_amount": item.amount, "gross_amount": item.amount, "currency": item.currency,
                "pricing_snapshot": dict(record.pricing_snapshot),
                "status": EncounterChargeComponent.Status.CAPTURED
                if record.status == EncounterFinancialRecord.Status.CAPTURED else EncounterChargeComponent.Status.OPEN,
            },
        )
    return item


def _transfer_event(transfer, action, actor, source, target, key, reason="", metadata=None):
    return TreasuryTransferEvent.objects.create(
        transfer=transfer, action=action, actor=actor, source_status=source,
        target_status=target, reason=str(reason or "").strip(),
        idempotency_key=key, metadata=metadata or {},
    )


@transaction.atomic
def create_treasury_transfer(*, wallet, amount, purpose, destination_label,
                             idempotency_key, actor, category=None, founder_expense=None):
    key = _require_idempotency_key(idempotency_key)
    existing = TreasuryTransfer.objects.filter(idempotency_key=key).first()
    if existing:
        return existing
    if founder_expense and TreasuryTransfer.objects.filter(founder_expense=founder_expense).exclude(
        status__in=[TreasuryTransfer.Status.CANCELLED, TreasuryTransfer.Status.REJECTED, TreasuryTransfer.Status.REVERSED]
    ).exists():
        raise ValidationError("This founder expense already has an active reimbursement transfer.")
    wallet = OrganizationWallet.objects.select_for_update().select_related("organization").get(pk=wallet.pk)
    summary = sentinel_treasury_summary()
    transfer = TreasuryTransfer(
        wallet=wallet, amount=_money(amount), currency=wallet.currency,
        category=str(category or TreasuryExpenseCategory.OTHER).strip(),
        purpose=str(purpose or "").strip(), destination_label=str(destination_label or "").strip(),
        founder_expense=founder_expense,
        idempotency_key=key, created_by=actor,
        available_surplus_snapshot={
            "available": str(summary["available"]),
            "approved_transfer_commitments": str(summary["approved_transfer_commitments"]),
            "transferable_surplus": str(summary["transferable_surplus"]),
            "calculated_at": summary["calculated_at"].isoformat(),
            "formula": summary["formula"],
        },
    )
    transfer.full_clean()
    try:
        with transaction.atomic():
            transfer.save()
    except IntegrityError as exc:
        existing = TreasuryTransfer.objects.filter(idempotency_key=key).first()
        if existing:
            return existing
        raise ValidationError("The transfer request conflicted with another update; refresh and retry.") from exc
    _transfer_event(transfer, "created", actor, "", transfer.status,
                    f"treasury-transfer:{transfer.pk}:created", reason=transfer.purpose)
    return transfer


@transaction.atomic
def submit_treasury_transfer(transfer, *, actor):
    transfer = TreasuryTransfer.objects.select_for_update().get(pk=transfer.pk)
    if transfer.status == TreasuryTransfer.Status.SUBMITTED:
        return transfer
    if transfer.status != TreasuryTransfer.Status.DRAFT:
        raise ValidationError("Only a draft transfer can be submitted.")
    source = transfer.status
    transfer.status = TreasuryTransfer.Status.SUBMITTED
    transfer.submitted_at = timezone.now()
    transfer.save(update_fields=["status", "submitted_at", "updated_at"])
    _transfer_event(transfer, "submitted", actor, source, transfer.status,
                    f"treasury-transfer:{transfer.pk}:submitted", reason=transfer.purpose)
    return transfer


@transaction.atomic
def decide_treasury_transfer(transfer, *, actor, approve, reason=""):
    transfer = TreasuryTransfer.objects.select_for_update().select_related("wallet").get(pk=transfer.pk)
    if approve and transfer.status == TreasuryTransfer.Status.APPROVED:
        return transfer
    if transfer.status != TreasuryTransfer.Status.SUBMITTED:
        raise ValidationError("Only a submitted transfer can be decided.")
    if transfer.created_by_id == getattr(actor, "id", None):
        raise ValidationError("Maker-checker control: the creator cannot decide this transfer.")
    reason = str(reason or "").strip()
    if not approve and not reason:
        raise ValidationError("A rejection reason is required.")
    if approve:
        wallet = OrganizationWallet.objects.select_for_update().select_related("organization").get(
            pk=transfer.wallet_id
        )
        if not is_eligible_sentinel_treasury_wallet(wallet):
            raise ValidationError("The Sentinel treasury wallet is unavailable.")
        existing_commitments = TreasuryTransfer.objects.filter(
            wallet=wallet, status=TreasuryTransfer.Status.APPROVED
        ).exclude(pk=transfer.pk).aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
        wallet_surplus = max(Decimal("0.00"), wallet.available_balance - existing_commitments)
        if transfer.amount > wallet_surplus:
            raise ValidationError("Transfer exceeds the calculated transferable surplus.")
    summary = sentinel_treasury_summary()
    source = transfer.status
    transfer.status = TreasuryTransfer.Status.APPROVED if approve else TreasuryTransfer.Status.REJECTED
    transfer.decided_by = actor
    transfer.decided_at = timezone.now()
    transfer.decision_reason = reason
    transfer.available_surplus_snapshot = {
        "available": str(summary["available"]),
        "approved_transfer_commitments": str(summary["approved_transfer_commitments"]),
        "transferable_surplus": str(summary["transferable_surplus"]),
        "calculated_at": summary["calculated_at"].isoformat(),
        "formula": summary["formula"],
    }
    transfer.save(update_fields=[
        "status", "decided_by", "decided_at", "decision_reason",
        "available_surplus_snapshot", "updated_at",
    ])
    _transfer_event(transfer, "approved" if approve else "rejected", actor, source,
                    transfer.status, f"treasury-transfer:{transfer.pk}:decision",
                    reason=reason or transfer.purpose)
    return transfer


@transaction.atomic
def record_treasury_transfer_execution(transfer, *, actor, execution_date, external_reference, evidence):
    transfer = TreasuryTransfer.objects.select_for_update().select_related("wallet").get(pk=transfer.pk)
    if transfer.status == TreasuryTransfer.Status.EXECUTED:
        return transfer
    if transfer.status != TreasuryTransfer.Status.APPROVED:
        raise ValidationError("Only an approved transfer can be recorded as executed.")
    reference = str(external_reference or "").strip()
    if not execution_date or not reference or evidence is None:
        raise ValidationError("Execution date, reference and evidence are required.")
    wallet = OrganizationWallet.objects.select_for_update().get(pk=transfer.wallet_id)
    if wallet.available_balance < transfer.amount:
        raise ValidationError("Available Sentinel funds no longer cover this transfer.")
    entry = WalletLedgerEntry.objects.create(
        wallet=wallet, entry_type=WalletLedgerEntry.EntryType.TRANSFER,
        available_delta=-transfer.amount, reserved_delta=Decimal("0.00"),
        currency=wallet.currency, idempotency_key=f"treasury-transfer:{transfer.pk}:executed",
        reference=reference, description=f"Treasury transfer: {transfer.purpose[:180]}",
        metadata={"treasury_transfer_id": transfer.pk}, actor=actor,
    )
    source = transfer.status
    transfer.status = TreasuryTransfer.Status.EXECUTED
    transfer.external_reference = reference
    transfer.evidence = evidence
    transfer.executed_by = actor
    transfer.executed_at = timezone.now()
    transfer.execution_date = execution_date
    transfer.ledger_entry = entry
    transfer.save(update_fields=[
        "status", "external_reference", "evidence", "executed_by", "executed_at",
        "execution_date", "ledger_entry", "updated_at",
    ])
    if transfer.founder_expense_id:
        expense = FounderFundedExpense.objects.select_for_update().get(pk=transfer.founder_expense_id)
        if expense.status == FounderFundedExpense.Status.SETTLED:
            existing_execution = expense.reimbursement_transfers.filter(status=TreasuryTransfer.Status.EXECUTED).exclude(pk=transfer.pk).exists()
            if existing_execution:
                raise ValidationError("Founder expense has already been settled by another transfer.")
        elif expense.status != FounderFundedExpense.Status.APPROVED:
            raise ValidationError("Founder expense is no longer eligible for reimbursement.")
        else:
            expense.status = FounderFundedExpense.Status.SETTLED
            expense.settled_at = transfer.executed_at
            expense.save(update_fields=["status", "settled_at", "updated_at"])
            FounderFundedExpenseEvent.objects.create(
                expense=expense, action="reimbursed", actor=actor,
                source_status=FounderFundedExpense.Status.APPROVED, target_status=expense.status,
                idempotency_key=f"founder-expense:{expense.pk}:reimbursed:{transfer.pk}",
                metadata={"treasury_transfer_id": transfer.pk, "ledger_entry_id": entry.pk},
            )
    _transfer_event(transfer, "execution_recorded", actor, source, transfer.status,
                    f"treasury-transfer:{transfer.pk}:executed", reason=transfer.purpose,
                    metadata={"ledger_entry_id": entry.pk})
    return transfer


@transaction.atomic
def cancel_treasury_transfer(transfer, *, actor, reason):
    transfer = TreasuryTransfer.objects.select_for_update().get(pk=transfer.pk)
    if transfer.status == TreasuryTransfer.Status.CANCELLED:
        return transfer
    if transfer.status not in {TreasuryTransfer.Status.DRAFT, TreasuryTransfer.Status.SUBMITTED, TreasuryTransfer.Status.APPROVED}:
        raise ValidationError("Only an unexecuted transfer can be cancelled.")
    reason = str(reason or "").strip()
    if not reason:
        raise ValidationError("A cancellation reason is required.")
    source = transfer.status
    transfer.status = TreasuryTransfer.Status.CANCELLED
    transfer.cancellation_reason = reason
    transfer.save(update_fields=["status", "cancellation_reason", "updated_at"])
    _transfer_event(transfer, "cancelled", actor, source, transfer.status,
                    f"treasury-transfer:{transfer.pk}:cancelled", reason=reason)
    return transfer


def reverse_treasury_transfer(transfer, *, actor, reason, reversal_kind="", reversal_reference="", evidence=None):
    raise ValidationError("Direct reversal is disabled. Request, submit, approve and execute a Treasury reversal.")
