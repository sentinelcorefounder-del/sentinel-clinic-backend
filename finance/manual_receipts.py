"""Audited capture of an already-received, verified patient payment.

This service deliberately does not price encounters, alter contracts, or move money.
Call only after a finance approver has verified external bank/POS evidence.
"""
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.utils import timezone
from django.utils.dateparse import parse_date
from payments.models import PaymentTransaction
from uploads.private_uploads import delete_private_object, save_private_upload
from uploads.storage import get_private_clinical_storage
from .complimentary import require_role
from .models import EncounterFinancialRecord, EncounterSponsorship, FinancialAuditLog, PatientReceiptRequest
from .permissions import has_internal_finance_role
from .services import recognize_service_partner_earning


def _receipt_details(*, amount, method, reference, evidence_description, currency, received_date):
    if method not in (EncounterFinancialRecord.PaymentMethod.BANK_TRANSFER,
                      EncounterFinancialRecord.PaymentMethod.POS):
        raise ValidationError('Only verified bank transfer or Sentinel POS receipts are supported.')
    if not all(isinstance(value, str) for value in (reference, evidence_description, currency)):
        raise ValidationError('Receipt reference, currency and evidence are required.')
    reference = (reference or '').strip().upper()
    evidence_description = (evidence_description or '').strip()
    if not 6 <= len(reference) <= 120 or not 12 <= len(evidence_description) <= 2000:
        raise ValidationError('A transaction reference and descriptive evidence are required.')
    try:
        amount = Decimal(str(amount))
        received_date = parse_date(str(received_date))
        if not amount.is_finite() or amount <= 0 or amount != amount.quantize(Decimal('0.01')):
            raise ValidationError('Payment amount must be positive and in whole minor units.')
        amount = amount.quantize(Decimal('0.01'))
    except (InvalidOperation, ValueError, TypeError):
        raise ValidationError('Invalid payment amount or receipt date.')
    if not received_date or received_date > timezone.localdate():
        raise ValidationError('Receipt date is required and cannot be in the future.')
    currency = (currency or '').strip().upper()
    return {
        'amount': str(amount), 'method': method, 'reference': reference,
        'evidence_description': evidence_description, 'currency': currency, 'received_date': received_date.isoformat(),
    }


def record_verified_patient_receipt(*, financial_record_id, amount, method, reference,
                                    verified_by, evidence_description, currency, received_date, receipt_request=None):
    """Post external evidence through the canonical direct receipt transaction."""
    if not verified_by or not getattr(verified_by, 'pk', None) or not getattr(verified_by, 'is_active', False):
        raise ValidationError('An authenticated, active finance verifier is required.')
    if not has_internal_finance_role(verified_by, 'approver'):
        raise ValidationError('An internal Sentinel finance approver is required.')
    receipt = _receipt_details(amount=amount, method=method, reference=reference,
                               evidence_description=evidence_description, currency=currency, received_date=received_date)
    amount = Decimal(receipt['amount'])
    reference = receipt['reference']
    currency = receipt['currency']
    evidence_description = receipt['evidence_description']
    received_date = receipt['received_date']
    approval = {} if receipt_request is None else {
        'receipt_request_id': receipt_request.pk,
        'submitted_by_id': receipt_request.submitted_by_id,
        'evidence_sha256': receipt_request.evidence_sha256,
    }
    posting_reference = 'MANUAL-' + sha256(reference.encode()).hexdigest().upper()

    with transaction.atomic():
        record = EncounterFinancialRecord.objects.select_for_update().get(pk=financial_record_id)
        existing = PaymentTransaction.objects.filter(reference=posting_reference).first()
        if existing:
            if (
                existing.provider == 'sentinel_manual' and existing.status == PaymentTransaction.Status.POSTED
                and existing.financial_record_id == record.pk and existing.received_amount == amount
                and existing.currency == currency and existing.metadata.get('method') == method
                and existing.metadata.get('received_date') == received_date
                and existing.metadata.get('evidence_description') == evidence_description
                and existing.metadata.get('receipt_request_id') == approval.get('receipt_request_id')
            ):
                return record
            raise ValidationError('This transaction reference has already been recorded.')
        if record.disposition != record.Disposition.STANDARD:
            raise ValidationError('Complimentary records cannot use manual receipt capture.')
        if record.payer_type != record.PayerType.PATIENT or record.payer_organization_id is not None:
            raise ValidationError('Record must be priced as patient-funded, not clinic-wallet-funded.')
        if record.collector_type != record.CollectorType.SENTINEL or record.collecting_organization_id:
            raise ValidationError('Receipt must have been collected directly by Sentinel.')
        if not record.contract_id or not record.pricing_rule_id or not record.priced_at:
            raise ValidationError('Resolve contract and price encounter before capturing payment.')
        if record.currency.upper() != currency:
            raise ValidationError('Receipt currency must match the priced record.')
        if EncounterSponsorship.objects.filter(
            financial_record=record,
            status__in=[EncounterSponsorship.Status.APPROVED, EncounterSponsorship.Status.CAPTURED],
        ).exists():
            raise ValidationError('This encounter has approved Sentinel sponsorship.')
        if record.status != record.Status.AWAITING_PAYMENT or record.captured_at is not None:
            raise ValidationError('Only an unpaid, priced record may be captured.')
        if amount != record.gross_amount or record.outstanding_amount != amount:
            raise ValidationError('Receipt must equal the full priced amount; no silent partial/overpayments.')
        allocation_total = record.allocations.aggregate(total=Sum('amount'))['total']
        if allocation_total != amount or record.allocated_amount != amount:
            raise ValidationError('Financial allocations must be complete before payment capture.')
        if FinancialAuditLog.objects.filter(action='verified_patient_receipt', details__reference__iexact=reference).exists():
            raise ValidationError('This transaction reference has already been recorded.')
        previous = record.status
        now = timezone.now()
        try:
            with transaction.atomic():
                payment = PaymentTransaction.objects.create(
                    provider='sentinel_manual', reference=posting_reference,
                    purpose=PaymentTransaction.Purpose.ENCOUNTER_PAYMENT,
                    status=PaymentTransaction.Status.POSTED, financial_record=record,
                    currency=currency, expected_amount=amount, received_amount=amount,
                    verified_at=now, posted_at=now,
                    metadata={
                        'method': method, 'received_date': received_date, 'external_reference': reference,
                        'evidence_description': evidence_description, 'verified_by_id': verified_by.pk,
                        **approval,
                    },
                )
        except IntegrityError as exc:
            if PaymentTransaction.objects.filter(reference=posting_reference).exists():
                raise ValidationError('This transaction reference has already been recorded.') from exc
            raise
        record.payment_method = method
        record.status = record.Status.CAPTURED
        record.outstanding_amount = Decimal('0.00')
        record.financially_releasable = True
        record.secured_at = now
        record.captured_at = now
        record.save(update_fields=['payment_method', 'status', 'outstanding_amount',
                                   'financially_releasable', 'secured_at', 'captured_at', 'updated_at'])
        FinancialAuditLog.objects.create(
            financial_record=record, action='verified_patient_receipt',
            previous_status=previous, new_status=record.status, actor=verified_by,
            details={'reference': reference, 'method': method, 'amount': str(amount),
                     'payment_transaction_id': payment.pk, 'currency': currency,
                     'received_date': received_date, **approval,
                     'evidence_description': evidence_description,
                     'verified_at': now.isoformat()},
        )
        recognize_service_partner_earning(record, trigger_source='verified_patient_receipt')
        return record


def submit_patient_receipt(*, financial_record_id, actor, evidence, **details):
    require_role(actor, 'operator')
    receipt = _receipt_details(**details)
    if not evidence or not 0 < evidence.size <= 10 * 1024 * 1024:
        raise ValidationError('Attach receipt evidence of up to 10 MB.')
    digest = sha256()
    for chunk in evidence.chunks():
        digest.update(chunk)
    evidence.seek(0)
    evidence_hash = digest.hexdigest()
    stored = None
    try:
        with transaction.atomic():
            record = EncounterFinancialRecord.objects.select_for_update().get(pk=financial_record_id)
            pending = PatientReceiptRequest.objects.filter(financial_record=record, status='pending').first()
            if pending:
                if pending.submitted_by_id == actor.pk and pending.receipt == receipt and pending.evidence_sha256 == evidence_hash:
                    return pending
                raise ValidationError('An existing receipt submission must be decided first.')
            if not record.pricing_rule_id or record.status != record.Status.AWAITING_PAYMENT:
                raise ValidationError('An unpaid, priced financial record is required.')
            if record.gross_amount != Decimal(receipt['amount']) or record.currency != receipt['currency']:
                raise ValidationError('The receipt amount and currency must match the priced record.')
            stored = save_private_upload(evidence, category='patient-receipt-evidence')
            return PatientReceiptRequest.objects.create(
                financial_record=record, pricing_rule_id=record.pricing_rule_id, submitted_by=actor,
                receipt=receipt, evidence_key=stored['key'], evidence_sha256=stored['sha256'],
            )
    except Exception:
        if stored:
            delete_private_object(stored['key'])
        raise


@transaction.atomic
def decide_patient_receipt(*, financial_record_id, receipt_id, actor, approve, reason=''):
    require_role(actor, 'approver')
    record = EncounterFinancialRecord.objects.select_for_update().get(pk=financial_record_id)
    request = PatientReceiptRequest.objects.select_for_update().get(pk=receipt_id, financial_record=record)
    if request.submitted_by_id == actor.pk:
        raise ValidationError('The submitter cannot decide their own receipt.')
    decision = request.Status.APPROVED if approve else request.Status.REJECTED
    if request.status == decision and request.decided_by_id == actor.pk:
        return request
    if request.status != request.Status.PENDING:
        raise ValidationError('This receipt already has a decision.')
    if approve:
        if record.pricing_rule_id != request.pricing_rule_id:
            raise ValidationError('The pricing rule changed after submission. Reject and resubmit the receipt.')
        digest = sha256()
        try:
            with get_private_clinical_storage().open(request.evidence_key, 'rb') as evidence:
                for chunk in iter(lambda: evidence.read(65536), b''):
                    digest.update(chunk)
        except OSError as exc:
            raise ValidationError('Receipt evidence is unavailable.') from exc
        if digest.hexdigest() != request.evidence_sha256:
            raise ValidationError('Receipt evidence no longer matches the original submission.')
        record_verified_patient_receipt(
            financial_record_id=record.pk, verified_by=actor, receipt_request=request, **request.receipt,
        )
    elif not isinstance(reason, str) or not reason.strip():
        raise ValidationError('A rejection reason is required.')
    request.status = decision
    request.decided_by = actor
    request.decided_at = timezone.now()
    request.decision_reason = reason.strip() if not approve else ''
    request.save(update_fields=['status', 'decided_by', 'decided_at', 'decision_reason', 'updated_at'])
    return request
