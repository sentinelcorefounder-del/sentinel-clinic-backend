from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.db import transaction
from datetime import timedelta
import uuid
from django.http import FileResponse, Http404, HttpResponse
from django.shortcuts import get_object_or_404
from django.db.models import Count, Q, Sum
from decimal import Decimal
from pathlib import Path
from payments.models import PaymentTransaction
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.exceptions import ValidationError as DRFValidationError

from .models import (
    AllocationRule, EncounterFinancialRecord, PartnerContract, PricingRule,
    OrganizationWallet, WalletLedgerEntry, WalletReservation, SettlementBatch,
    BankTransferFundingRequest,
    ServiceAllowance, ServiceAllowanceReservation,
    FinanceActionRequest, FinanceControlAudit,
    BillingProfile,
    ServicePartnerEarning, ServicePartnerSettlementBatch, ServicePartnerCorrectionRequest,
    EncounterSponsorship, TreasuryTransfer, EncounterAllocation,
    FounderFundedExpense, TreasuryExpenseCategory, HistoricalAssessmentFinance,
    FinanceServiceCode,
)
from encounters.models import AssessmentServiceSession, ScreeningEncounter
from organizations.models import Organization
from .serializers import (
    AllocationRuleSerializer,
    EncounterFinancialRecordSerializer,
    PartnerContractSerializer,
    PricingRuleSerializer,
    OrganizationWalletSerializer, WalletLedgerEntrySerializer, WalletReservationSerializer, SettlementBatchSerializer,
    BankTransferFundingRequestSerializer,
    ServiceAllowanceSerializer, ServiceAllowanceReservationSerializer,
    FinanceActionRequestSerializer, FinanceControlAuditSerializer,
    BillingProfileSerializer,
    AssessmentServiceSessionSerializer, ServicePartnerSerializer,
    ServicePartnerEarningSerializer, ServicePartnerSettlementSerializer,
    ServicePartnerCorrectionSerializer, ServicePartnerAdjustmentSerializer,
    EncounterSponsorshipSerializer, TreasuryTransferSerializer,
    FounderFundedExpenseSerializer, HistoricalAssessmentFinanceSerializer,
)
from .permissions import (
    IsInternalFinanceAdministrator, IsInternalFinanceApprover,
    IsInternalFinanceOperator, IsInternalFinanceSessionManager, has_internal_finance_role,
)
from .manual_receipts import decide_patient_receipt, submit_patient_receipt
from .models import PatientReceiptRequest
from .documents import UnreliableDocumentSnapshot, render_bank_transfer_document
from .services import (
    price_encounter, top_up_wallet, adjust_wallet, reserve_wallet_funds,
    capture_wallet_reservation, release_wallet_reservation, refund_to_wallet,
    reserve_financial_record_from_originating_wallet, capture_financial_record_wallet_reservation,
    create_settlement_batch, approve_settlement_batch, mark_settlement_batch_paid,
    cancel_settlement_batch,
    sync_encounter_finance_lifecycle,
    submit_bank_transfer_proof, verify_bank_transfer, approve_bank_transfer, reject_bank_transfer,
    approve_service_allowance,
    create_finance_action_request, approve_finance_action_request,
    reject_finance_action_request, reconcile_finance_controls,
    service_partner_payable_summary, prepare_service_partner_settlement,
    decide_service_partner_settlement, cancel_service_partner_settlement,
    mark_service_partner_settlement_paid,
    request_service_partner_correction, decide_service_partner_correction,
    record_historical_assessment_finance,
    create_encounter_sponsorship, submit_encounter_sponsorship,
    decide_encounter_sponsorship, capture_encounter_sponsorship,
    cancel_encounter_sponsorship, sentinel_treasury_summary,
    create_treasury_transfer, submit_treasury_transfer, decide_treasury_transfer,
    record_treasury_transfer_execution, cancel_treasury_transfer,
    reverse_treasury_transfer, eligible_sentinel_treasury_wallets,
    create_founder_funded_expense, submit_founder_funded_expense,
    decide_founder_funded_expense,
)




class IsSentinelFinanceOps(BasePermission):
    message = "You do not have permission to access Sentinel Finance."
    allowed_groups = {"ops_admin", "sentinel_ops", "super_admin", "finance_tester"}

    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return False
        if user.is_superuser:
            return True
        return user.groups.filter(name__in=self.allowed_groups).exists()


class FinanceRolePermission(BasePermission):
    role_groups = {
        "viewer": {"finance_viewer", "finance_operator", "finance_approver", "finance_admin",
                   "ops_admin", "sentinel_ops", "super_admin", "finance_tester"},
    }
    required_role = "viewer"

    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return False
        if user.is_superuser:
            return True
        return user.groups.filter(name__in=self.role_groups[self.required_role]).exists()


class IsFinanceViewer(BasePermission):
    message = "An internal Sentinel finance role is required."

    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return False
        try:
            if not user.security_profile.is_internal_sentinel_staff:
                return False
        except Exception:
            return False
        return user.groups.filter(
            name__in={"finance_viewer", "finance_operator", "finance_approver", "finance_admin"}
        ).exists()


class IsInternalFinancePayablesViewer(BasePermission):
    def has_permission(self, request, view):
        return _internal_evidence_role(request.user)


def _audit_internal(action, actor, *, before=None, after=None, metadata=None):
    FinanceControlAudit.objects.create(
        action=action, actor=actor, before_state=before or {},
        after_state=after or {}, metadata=metadata or {},
    )


def _internal_evidence_role(user):
    return any(has_internal_finance_role(user, role) for role in (
        "administrator", "operator", "approver"
    ))


def _evidence_response(file_field):
    if not file_field or not file_field.name:
        raise Http404("Evidence file not found.")
    try:
        stream = file_field.open("rb")
    except (FileNotFoundError, OSError, ValueError) as exc:
        raise Http404("Evidence file not found.") from exc
    filename = Path(file_field.name).name
    return FileResponse(stream, as_attachment=True, filename=filename)


class ServicePartnerViewSet(viewsets.ModelViewSet):
    permission_classes = [IsAuthenticated, IsInternalFinanceAdministrator]

    def get_permissions(self):
        role = IsFinanceViewer if self.action in {"list", "retrieve"} else IsInternalFinanceAdministrator
        return [IsAuthenticated(), role()]

    serializer_class = ServicePartnerSerializer
    queryset = Organization.objects.filter(organization_type="service_partner").order_by("name")
    http_method_names = ["get", "post", "patch", "head", "options"]

    def perform_create(self, serializer):
        with transaction.atomic():
            partner = serializer.save()
            _audit_internal(
                "service_partner_created", self.request.user,
                after={"id": partner.id, "code": partner.clinic_id, "name": partner.name,
                       "is_active": partner.is_active},
            )

    def perform_update(self, serializer):
        with transaction.atomic():
            partner = get_object_or_404(
                self.get_queryset().select_for_update(of=("self",)), pk=serializer.instance.pk
            )
            self.check_object_permissions(self.request, partner)
            changed = any(
                getattr(partner, field) != value
                for field, value in serializer.validated_data.items()
            )
            serializer.instance = partner
            if not changed:
                return
            before = {"code": partner.clinic_id, "name": partner.name, "is_active": partner.is_active}
            partner = serializer.save()
            action_name = "service_partner_deactivated" if before["is_active"] and not partner.is_active else "service_partner_updated"
            _audit_internal(
                action_name, self.request.user, before=before,
                after={"code": partner.clinic_id, "name": partner.name, "is_active": partner.is_active},
                metadata={"service_partner_id": partner.id},
            )


class AssessmentServiceSessionViewSet(viewsets.ModelViewSet):
    permission_classes = [IsAuthenticated, IsInternalFinanceSessionManager]

    def get_permissions(self):
        role = IsFinanceViewer if self.action in {"list", "retrieve"} else IsInternalFinanceSessionManager
        return [IsAuthenticated(), role()]
    serializer_class = AssessmentServiceSessionSerializer
    http_method_names = ["get", "post", "patch", "head", "options"]

    def get_queryset(self):
        return AssessmentServiceSession.objects.select_related(
            "participating_organization", "service_branch", "service_partner",
            "created_by", "activated_by", "completed_by", "cancelled_by",
        ).annotate(linked_encounter_count=Count("encounters"))

    def get_lock_queryset(self):
        return AssessmentServiceSession.objects.select_related(
            "participating_organization", "service_branch", "service_partner",
            "created_by", "activated_by", "completed_by", "cancelled_by",
        )

    def perform_create(self, serializer):
        with transaction.atomic():
            try:
                session = serializer.save()
            except DjangoValidationError as exc:
                raise DRFValidationError(getattr(exc, "message_dict", None) or getattr(exc, "messages", None) or "Session terms are invalid.") from exc
            _audit_internal(
                "service_session_created", self.request.user,
                after={"session_id": session.id, "session_reference": session.session_reference,
                       "status": session.status, "configuration_version": session.configuration_version},
            )

    def perform_update(self, serializer):
        with transaction.atomic():
            session = get_object_or_404(
                self.get_lock_queryset().select_for_update(of=("self",)), pk=serializer.instance.pk
            )
            self.check_object_permissions(self.request, session)
            if session.status != AssessmentServiceSession.Status.DRAFT:
                raise DRFValidationError("Only draft sessions may be edited.")
            changed = any(
                getattr(session, field) != value
                for field, value in serializer.validated_data.items()
            )
            serializer.instance = session
            if not changed:
                return
            before = {"session_reference": session.session_reference, "configuration_version": session.configuration_version}
            try:
                session = serializer.save(configuration_version=session.configuration_version + 1)
                session.linked_encounter_count = session.encounters.count()
                serializer.instance = session
            except DjangoValidationError as exc:
                raise DRFValidationError(getattr(exc, "message_dict", None) or getattr(exc, "messages", None) or "Session terms are invalid.") from exc
            _audit_internal(
                "service_session_draft_edited", self.request.user, before=before,
                after={"session_reference": session.session_reference,
                       "configuration_version": session.configuration_version},
                metadata={"session_id": session.id},
            )

    @action(detail=True, methods=["post"])
    def activate(self, request, pk=None):
        with transaction.atomic():
            session = get_object_or_404(self.get_lock_queryset().select_for_update(of=("self",)), pk=pk)
            self.check_object_permissions(request, session)
            if session.status == AssessmentServiceSession.Status.ACTIVE:
                return Response(self.get_serializer(session).data)
            if session.status != AssessmentServiceSession.Status.DRAFT:
                return Response({"detail": "Only a draft session can be activated."}, status=status.HTTP_409_CONFLICT)
            session.status = AssessmentServiceSession.Status.ACTIVE
            session.activated_by = request.user
            session.activated_at = timezone.now()
            try:
                session.save(update_fields=["status", "activated_by", "activated_at", "updated_at"])
            except DjangoValidationError as exc:
                return _finance_error(exc)
            _audit_internal("service_session_activated", request.user,
                            metadata={"session_id": session.id, "session_reference": session.session_reference,
                                      "configuration_version": session.configuration_version})
        return Response(self.get_serializer(session).data)

    @action(detail=True, methods=["post"])
    def complete(self, request, pk=None):
        with transaction.atomic():
            session = get_object_or_404(self.get_lock_queryset().select_for_update(of=("self",)), pk=pk)
            self.check_object_permissions(request, session)
            if session.status != AssessmentServiceSession.Status.ACTIVE:
                return Response({"detail": "Only an active session can be completed."}, status=status.HTTP_409_CONFLICT)
            session.status = AssessmentServiceSession.Status.COMPLETED
            session.completed_by = request.user
            session.completed_at = timezone.now()
            try:
                session.save(update_fields=["status", "completed_by", "completed_at", "updated_at"])
            except DjangoValidationError as exc:
                return _finance_error(exc)
            _audit_internal("service_session_completed", request.user,
                            metadata={"session_id": session.id, "session_reference": session.session_reference,
                                      "configuration_version": session.configuration_version})
        return Response(self.get_serializer(session).data)

    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        reason = str(request.data.get("reason") or "").strip()
        if not reason:
            return Response({"reason": ["A cancellation reason is required."]}, status=status.HTTP_400_BAD_REQUEST)
        with transaction.atomic():
            session = get_object_or_404(self.get_lock_queryset().select_for_update(of=("self",)), pk=pk)
            self.check_object_permissions(request, session)
            if session.status not in {AssessmentServiceSession.Status.DRAFT, AssessmentServiceSession.Status.ACTIVE}:
                return Response({"detail": "Only a draft or active session can be cancelled."}, status=status.HTTP_409_CONFLICT)
            session.status = AssessmentServiceSession.Status.CANCELLED
            session.cancelled_by = request.user
            session.cancelled_at = timezone.now()
            session.cancellation_reason = reason
            try:
                session.save(update_fields=["status", "cancelled_by", "cancelled_at", "cancellation_reason", "updated_at"])
            except DjangoValidationError as exc:
                return _finance_error(exc)
            _audit_internal("service_session_cancelled", request.user,
                            metadata={"session_id": session.id, "session_reference": session.session_reference,
                                      "reason": reason, "configuration_version": session.configuration_version})
        return Response(self.get_serializer(session).data)


class ServicePartnerPayablesViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = ServicePartnerEarningSerializer
    permission_classes = [IsAuthenticated, IsInternalFinancePayablesViewer]

    def get_queryset(self):
        queryset = ServicePartnerEarning.objects.select_related(
            "service_partner", "encounter", "service_session", "active_settlement",
        )
        params = self.request.query_params
        if params.get("service_partner"):
            queryset = queryset.filter(service_partner_id=params["service_partner"])
        if params.get("assessment_date"):
            queryset = queryset.filter(assessment_date=params["assessment_date"])
        if params.get("session"):
            queryset = queryset.filter(service_session_id=params["session"])
        if params.get("status"):
            queryset = queryset.filter(status=params["status"])
        return queryset

    @action(detail=False, methods=["get"])
    def summary(self, request):
        return Response(list(service_partner_payable_summary(self.get_queryset())))

    @action(detail=False, methods=["get"], url_path="settlements")
    def settlements(self, request):
        queryset = ServicePartnerSettlementBatch.objects.select_related(
            "service_partner", "prepared_by", "approved_by", "paid_by",
        ).prefetch_related("items", "items__earning")
        if request.query_params.get("service_partner"):
            queryset = queryset.filter(service_partner_id=request.query_params["service_partner"])
        if request.query_params.get("assessment_date"):
            queryset = queryset.filter(assessment_date=request.query_params["assessment_date"])
        if request.query_params.get("status"):
            queryset = queryset.filter(status=request.query_params["status"])
        return Response(ServicePartnerSettlementSerializer(queryset, many=True).data)

    @action(detail=False, methods=["get"])
    def adjustments(self, request):
        from .models import ServicePartnerAdjustment
        queryset = ServicePartnerAdjustment.objects.select_related(
            "original_earning", "service_partner", "active_settlement",
        )
        return Response(ServicePartnerAdjustmentSerializer(queryset, many=True).data)

    @action(detail=False, methods=["get"])
    def corrections(self, request):
        queryset = ServicePartnerCorrectionRequest.objects.select_related(
            "earning", "requested_by", "decided_by", "adjustment", "adjustment__service_partner",
            "adjustment__original_earning",
        )
        return Response(ServicePartnerCorrectionSerializer(queryset, many=True).data)

    @action(detail=False, methods=["post"], permission_classes=[IsAuthenticated, IsInternalFinanceOperator], url_path="request-correction")
    def request_correction(self, request):
        try:
            earning = get_object_or_404(ServicePartnerEarning, pk=request.data.get("earning"))
            correction = request_service_partner_correction(
                earning=earning, amount=request.data.get("amount"),
                reason=request.data.get("reason", ""), actor=request.user,
            )
        except (DjangoValidationError, ValueError, TypeError) as exc:
            return Response({"detail": getattr(exc, "messages", [str(exc)])}, status=status.HTTP_400_BAD_REQUEST)
        return Response(ServicePartnerCorrectionSerializer(correction).data, status=status.HTTP_201_CREATED)

    def _correction(self, pk):
        return get_object_or_404(ServicePartnerCorrectionRequest, pk=pk)

    @action(detail=True, methods=["post"], permission_classes=[IsAuthenticated, IsInternalFinanceApprover], url_path="approve-correction")
    def approve_correction(self, request, pk=None):
        try:
            correction = decide_service_partner_correction(self._correction(pk), actor=request.user, approve=True)
        except DjangoValidationError as exc:
            return Response({"detail": exc.messages}, status=status.HTTP_400_BAD_REQUEST)
        return Response(ServicePartnerCorrectionSerializer(correction).data)

    @action(detail=True, methods=["post"], permission_classes=[IsAuthenticated, IsInternalFinanceApprover], url_path="reject-correction")
    def reject_correction(self, request, pk=None):
        try:
            correction = decide_service_partner_correction(
                self._correction(pk), actor=request.user, approve=False,
                reason=request.data.get("reason", ""),
            )
        except DjangoValidationError as exc:
            return Response({"detail": exc.messages}, status=status.HTTP_400_BAD_REQUEST)
        return Response(ServicePartnerCorrectionSerializer(correction).data)

    @action(detail=False, methods=["post"], permission_classes=[IsAuthenticated, IsInternalFinanceOperator])
    def prepare(self, request):
        try:
            partner = get_object_or_404(
                Organization.objects.filter(organization_type="service_partner"),
                pk=request.data.get("service_partner"),
            )
            session = None
            if request.data.get("session"):
                session = get_object_or_404(AssessmentServiceSession, pk=request.data["session"])
            batch = prepare_service_partner_settlement(
                service_partner=partner,
                assessment_date=parse_date(request.data.get("assessment_date", "")),
                actor=request.user,
                session=session,
            )
        except (DjangoValidationError, ValueError, TypeError) as exc:
            return Response({"detail": getattr(exc, "messages", [str(exc)])}, status=status.HTTP_400_BAD_REQUEST)
        return Response(ServicePartnerSettlementSerializer(batch).data, status=status.HTTP_201_CREATED)

    def _batch(self, pk):
        return get_object_or_404(
            ServicePartnerSettlementBatch.objects.select_related(
                "service_partner", "prepared_by", "approved_by", "paid_by",
            ).prefetch_related("items", "items__earning"), pk=pk,
        )

    @action(detail=True, methods=["post"], permission_classes=[IsAuthenticated, IsInternalFinanceApprover])
    def approve(self, request, pk=None):
        try:
            batch = decide_service_partner_settlement(self._batch(pk), actor=request.user, approve=True)
        except DjangoValidationError as exc:
            return Response({"detail": exc.messages}, status=status.HTTP_400_BAD_REQUEST)
        return Response(ServicePartnerSettlementSerializer(batch).data)

    @action(detail=True, methods=["post"], permission_classes=[IsAuthenticated, IsInternalFinanceApprover])
    def reject(self, request, pk=None):
        try:
            batch = decide_service_partner_settlement(
                self._batch(pk), actor=request.user, approve=False,
                reason=request.data.get("reason", ""),
            )
        except DjangoValidationError as exc:
            return Response({"detail": exc.messages}, status=status.HTTP_400_BAD_REQUEST)
        return Response(ServicePartnerSettlementSerializer(batch).data)

    @action(detail=True, methods=["post"], permission_classes=[IsAuthenticated, IsInternalFinanceOperator])
    def cancel(self, request, pk=None):
        try:
            batch = cancel_service_partner_settlement(
                self._batch(pk), actor=request.user, reason=request.data.get("reason", ""),
            )
        except DjangoValidationError as exc:
            return Response({"detail": exc.messages}, status=status.HTTP_400_BAD_REQUEST)
        return Response(ServicePartnerSettlementSerializer(batch).data)

    @action(detail=True, methods=["post"], permission_classes=[IsAuthenticated, IsInternalFinanceOperator], url_path="mark-paid")
    def mark_paid(self, request, pk=None):
        try:
            batch = mark_service_partner_settlement_paid(
                self._batch(pk), actor=request.user,
                payment_date=parse_date(request.data.get("payment_date", "")),
                external_reference=request.data.get("external_reference", ""),
                evidence=request.FILES.get("evidence"),
            )
        except (DjangoValidationError, ValueError, TypeError) as exc:
            return Response({"detail": getattr(exc, "messages", [str(exc)])}, status=status.HTTP_400_BAD_REQUEST)
        return Response(ServicePartnerSettlementSerializer(batch).data)

    @action(detail=True, methods=["get"], permission_classes=[IsAuthenticated, IsInternalFinancePayablesViewer], url_path="payment-evidence")
    def payment_evidence(self, request, pk=None):
        return _evidence_response(self._batch(pk).payment_evidence)

class FinanceAdminViewSet(viewsets.ModelViewSet):
    permission_classes = [IsAuthenticated, IsInternalFinanceAdministrator]

    def get_permissions(self):
        role = IsFinanceViewer if self.action in {"list", "retrieve"} else IsInternalFinanceAdministrator
        return [IsAuthenticated(), role()]


class PartnerContractViewSet(FinanceAdminViewSet):
    queryset = PartnerContract.objects.select_related("organization").prefetch_related(
        "pricing_rules"
    ).all()
    serializer_class = PartnerContractSerializer

    def destroy(self, request, *args, **kwargs):
        contract = self.get_object()
        if contract.status != PartnerContract.Status.DRAFT:
            return Response(
                {"detail": "Only unused draft contracts may be deleted. Suspend or end this contract instead."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if contract.financial_records.exists() or contract.pricing_rules.filter(
            financial_records__isnull=False
        ).exists():
            return Response(
                {"detail": "This contract has financial history and cannot be deleted."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        contract.pricing_rules.all().delete()
        return super().destroy(request, *args, **kwargs)

    @action(detail=True, methods=["post"])
    def suspend(self, request, pk=None):
        contract = self.get_object()
        contract.status = PartnerContract.Status.SUSPENDED
        contract.pricing_rules.update(is_active=False)
        contract.save(update_fields=["status", "updated_at"])
        return Response(self.get_serializer(contract).data)

    @action(detail=True, methods=["post"])
    def end(self, request, pk=None):
        contract = self.get_object()
        end_date = parse_date(request.data.get("effective_to", "")) or timezone.localdate()
        if end_date < contract.effective_from:
            return Response(
                {"detail": "End date cannot precede the contract start date."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        contract.effective_to = end_date
        contract.status = PartnerContract.Status.EXPIRED
        contract.pricing_rules.update(is_active=False, effective_to=end_date)
        contract.save(update_fields=["effective_to", "status", "updated_at"])
        return Response(self.get_serializer(contract).data)

    @action(detail=True, methods=["post"])
    @transaction.atomic
    def replace(self, request, pk=None):
        current = self.get_object()
        start_date = parse_date(request.data.get("effective_from", ""))
        if not start_date:
            return Response(
                {"detail": "A valid effective_from date is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if start_date <= current.effective_from:
            return Response(
                {"detail": "The replacement must start after the current contract."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        current.effective_to = start_date - timedelta(days=1)
        current.status = PartnerContract.Status.EXPIRED
        current.pricing_rules.update(is_active=False, effective_to=current.effective_to)
        current.save(update_fields=["effective_to", "status", "updated_at"])

        payload = request.data.copy()
        payload["organization"] = current.organization_id
        payload["programme"] = current.programme
        payload["status"] = PartnerContract.Status.ACTIVE
        serializer = self.get_serializer(data=payload)
        serializer.is_valid(raise_exception=True)
        replacement = serializer.save()
        return Response(self.get_serializer(replacement).data, status=status.HTTP_201_CREATED)

    @staticmethod
    def _clone_revision_allocations(current, replacement):
        """Carry allocation policy into a new pricing-rule version.

        A pricing revision must not silently drop the allocation rules that make
        the service priceable.  For the common single fixed 100% allocation,
        keep it at 100% when the gross price changes; otherwise preserve the
        existing allocation terms exactly.
        """
        source_rules = list(current.allocation_rules.filter(is_active=True).order_by("priority", "id"))

        single_full_fixed = (
            len(source_rules) == 1
            and source_rules[0].calculation_type == AllocationRule.CalculationType.FIXED
            and source_rules[0].fixed_amount == current.gross_amount
        )
        for source in source_rules:
            AllocationRule.objects.create(
                pricing_rule=replacement,
                beneficiary_role=source.beneficiary_role,
                beneficiary_organization=source.beneficiary_organization,
                beneficiary_source=source.beneficiary_source,
                label=source.label,
                calculation_type=source.calculation_type,
                fixed_amount=(
                    replacement.gross_amount
                    if single_full_fixed
                    else source.fixed_amount
                ),
                percentage=source.percentage,
                priority=source.priority,
                is_active=source.is_active,
            )
        PartnerContractViewSet._validate_revision_allocations(replacement)

    @staticmethod
    def _validate_revision_allocations(rule):
        allocations = list(rule.allocation_rules.filter(is_active=True))
        allocated_total = sum(item.calculate(rule.gross_amount) for item in allocations)
        if not allocations or allocated_total != rule.gross_amount:
            raise DRFValidationError({"allocation_rules": "Active allocations must add up to the revised gross amount."})

    @action(detail=True, methods=["post"], url_path="revise-pricing")
    @transaction.atomic
    def revise_pricing(self, request, pk=None):
        contract = self.get_object()
        contract = PartnerContract.objects.select_for_update().get(pk=contract.pk)
        incoming_rules = request.data.get("pricing_rules", [])
        if not isinstance(incoming_rules, list) or not incoming_rules:
            return Response(
                {"detail": "At least one pricing rule is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        allowed_fields = {
            "name", "service_type", "source_type", "workflow_route",
            "payment_responsibility", "equipment_owner_type",
            "min_monthly_volume", "max_monthly_volume", "gross_amount",
            "priority", "effective_from", "effective_to", "notes",
        }
        for rule_data in incoming_rules:
            if not isinstance(rule_data, dict):
                raise DRFValidationError({"pricing_rules": "Each pricing rule must be an object."})
            service_type = rule_data.get("service_type")
            current = contract.pricing_rules.filter(
                service_type=service_type, is_active=True
            ).order_by("-version", "-effective_from", "-id").first()
            payload = {key: value for key, value in rule_data.items() if key in allowed_fields}
            payload.update({"contract": contract.id, "is_active": True})
            if current and (current.supersedes_id or current.financial_records.exists()):
                try:
                    proposed_start = parse_date(str(payload.get("effective_from", "")))
                except ValueError:
                    proposed_start = None
                if not proposed_start or proposed_start <= current.effective_from:
                    raise DRFValidationError({
                        "effective_from": f"New {service_type} pricing must start after {current.effective_from}."
                    })
                payload["version"] = current.version + 1
                payload["supersedes"] = current.id
                serializer = PricingRuleSerializer(data=payload)
                serializer.is_valid(raise_exception=True)
                new_rule = serializer.save()
                self._clone_revision_allocations(current, new_rule)
                current.effective_to = new_rule.effective_from - timedelta(days=1)
                current.save(update_fields=["effective_to", "updated_at"])
            elif current:
                serializer = PricingRuleSerializer(current, data=payload, partial=True)
                serializer.is_valid(raise_exception=True)
                self._validate_revision_allocations(serializer.save())
            else:
                payload.setdefault("version", 1)
                serializer = PricingRuleSerializer(data=payload)
                serializer.is_valid(raise_exception=True)
                serializer.save()
        contract.refresh_from_db()
        return Response(self.get_serializer(contract).data)

    def get_permissions(self):
        role = IsFinanceViewer if self.action in {"list", "retrieve"} else IsInternalFinanceAdministrator
        return [IsAuthenticated(), role()]


class PricingRuleViewSet(FinanceAdminViewSet):
    queryset = PricingRule.objects.select_related("contract", "contract__organization").all()
    serializer_class = PricingRuleSerializer

    def get_permissions(self):
        role = IsFinanceViewer if self.action in {"list", "retrieve"} else IsInternalFinanceAdministrator
        return [IsAuthenticated(), role()]


class AllocationRuleViewSet(FinanceAdminViewSet):
    queryset = AllocationRule.objects.select_related(
        "pricing_rule", "beneficiary_organization"
    ).all()
    serializer_class = AllocationRuleSerializer


class BillingProfileViewSet(viewsets.ModelViewSet):
    """Singleton-style billing configuration controlled by Finance Admin."""

    serializer_class = BillingProfileSerializer
    queryset = BillingProfile.objects.all()
    http_method_names = ["get", "post", "patch", "head", "options"]

    def get_permissions(self):
        role = IsFinanceViewer if self.action in {"list", "retrieve"} else IsInternalFinanceAdministrator
        return [IsAuthenticated(), role()]

    def perform_create(self, serializer):
        serializer.save(updated_by=self.request.user)

    def perform_update(self, serializer):
        serializer.save(updated_by=self.request.user)


class ServiceAllowanceViewSet(FinanceAdminViewSet):
    serializer_class = ServiceAllowanceSerializer
    queryset = ServiceAllowance.objects.select_related(
        "organization", "contract", "approved_by"
    ).all()

    def get_permissions(self):
        if self.action in {"list", "retrieve"}:
            role = IsFinanceViewer
        elif self.action == "approve":
            role = IsInternalFinanceApprover
        else:
            role = IsInternalFinanceAdministrator
        return [IsAuthenticated(), role()]

    @action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        try:
            allowance = approve_service_allowance(self.get_object(), actor=request.user)
        except DjangoValidationError as exc:
            return Response({"detail": exc.messages}, status=status.HTTP_400_BAD_REQUEST)
        return Response(self.get_serializer(allowance).data)


class ServiceAllowanceReservationViewSet(viewsets.ReadOnlyModelViewSet):
    permission_classes = [IsAuthenticated, IsSentinelFinanceOps]
    serializer_class = ServiceAllowanceReservationSerializer
    queryset = ServiceAllowanceReservation.objects.select_related(
        "allowance", "allowance__organization", "financial_record",
        "financial_record__encounter", "actor",
    ).all()


class EncounterFinancialRecordViewSet(viewsets.ReadOnlyModelViewSet):
    permission_classes = [IsAuthenticated, IsFinanceViewer]
    serializer_class = EncounterFinancialRecordSerializer
    queryset = EncounterFinancialRecord.objects.select_related(
        "encounter",
        "encounter__patient",
        "encounter__originating_organization",
        "encounter__service_branch",
        "encounter__service_session",
        "contract",
        "pricing_rule",
    ).prefetch_related("allocations", "allocations__beneficiary_organization")

    def get_permissions(self):
        role = (IsFinanceViewer if self.action in {"list", "retrieve", "patient_receipts", "patient_receipt_evidence"}
                else IsInternalFinanceApprover if self.action == "verify_patient_receipt"
                else IsInternalFinanceOperator)
        return [IsAuthenticated(), role()]

    def get_queryset(self):
        queryset = super().get_queryset()
        encounter_id = (self.request.query_params.get("encounter_id") or "").strip()
        status_value = (self.request.query_params.get("status") or "").strip()
        if encounter_id:
            queryset = queryset.filter(encounter__encounter_id=encounter_id)
        if status_value:
            queryset = queryset.filter(status=status_value)
        return queryset

    @staticmethod
    def _receipt_request_data(item):
        return {
            "id": item.pk, "status": item.status, "receipt": item.receipt,
            "submitted_by": item.submitted_by_id, "decided_by": item.decided_by_id,
            "created_at": item.created_at, "decided_at": item.decided_at,
            "decision_reason": item.decision_reason,
        }

    @action(detail=True, methods=["get"], url_path="patient-receipts")
    def patient_receipts(self, request, pk=None):
        if not _internal_evidence_role(request.user):
            return Response(status=status.HTTP_403_FORBIDDEN)
        record = self.get_object()
        receipts = PatientReceiptRequest.objects.filter(financial_record=record).order_by("-pk")
        return Response([self._receipt_request_data(item) for item in receipts])

    @action(detail=True, methods=["post"], url_path="submit-patient-receipt")
    def submit_patient_receipt(self, request, pk=None):
        record = self.get_object()
        try:
            item = submit_patient_receipt(
                financial_record_id=record.pk, actor=request.user, evidence=request.FILES.get("evidence"),
                **{key: request.data.get(key) for key in (
                    "amount", "method", "reference", "evidence_description", "currency", "received_date",
                )},
            )
        except DjangoValidationError as exc:
            return _finance_error(exc)
        return Response(self._receipt_request_data(item), status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["get"], url_path=r"patient-receipts/(?P<receipt_id>[0-9]+)/evidence")
    def patient_receipt_evidence(self, request, pk=None, receipt_id=None):
        if not _internal_evidence_role(request.user):
            return Response(status=status.HTTP_403_FORBIDDEN)
        from uploads.storage import get_private_clinical_storage

        item = PatientReceiptRequest.objects.filter(pk=receipt_id, financial_record=self.get_object()).first()
        if not item:
            raise Http404("Receipt submission not found.")
        try:
            stream = get_private_clinical_storage().open(item.evidence_key, "rb")
        except OSError as exc:
            raise Http404("Evidence file not found.") from exc
        response = FileResponse(stream, as_attachment=True, filename="receipt-evidence", content_type="application/octet-stream")
        response["Cache-Control"] = "private, no-store"
        response["X-Content-Type-Options"] = "nosniff"
        return response

    @action(detail=True, methods=["post"], url_path="verify-patient-receipt")
    def verify_patient_receipt(self, request, pk=None):
        record = self.get_object()
        decision = request.data.get("decision")
        if decision not in ("approve", "reject"):
            return Response({"detail": "Choose approve or reject."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            item = decide_patient_receipt(
                financial_record_id=record.pk, receipt_id=request.data.get("receipt_id"), actor=request.user,
                approve=decision == "approve", reason=request.data.get("reason", ""),
            )
        except PatientReceiptRequest.DoesNotExist:
            raise Http404("Receipt submission not found.")
        except (DjangoValidationError, ValueError, TypeError) as exc:
            message = exc.messages if hasattr(exc, "messages") else [str(exc)]
            return Response({"detail": message}, status=status.HTTP_400_BAD_REQUEST)
        return Response(self._receipt_request_data(item))

    @action(detail=True, methods=["post"], url_path="sync-lifecycle")
    def sync_lifecycle(self, request, pk=None):
        record = self.get_object()
        try:
            record = sync_encounter_finance_lifecycle(record.encounter, actor=request.user)
        except (DjangoValidationError, ValueError, TypeError) as exc:
            message = exc.messages if hasattr(exc, "messages") else [str(exc)]
            return Response({"detail": message}, status=status.HTTP_400_BAD_REQUEST)
        return Response(self.get_serializer(record).data)

    @action(detail=True, methods=["post"])
    def price(self, request, pk=None):
        record = self.get_object()
        try:
            record = price_encounter(
                record.encounter,
                actor=request.user,
                force=bool(request.data.get("force", False)),
            )
        except DjangoValidationError as exc:
            message = exc.messages if hasattr(exc, "messages") else [str(exc)]
            return Response({"detail": message}, status=status.HTTP_400_BAD_REQUEST)
        return Response(self.get_serializer(record).data)

    @action(detail=True, methods=["post"], url_path="reserve-originating-wallet")
    def reserve_originating_wallet(self, request, pk=None):
        record = self.get_object()
        try:
            reservation = reserve_financial_record_from_originating_wallet(
                record, actor=request.user, reference=request.data.get("reference", "")
            )
        except (DjangoValidationError, ValueError, TypeError) as exc:
            message = exc.messages if hasattr(exc, "messages") else [str(exc)]
            return Response({"detail": message}, status=status.HTTP_400_BAD_REQUEST)
        return Response(WalletReservationSerializer(reservation).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["post"], url_path="capture-wallet")
    def capture_wallet(self, request, pk=None):
        record = self.get_object()
        try:
            reservation = capture_financial_record_wallet_reservation(
                record, actor=request.user, reference=request.data.get("reference", "")
            )
        except (DjangoValidationError, ValueError, TypeError) as exc:
            message = exc.messages if hasattr(exc, "messages") else [str(exc)]
            return Response({"detail": message}, status=status.HTTP_400_BAD_REQUEST)
        return Response(WalletReservationSerializer(reservation).data)


class OrganizationWalletViewSet(FinanceAdminViewSet):
    queryset = OrganizationWallet.objects.select_related("organization").all()
    serializer_class = OrganizationWalletSerializer

    def get_permissions(self):
        if self.action in {"list", "retrieve", "sentinel_treasury"}:
            role = IsFinanceViewer
        elif self.action in {"top_up", "reserve"}:
            role = IsInternalFinanceOperator
        else:
            role = IsInternalFinanceAdministrator
        return [IsAuthenticated(), role()]

    @action(detail=False, methods=["get"], url_path="sentinel-treasury")
    def sentinel_treasury(self, request):
        wallets = eligible_sentinel_treasury_wallets()
        return Response(self.get_serializer(wallets, many=True).data)

    @action(detail=True, methods=["post"], url_path="top-up")
    def top_up(self, request, pk=None):
        wallet = self.get_object()
        try:
            entry = top_up_wallet(
                wallet=wallet,
                amount=request.data.get("amount"),
                idempotency_key=request.data.get("idempotency_key", ""),
                actor=request.user,
                reference=request.data.get("reference", ""),
                description=request.data.get("description", ""),
                metadata=request.data.get("metadata") or {},
            )
        except (DjangoValidationError, ValueError, TypeError) as exc:
            message = exc.messages if hasattr(exc, "messages") else [str(exc)]
            return Response({"detail": message}, status=status.HTTP_400_BAD_REQUEST)
        return Response(WalletLedgerEntrySerializer(entry).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["post"])
    def adjust(self, request, pk=None):
        return Response(
            {"detail": "Direct wallet adjustment is disabled. Create a finance action request."},
            status=status.HTTP_405_METHOD_NOT_ALLOWED,
        )

    @action(detail=True, methods=["post"])
    def refund(self, request, pk=None):
        return Response(
            {"detail": "Direct refund is disabled. Create a finance action request."},
            status=status.HTTP_405_METHOD_NOT_ALLOWED,
        )

    @action(detail=True, methods=["post"])
    def reserve(self, request, pk=None):
        wallet = self.get_object()
        try:
            record = EncounterFinancialRecord.objects.get(pk=request.data.get("financial_record_id"))
            reservation = reserve_wallet_funds(
                wallet=wallet,
                financial_record=record,
                amount=request.data.get("amount"),
                idempotency_key=request.data.get("idempotency_key", ""),
                actor=request.user,
                reference=request.data.get("reference", ""),
            )
        except EncounterFinancialRecord.DoesNotExist:
            return Response({"detail": "Financial record not found."}, status=status.HTTP_404_NOT_FOUND)
        except (DjangoValidationError, ValueError, TypeError) as exc:
            message = exc.messages if hasattr(exc, "messages") else [str(exc)]
            return Response({"detail": message}, status=status.HTTP_400_BAD_REQUEST)
        return Response(WalletReservationSerializer(reservation).data, status=status.HTTP_201_CREATED)


class WalletLedgerEntryViewSet(viewsets.ReadOnlyModelViewSet):
    permission_classes = [IsAuthenticated, IsFinanceViewer]
    serializer_class = WalletLedgerEntrySerializer
    queryset = WalletLedgerEntry.objects.select_related(
        "wallet", "wallet__organization", "financial_record", "reservation", "actor"
    ).all()


class WalletReservationViewSet(viewsets.ReadOnlyModelViewSet):
    permission_classes = [IsAuthenticated, IsFinanceViewer]
    serializer_class = WalletReservationSerializer
    queryset = WalletReservation.objects.select_related(
        "wallet", "wallet__organization", "financial_record", "financial_record__encounter"
    ).all()

    def get_permissions(self):
        role = IsFinanceViewer if self.action in {"list", "retrieve"} else IsInternalFinanceOperator
        return [IsAuthenticated(), role()]

    @action(detail=True, methods=["post"])
    def capture(self, request, pk=None):
        reservation = self.get_object()
        try:
            reservation = capture_wallet_reservation(
                reservation,
                amount=request.data.get("amount"),
                idempotency_key=request.data.get("idempotency_key"),
                actor=request.user,
                reference=request.data.get("reference", ""),
            )
        except (DjangoValidationError, ValueError, TypeError) as exc:
            message = exc.messages if hasattr(exc, "messages") else [str(exc)]
            return Response({"detail": message}, status=status.HTTP_400_BAD_REQUEST)
        return Response(self.get_serializer(reservation).data)

    @action(detail=True, methods=["post"])
    def release(self, request, pk=None):
        reservation = self.get_object()
        try:
            reservation = release_wallet_reservation(
                reservation,
                amount=request.data.get("amount"),
                idempotency_key=request.data.get("idempotency_key"),
                actor=request.user,
                reference=request.data.get("reference", ""),
            )
        except (DjangoValidationError, ValueError, TypeError) as exc:
            message = exc.messages if hasattr(exc, "messages") else [str(exc)]
            return Response({"detail": message}, status=status.HTTP_400_BAD_REQUEST)
        return Response(self.get_serializer(reservation).data)


class BankTransferFundingRequestViewSet(viewsets.ModelViewSet):
    serializer_class = BankTransferFundingRequestSerializer
    permission_classes = [IsAuthenticated]
    http_method_names = ["get", "post", "head", "options"]
    queryset = BankTransferFundingRequest.objects.select_related(
        "wallet", "wallet__organization", "requester", "verified_by", "approved_by", "ledger_entry"
    ).all()

    def _is_finance_ops(self):
        return IsSentinelFinanceOps().has_permission(self.request, self)

    def get_queryset(self):
        queryset = super().get_queryset()
        if _internal_evidence_role(self.request.user):
            return queryset
        if self._is_finance_ops():
            status_value = (self.request.query_params.get("status") or "").strip()
            return queryset.filter(status=status_value) if status_value else queryset
        organization = get_user_organization(self.request.user)
        return queryset.filter(wallet__organization=organization) if organization else queryset.none()

    def perform_create(self, serializer):
        wallet = serializer.validated_data["wallet"]
        if not self._is_finance_ops():
            organization = get_user_organization(self.request.user)
            if organization is None or wallet.organization_id != organization.id:
                from rest_framework.exceptions import PermissionDenied
                raise PermissionDenied("You can only request funding for your own organisation.")
        profile = BillingProfile.objects.filter(is_active=True, currency=wallet.currency).first()
        if not profile or not profile.is_complete:
            from rest_framework.exceptions import ValidationError
            raise ValidationError("Sentinel bank-transfer details have not been configured for this currency.")
        billing_snapshot = {
            "legal_entity_name": profile.legal_entity_name,
            "trading_name": profile.trading_name,
            "registered_address": profile.registered_address,
            "company_registration_number": profile.company_registration_number,
            "tax_identification_number": profile.tax_identification_number,
            "finance_email": profile.finance_email,
            "finance_phone": profile.finance_phone,
            "bank_name": profile.bank_name,
            "bank_account_name": profile.bank_account_name,
            "bank_account_number": profile.bank_account_number,
            "bank_branch_code": profile.bank_branch_code,
            "currency": profile.currency,
            "transfer_instructions": profile.transfer_instructions,
            "funding_request_prefix": profile.funding_request_prefix,
            "receipt_prefix": profile.receipt_prefix,
        }
        organization = wallet.organization
        customer_snapshot = {
            "organization_id": organization.id,
            "name": organization.name,
            "address": organization.address,
            "email": organization.contact_email,
            "phone": organization.phone,
        }
        request_reference = f"{profile.funding_request_prefix}-{uuid.uuid4().hex[:12].upper()}"
        instance = serializer.save(
            requester=self.request.user, currency=wallet.currency,
            request_reference=request_reference, billing_snapshot=billing_snapshot,
            customer_snapshot=customer_snapshot,
            expires_at=timezone.now() + timedelta(days=7),
        )
        instance.full_clean()
        instance.save()

    @action(detail=True, methods=["get"], url_path="funding-request-pdf")
    def funding_request_pdf(self, request, pk=None):
        funding_request = self.get_object()
        try:
            document = render_bank_transfer_document(funding_request)
        except UnreliableDocumentSnapshot as exc:
            return Response(
                {"detail": str(exc)},
                status=status.HTTP_409_CONFLICT,
            )
        response = HttpResponse(
            document, content_type="application/pdf"
        )
        response["Content-Disposition"] = (
            f'attachment; filename="{funding_request.request_reference}.pdf"'
        )
        return response

    @action(detail=True, methods=["get"], url_path="receipt-pdf")
    def receipt_pdf(self, request, pk=None):
        funding_request = self.get_object()
        if funding_request.status != BankTransferFundingRequest.Status.CREDITED:
            return Response(
                {"detail": "A receipt is available only after the transfer is approved and credited."},
                status=status.HTTP_409_CONFLICT,
            )
        try:
            document = render_bank_transfer_document(funding_request, receipt=True)
        except UnreliableDocumentSnapshot as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_409_CONFLICT)
        response = HttpResponse(document, content_type="application/pdf")
        response["Content-Disposition"] = (
            f'attachment; filename="{funding_request.receipt_reference}.pdf"'
        )
        return response

    @action(detail=True, methods=["get"], url_path="proof-download")
    def proof_download(self, request, pk=None):
        funding_request = self.get_object()
        organization = get_user_organization(request.user)
        owns_request = bool(
            organization and funding_request.wallet.organization_id == organization.id
        )
        if not owns_request and not _internal_evidence_role(request.user):
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied("You do not have permission to download this evidence.")
        return _evidence_response(funding_request.proof)

    @action(detail=True, methods=["post"], url_path="submit-proof")
    def submit_proof(self, request, pk=None):
        try:
            funding_request = submit_bank_transfer_proof(
                self.get_object(), request.FILES.get("proof"), actor=request.user
            )
        except (DjangoValidationError, ValueError, TypeError) as exc:
            message = exc.messages if hasattr(exc, "messages") else [str(exc)]
            return Response({"detail": message}, status=status.HTTP_400_BAD_REQUEST)
        return Response(self.get_serializer(funding_request).data)

    def _require_finance_ops(self):
        if not self._is_finance_ops():
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied("Sentinel Finance permission is required.")

    def _require_finance_role(self, permission_class):
        if not permission_class().has_permission(self.request, self):
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied("The required Sentinel Finance role is not assigned.")

    @action(detail=True, methods=["post"])
    def verify(self, request, pk=None):
        self._require_finance_role(IsInternalFinanceOperator)
        try:
            funding_request = verify_bank_transfer(
                self.get_object(),
                received_amount=request.data.get("received_amount"),
                bank_transaction_reference=request.data.get("bank_transaction_reference"),
                value_date=parse_date(request.data.get("value_date", "")),
                actor=request.user,
                notes=request.data.get("notes", ""),
            )
        except (DjangoValidationError, ValueError, TypeError) as exc:
            message = exc.messages if hasattr(exc, "messages") else [str(exc)]
            return Response({"detail": message}, status=status.HTTP_400_BAD_REQUEST)
        return Response(self.get_serializer(funding_request).data)

    @action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        self._require_finance_role(IsInternalFinanceApprover)
        try:
            funding_request = approve_bank_transfer(self.get_object(), actor=request.user)
        except (DjangoValidationError, ValueError, TypeError) as exc:
            message = exc.messages if hasattr(exc, "messages") else [str(exc)]
            return Response({"detail": message}, status=status.HTTP_400_BAD_REQUEST)
        return Response(self.get_serializer(funding_request).data)

    @action(detail=True, methods=["post"])
    def reject(self, request, pk=None):
        self._require_finance_role(IsInternalFinanceApprover)
        try:
            funding_request = reject_bank_transfer(
                self.get_object(), reason=request.data.get("reason"), actor=request.user
            )
        except (DjangoValidationError, ValueError, TypeError) as exc:
            message = exc.messages if hasattr(exc, "messages") else [str(exc)]
            return Response({"detail": message}, status=status.HTTP_400_BAD_REQUEST)
        return Response(self.get_serializer(funding_request).data)

class SettlementBatchViewSet(FinanceAdminViewSet):
    serializer_class = SettlementBatchSerializer
    queryset = SettlementBatch.objects.select_related(
        "beneficiary_organization", "approved_by"
    ).prefetch_related("items", "items__allocation", "items__allocation__financial_record")

    def get_permissions(self):
        if self.action in {"list", "retrieve"}:
            role = IsFinanceViewer
        elif self.action == "evidence_download":
            return [IsAuthenticated()]
        elif self.action == "approve":
            role = IsInternalFinanceApprover
        else:
            role = IsInternalFinanceOperator
        return [IsAuthenticated(), role()]

    def create(self, request, *args, **kwargs):
        try:
            from organizations.models import Organization
            organization = Organization.objects.get(pk=request.data.get("beneficiary_organization"))
            batch = create_settlement_batch(
                beneficiary_organization=organization,
                period_start=parse_date(request.data.get("period_start", "")),
                period_end=parse_date(request.data.get("period_end", "")),
                currency=request.data.get("currency", "NGN"),
                actor=request.user,
            )
        except Organization.DoesNotExist:
            return Response({"detail": "Beneficiary organisation not found."}, status=status.HTTP_404_NOT_FOUND)
        except (DjangoValidationError, ValueError, TypeError) as exc:
            message = exc.messages if hasattr(exc, "messages") else [str(exc)]
            return Response({"detail": message}, status=status.HTTP_400_BAD_REQUEST)
        return Response(self.get_serializer(batch).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        try:
            batch = approve_settlement_batch(self.get_object(), actor=request.user)
        except DjangoValidationError as exc:
            return Response({"detail": exc.messages}, status=status.HTTP_400_BAD_REQUEST)
        return Response(self.get_serializer(batch).data)

    @action(detail=True, methods=["post"], url_path="mark-paid")
    def mark_paid(self, request, pk=None):
        try:
            batch = mark_settlement_batch_paid(
                self.get_object(),
                external_reference=request.data.get("external_reference", ""),
                actor=request.user,
                payment_evidence=request.FILES.get("payment_evidence"),
            )
        except DjangoValidationError as exc:
            return Response({"detail": exc.messages}, status=status.HTTP_400_BAD_REQUEST)
        return Response(self.get_serializer(batch).data)

    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        try:
            batch = cancel_settlement_batch(
                self.get_object(), reason=request.data.get("reason", ""), actor=request.user
            )
        except DjangoValidationError as exc:
            return Response({"detail": exc.messages}, status=status.HTTP_400_BAD_REQUEST)
        return Response(self.get_serializer(batch).data)

    @action(detail=True, methods=["get"], url_path="evidence-download")
    def evidence_download(self, request, pk=None):
        if not _internal_evidence_role(request.user):
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied("You do not have permission to download this evidence.")
        return _evidence_response(self.get_object().payment_evidence)


from django.db import models
from django.db.models import Sum
from django.utils import timezone
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView
from common.tenant import get_user_organization
from organizations.models import Organization
from .serializers import PartnerFinanceSummarySerializer


def _active_contract_for(organization):
    today = timezone.localdate()
    return (
        PartnerContract.objects.filter(
            organization=organization,
            status=PartnerContract.Status.ACTIVE,
            effective_from__lte=today,
        )
        .filter(models.Q(effective_to__isnull=True) | models.Q(effective_to__gte=today))
        .order_by("-effective_from")
        .first()
    )


class FinanceDashboardSummaryView(APIView):
    permission_classes = [IsAuthenticated, IsFinanceViewer]

    def get(self, request):
        wallet_totals = WalletLedgerEntry.objects.aggregate(
            available=Sum("available_delta"), reserved=Sum("reserved_delta")
        )
        partners = OrganizationWallet.objects.filter(
            is_active=True, organization__is_active=True, organization__organization_type__in=("clinic", "hospital"),
        ).exclude(pk__in=eligible_sentinel_treasury_wallets().values("pk"))
        balances = partners.values("organization__organization_type", "currency").annotate(
            wallets=Count("pk", distinct=True), available=Sum("ledger_entries__available_delta"),
            reserved=Sum("ledger_entries__reserved_delta"),
        ).order_by("organization__organization_type", "currency")
        funding = BankTransferFundingRequest.objects.filter(wallet__in=partners).exclude(status__in=(
            BankTransferFundingRequest.Status.CREDITED, BankTransferFundingRequest.Status.REJECTED,
            BankTransferFundingRequest.Status.EXPIRED, BankTransferFundingRequest.Status.REVERSED,
        )).values("wallet__organization__organization_type", "wallet__currency").annotate(total=Count("pk"))
        pending = {(row["wallet__organization__organization_type"], row["wallet__currency"]): row["total"] for row in funding}
        settlement_totals = SettlementBatch.objects.values("status").annotate(total=Sum("total_amount"))
        return Response({
            "contracts": PartnerContract.objects.count(),
            "active_contracts": PartnerContract.objects.filter(status=PartnerContract.Status.ACTIVE).count(),
            "pricing_rules": PricingRule.objects.filter(is_active=True).count(),
            "wallets": OrganizationWallet.objects.filter(is_active=True).count(),
            "wallet_available": str(wallet_totals["available"] or 0),
            "wallet_reserved": str(wallet_totals["reserved"] or 0),
            "partner_wallets": [{
                "kind": row["organization__organization_type"], "currency": row["currency"], "wallets": row["wallets"],
                "available": str(row["available"] or 0), "reserved": str(row["reserved"] or 0),
                "pending_funding": pending.get((row["organization__organization_type"], row["currency"]), 0),
            } for row in balances],
            "financial_records": EncounterFinancialRecord.objects.count(),
            "awaiting_payment": EncounterFinancialRecord.objects.filter(status=EncounterFinancialRecord.Status.AWAITING_PAYMENT).count(),
            "captured": EncounterFinancialRecord.objects.filter(status=EncounterFinancialRecord.Status.CAPTURED).count(),
            "settlements": {row["status"]: str(row["total"] or 0) for row in settlement_totals},
        })


class PartnerFinanceView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        organization = get_user_organization(request.user)
        if not organization:
            return Response({"detail": "No organisation is linked to this account."}, status=status.HTTP_403_FORBIDDEN)
        wallet = OrganizationWallet.objects.filter(organization=organization, currency="NGN", is_active=True).first()
        today = timezone.localdate()
        contracts = PartnerContract.objects.filter(
            organization=organization, status=PartnerContract.Status.ACTIVE, effective_from__lte=today
        ).filter(Q(effective_to__isnull=True) | Q(effective_to__gte=today)).order_by("programme", "-effective_from", "-id")
        contract = contracts.first()
        rules = PricingRule.objects.filter(
            contract__in=contracts, is_active=True, effective_from__lte=today
        ).filter(Q(effective_to__isnull=True) | Q(effective_to__gte=today)).select_related("contract").prefetch_related("allocation_rules").order_by("service_type", "priority", "-version")
        ledger = WalletLedgerEntry.objects.none()
        if wallet:
            ledger = wallet.ledger_entries.select_related("financial_record")[:50]
        records = EncounterFinancialRecord.objects.select_related(
            "encounter", "contract", "pricing_rule", "encounter__originating_organization"
        ).filter(encounter__originating_organization=organization)[:25]
        data = {
            "organization_id": organization.id,
            "organization_name": organization.name,
            "organization_type": organization.organization_type,
            "wallet": wallet,
            "active_contract": contract,
            "active_contracts": contracts,
            "active_pricing_rules": rules,
            "recent_ledger": ledger,
            "recent_financial_records": records,
        }
        return Response(PartnerFinanceSummarySerializer(data).data)


class FinanceOrganizationOptionsView(APIView):
    permission_classes = [IsAuthenticated, IsFinanceViewer]

    def get(self, request):
        organizations = Organization.objects.filter(
            is_active=True, organization_type__in={"clinic", "hospital"}
        ).prefetch_related("branches").order_by("name")
        return Response([
            {
                "id": organization.id,
                "name": organization.name,
                "organization_type": organization.organization_type,
                "clinic_id": organization.clinic_id,
                "branches": [
                    {"id": branch.id, "name": branch.name}
                    for branch in organization.branches.all() if branch.is_active
                ],
            }
            for organization in organizations
        ])


class FinanceActionRequestViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = FinanceActionRequestSerializer
    permission_classes = [IsAuthenticated, IsFinanceViewer]
    queryset = FinanceActionRequest.objects.select_related(
        "wallet", "wallet__organization", "financial_record", "related_entry",
        "requested_by", "decided_by", "posted_entry",
    ).all()

    def get_permissions(self):
        role = IsFinanceViewer
        if self.action in {"create", "submit", "execute", "cancel"}:
            role = IsInternalFinanceOperator
        elif self.action in {"approve", "reject"}:
            role = IsInternalFinanceApprover
        return [IsAuthenticated(), role()]

    @action(detail=False, methods=["get"], url_path="prefunding-pools")
    def prefunding_pools(self, request):
        from .prefunding import CREDIT, PrefundingAttributionError, returnable_prefunding

        pools = WalletLedgerEntry.objects.filter(
            metadata__direction=CREDIT, metadata__sentinel_treasury_prefunding=True,
        ).select_related("wallet__organization", "related_entry__wallet__organization")
        result = []
        for credit in pools:
            try:
                if not credit.related_entry_id:
                    raise PrefundingAttributionError("Original Treasury debit is missing.")
                available = returnable_prefunding(credit, credit.wallet, credit.related_entry.wallet)
                if available == 0:
                    continue
                blocker = ""
            except DjangoValidationError as exc:
                available = None
                blocker = exc.messages[0]
            result.append({
                "id": credit.pk, "wallet": credit.wallet_id, "currency": credit.currency,
                "organization": credit.wallet.organization.name, "reference": credit.reference,
                "available": str(available) if available is not None else None, "blocker": blocker,
            })
        response = Response(result)
        response["Cache-Control"] = "private, no-store"
        return response

    def _reversal_transition(self, request, operation):
        from . import treasury_reversals
        item = self.get_object()
        if item.action_type != "treasury_reversal":
            return Response({"detail": "This action is only for Treasury reversals."}, status=400)
        kwargs = {"actor": request.user}
        if operation == "cancel":
            kwargs["reason"] = request.data.get("reason", "")
        try:
            item = getattr(treasury_reversals, operation + "_reversal")(item, **kwargs)
        except DjangoValidationError as exc:
            return _finance_error(exc)
        return Response(self.get_serializer(item).data)

    @action(detail=True, methods=["post"])
    def submit(self, request, pk=None):
        return self._reversal_transition(request, "submit")

    @action(detail=True, methods=["post"])
    def execute(self, request, pk=None):
        return self._reversal_transition(request, "execute")

    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        return self._reversal_transition(request, "cancel")

    def create(self, request, *args, **kwargs):
        try:
            wallet = OrganizationWallet.objects.get(pk=request.data.get("wallet"))
            record = EncounterFinancialRecord.objects.filter(
                pk=request.data.get("financial_record")
            ).first()
            related_entry = WalletLedgerEntry.objects.filter(pk=request.data.get("related_entry")).first()
            action_request = create_finance_action_request(
                action_type=request.data.get("action_type"), wallet=wallet,
                amount=request.data.get("amount"), reason=request.data.get("reason"),
                external_reference=request.data.get("external_reference"),
                idempotency_key=request.data.get("idempotency_key"), requested_by=request.user,
                financial_record=record, related_entry=related_entry,
                evidence=request.FILES.get("evidence"),
            )
        except OrganizationWallet.DoesNotExist:
            return Response({"detail": "Wallet not found."}, status=status.HTTP_404_NOT_FOUND)
        except (DjangoValidationError, ValueError, TypeError) as exc:
            message = exc.messages if hasattr(exc, "messages") else [str(exc)]
            return Response({"detail": message}, status=status.HTTP_400_BAD_REQUEST)
        return Response(self.get_serializer(action_request).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        try:
            action_request = approve_finance_action_request(self.get_object(), decided_by=request.user)
        except DjangoValidationError as exc:
            return Response({"detail": exc.messages}, status=status.HTTP_400_BAD_REQUEST)
        return Response(self.get_serializer(action_request).data)

    @action(detail=True, methods=["post"])
    def reject(self, request, pk=None):
        try:
            action_request = reject_finance_action_request(
                self.get_object(), decided_by=request.user, reason=request.data.get("reason")
            )
        except DjangoValidationError as exc:
            return Response({"detail": exc.messages}, status=status.HTTP_400_BAD_REQUEST)
        return Response(self.get_serializer(action_request).data)

    @action(detail=True, methods=["get"], url_path="evidence-download")
    def evidence_download(self, request, pk=None):
        if not _internal_evidence_role(request.user):
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied("You do not have permission to download this evidence.")
        return _evidence_response(self.get_object().evidence)


class FinanceControlAuditViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = FinanceControlAuditSerializer
    permission_classes = [IsAuthenticated, IsFinanceViewer]
    queryset = FinanceControlAudit.objects.select_related(
        "actor", "wallet", "financial_record", "action_request", "settlement_batch"
    ).all()


class FinanceReconciliationView(APIView):
    permission_classes = [IsAuthenticated, IsFinanceViewer]

    def get(self, request):
        return Response(reconcile_finance_controls())


class FinanceCapabilitiesView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        def allowed(permission):
            return permission().has_permission(request, self)

        return Response({
            "can_view": True,
            "can_operate": allowed(IsInternalFinanceOperator),
            "can_verify": allowed(IsInternalFinanceOperator),
            "can_approve": allowed(IsInternalFinanceApprover),
            "can_administer": allowed(IsInternalFinanceAdministrator),
            "can_request_corrections": allowed(IsInternalFinanceOperator),
            "can_decide_corrections": allowed(IsInternalFinanceApprover),
            "can_prepare_settlements": allowed(IsInternalFinanceOperator),
            "can_approve_settlements": allowed(IsInternalFinanceApprover),
            "can_mark_settlements_paid": allowed(IsInternalFinanceOperator),
            "can_configure_pricing": allowed(IsInternalFinanceAdministrator),
            "internal_finance": {
                "can_administer": allowed(IsInternalFinanceAdministrator),
                "can_operate": allowed(IsInternalFinanceOperator),
                "can_approve": allowed(IsInternalFinanceApprover),
                "can_manage_service_partners": allowed(IsInternalFinanceAdministrator),
                "can_manage_service_sessions": allowed(IsInternalFinanceSessionManager),
            },
        })


def _finance_error(exc):
    message = exc.messages if hasattr(exc, "messages") else [str(exc)]
    return Response({"detail": message}, status=status.HTTP_400_BAD_REQUEST)


class EncounterSponsorshipViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = EncounterSponsorshipSerializer
    queryset = EncounterSponsorship.objects.select_related(
        "encounter", "encounter__patient", "encounter__patient__assigned_clinic",
        "encounter__service_branch", "financial_record", "sponsor_wallet__organization",
        "created_by", "decided_by", "reservation",
    ).prefetch_related("events", "events__actor")

    def get_permissions(self):
        if self.action in {"list", "retrieve"}:
            role = IsFinanceViewer
        elif self.action in {"approve", "reject"}:
            role = IsInternalFinanceApprover
        else:
            role = IsInternalFinanceOperator
        return [IsAuthenticated(), role()]

    def get_queryset(self):
        queryset = super().get_queryset()
        for parameter, field in (
            ("status", "status"), ("organization", "encounter__patient__assigned_clinic_id"),
            ("branch", "encounter__service_branch_id"),
            ("service_session", "encounter__service_session_id"),
        ):
            value = (self.request.query_params.get(parameter) or "").strip()
            if value and (parameter == "status" or value.isdigit()):
                queryset = queryset.filter(**{field: value})
        date_from = parse_date((self.request.query_params.get("date_from") or "").strip())
        date_to = parse_date((self.request.query_params.get("date_to") or "").strip())
        if date_from:
            queryset = queryset.filter(created_at__date__gte=date_from)
        if date_to:
            queryset = queryset.filter(created_at__date__lte=date_to)
        return queryset

    def create(self, request):
        try:
            encounter = ScreeningEncounter.objects.select_related("patient").get(pk=request.data.get("encounter"))
            wallet = OrganizationWallet.objects.select_related("organization").get(pk=request.data.get("sponsor_wallet"))
            sponsorship = create_encounter_sponsorship(
                encounter=encounter, sponsor_wallet=wallet,
                category=request.data.get("category", ""), reason=request.data.get("reason", ""),
                idempotency_key=request.data.get("idempotency_key", ""), actor=request.user,
            )
        except (ScreeningEncounter.DoesNotExist, OrganizationWallet.DoesNotExist):
            return Response({"detail": "Encounter or Sentinel wallet not found."}, status=status.HTTP_404_NOT_FOUND)
        except (DjangoValidationError, ValueError, TypeError) as exc:
            return _finance_error(exc)
        return Response(self.get_serializer(sponsorship).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["post"])
    def submit(self, request, pk=None):
        try:
            item = submit_encounter_sponsorship(self.get_object(), actor=request.user)
        except DjangoValidationError as exc:
            return _finance_error(exc)
        return Response(self.get_serializer(item).data)

    @action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        try:
            item = decide_encounter_sponsorship(self.get_object(), actor=request.user, approve=True)
        except DjangoValidationError as exc:
            return _finance_error(exc)
        return Response(self.get_serializer(item).data)

    @action(detail=True, methods=["post"])
    def reject(self, request, pk=None):
        try:
            item = decide_encounter_sponsorship(
                self.get_object(), actor=request.user, approve=False,
                reason=request.data.get("reason", ""),
            )
        except DjangoValidationError as exc:
            return _finance_error(exc)
        return Response(self.get_serializer(item).data)

    @action(detail=True, methods=["post"])
    def capture(self, request, pk=None):
        try:
            item = capture_encounter_sponsorship(self.get_object(), actor=request.user)
        except DjangoValidationError as exc:
            return _finance_error(exc)
        return Response(self.get_serializer(item).data)

    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        try:
            item = cancel_encounter_sponsorship(
                self.get_object(), actor=request.user, reason=request.data.get("reason", "")
            )
        except DjangoValidationError as exc:
            return _finance_error(exc)
        return Response(self.get_serializer(item).data)


class FounderFundedExpenseViewSet(viewsets.ReadOnlyModelViewSet):
    parser_classes = [MultiPartParser, FormParser, JSONParser]
    serializer_class = FounderFundedExpenseSerializer
    queryset = FounderFundedExpense.objects.select_related(
        "created_by", "decided_by"
    ).prefetch_related("events", "events__actor")

    def get_permissions(self):
        if self.action in {"list", "retrieve", "evidence"}:
            role = IsFinanceViewer
        elif self.action in {"approve", "reject"}:
            role = IsInternalFinanceApprover
        else:
            role = IsInternalFinanceOperator
        return [IsAuthenticated(), role()]

    def create(self, request):
        try:
            item = create_founder_funded_expense(
                expense_date=request.data.get("expense_date"),
                category=request.data.get("category", ""),
                supplier_payee=request.data.get("supplier_payee", ""),
                description=request.data.get("description", ""),
                amount=request.data.get("amount"), currency=request.data.get("currency", "NGN"),
                evidence=request.FILES.get("evidence") if hasattr(request, "FILES") else None,
                funding_treatment=request.data.get("funding_treatment", ""),
                idempotency_key=request.data.get("idempotency_key", ""), actor=request.user,
            )
        except (DjangoValidationError, ValueError, TypeError) as exc:
            return _finance_error(exc)
        return Response(self.get_serializer(item).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["post"])
    def submit(self, request, pk=None):
        try:
            item = submit_founder_funded_expense(self.get_object(), actor=request.user)
        except DjangoValidationError as exc:
            return _finance_error(exc)
        return Response(self.get_serializer(item).data)

    @action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        try:
            item = decide_founder_funded_expense(self.get_object(), actor=request.user, approve=True)
        except DjangoValidationError as exc:
            return _finance_error(exc)
        return Response(self.get_serializer(item).data)

    @action(detail=True, methods=["post"])
    def reject(self, request, pk=None):
        try:
            item = decide_founder_funded_expense(
                self.get_object(), actor=request.user, approve=False, reason=request.data.get("reason", "")
            )
        except DjangoValidationError as exc:
            return _finance_error(exc)
        return Response(self.get_serializer(item).data)

    @action(detail=True, methods=["get"])
    def evidence(self, request, pk=None):
        return _evidence_response(self.get_object().evidence)


class TreasuryTransferViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = TreasuryTransferSerializer
    queryset = TreasuryTransfer.objects.select_related(
        "wallet__organization", "created_by", "decided_by", "executed_by",
        "ledger_entry", "reversal_entry",
    ).prefetch_related("events", "events__actor", "reversal_requests")

    @action(detail=True, methods=["post"], url_path="reversal-requests", parser_classes=[MultiPartParser, FormParser])
    def reversal_requests(self, request, pk=None):
        from .treasury_reversals import request_reversal
        try:
            item = request_reversal(self.get_object(), actor=request.user,
                reversal_kind=request.data.get("reversal_kind", ""),
                reversal_reference=request.data.get("reversal_reference", ""),
                reason=request.data.get("reason", ""), evidence=request.FILES.get("evidence"),
                idempotency_key=request.data.get("idempotency_key", ""))
        except DjangoValidationError as exc:
            return _finance_error(exc)
        return Response(FinanceActionRequestSerializer(item).data, status=201)

    def get_permissions(self):
        if self.action in {"list", "retrieve", "evidence", "reversal_evidence"}:
            role = IsFinanceViewer
        elif self.action in {"approve", "reject", "reverse"}:
            role = IsInternalFinanceApprover
        else:
            role = IsInternalFinanceOperator
        return [IsAuthenticated(), role()]

    def get_queryset(self):
        queryset = super().get_queryset()
        status_value = (self.request.query_params.get("status") or "").strip()
        return queryset.filter(status=status_value) if status_value else queryset

    def create(self, request):
        try:
            wallet = OrganizationWallet.objects.select_related("organization").get(pk=request.data.get("wallet"))
            founder_expense = None
            founder_expense_id = request.data.get("founder_expense")
            if founder_expense_id not in (None, ""):
                founder_expense = FounderFundedExpense.objects.get(pk=founder_expense_id)
            transfer = create_treasury_transfer(
                wallet=wallet, amount=request.data.get("amount"),
                category=request.data.get("category", ""),
                purpose=request.data.get("purpose", ""),
                destination_label=request.data.get("destination_label", ""),
                idempotency_key=request.data.get("idempotency_key", ""), actor=request.user,
                founder_expense=founder_expense,
            )
        except (OrganizationWallet.DoesNotExist, FounderFundedExpense.DoesNotExist):
            return Response({"detail": "Sentinel wallet or founder expense not found."}, status=status.HTTP_404_NOT_FOUND)
        except (DjangoValidationError, ValueError, TypeError) as exc:
            return _finance_error(exc)
        return Response(self.get_serializer(transfer).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["post"])
    def submit(self, request, pk=None):
        try:
            item = submit_treasury_transfer(self.get_object(), actor=request.user)
        except DjangoValidationError as exc:
            return _finance_error(exc)
        return Response(self.get_serializer(item).data)

    @action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        try:
            item = decide_treasury_transfer(self.get_object(), actor=request.user, approve=True)
        except DjangoValidationError as exc:
            return _finance_error(exc)
        return Response(self.get_serializer(item).data)

    @action(detail=True, methods=["post"])
    def reject(self, request, pk=None):
        try:
            item = decide_treasury_transfer(
                self.get_object(), actor=request.user, approve=False,
                reason=request.data.get("reason", ""),
            )
        except DjangoValidationError as exc:
            return _finance_error(exc)
        return Response(self.get_serializer(item).data)

    @action(detail=True, methods=["post"], parser_classes=[MultiPartParser, FormParser])
    def execute(self, request, pk=None):
        try:
            item = record_treasury_transfer_execution(
                self.get_object(), actor=request.user,
                execution_date=request.data.get("execution_date"),
                external_reference=request.data.get("external_reference", ""),
                evidence=request.FILES.get("evidence"),
            )
        except DjangoValidationError as exc:
            return _finance_error(exc)
        return Response(self.get_serializer(item).data)

    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        try:
            item = cancel_treasury_transfer(
                self.get_object(), actor=request.user, reason=request.data.get("reason", "")
            )
        except DjangoValidationError as exc:
            return _finance_error(exc)
        return Response(self.get_serializer(item).data)

    @action(detail=True, methods=["post"], parser_classes=[MultiPartParser, FormParser])
    def reverse(self, request, pk=None):
        try:
            item = reverse_treasury_transfer(
                self.get_object(), actor=request.user, reason=request.data.get("reason", ""),
                reversal_kind=request.data.get("reversal_kind", ""),
                reversal_reference=request.data.get("reversal_reference", ""),
                evidence=request.FILES.get("evidence"),
            )
        except DjangoValidationError as exc:
            return _finance_error(exc)
        return Response(self.get_serializer(item).data)

    @action(detail=True, methods=["get"], url_path="reversal-evidence")
    def reversal_evidence(self, request, pk=None):
        return _evidence_response(self.get_object().reversal_evidence)

    @action(detail=True, methods=["get"])
    def evidence(self, request, pk=None):
        return _evidence_response(self.get_object().evidence)


class HistoricalAssessmentFinanceViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = HistoricalAssessmentFinanceSerializer
    queryset = HistoricalAssessmentFinance.objects.select_related(
        "encounter", "collecting_organization", "imported_by"
    )

    def get_permissions(self):
        role = IsFinanceViewer if self.action in {"list", "retrieve"} else IsInternalFinanceOperator
        return [IsAuthenticated(), role()]

    def create(self, request):
        try:
            encounter = ScreeningEncounter.objects.select_related("originating_organization").get(
                pk=request.data.get("encounter")
            )
            collector = None
            collector_id = request.data.get("collecting_organization")
            if collector_id not in (None, ""):
                collector = Organization.objects.get(pk=collector_id)
            item = record_historical_assessment_finance(
                encounter=encounter,
                service_code=request.data.get("service_code", ""),
                assessment_date=request.data.get("assessment_date"),
                payment_state=request.data.get("payment_state", "historical_unknown"),
                amount=request.data.get("amount", "0"),
                amount_paid=request.data.get("amount_paid", "0"),
                collecting_organization=collector,
                payment_method=request.data.get("payment_method", ""),
                payment_reference=request.data.get("payment_reference", ""),
                source_note=request.data.get("source_note", ""),
                idempotency_key=request.data.get("idempotency_key", ""),
                actor=request.user,
            )
        except (ScreeningEncounter.DoesNotExist, Organization.DoesNotExist):
            return Response({"detail": "Encounter or collecting organisation not found."}, status=status.HTTP_404_NOT_FOUND)
        except (DjangoValidationError, ValueError, TypeError) as exc:
            return _finance_error(exc)
        return Response(self.get_serializer(item).data, status=status.HTTP_201_CREATED)


class FinanceServiceCatalogueView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response([{"code": value, "label": label} for value, label in FinanceServiceCode.choices])


class SentinelTreasuryDashboardView(APIView):
    permission_classes = [IsAuthenticated, IsFinanceViewer]

    def get(self, request):
        filter_values = {
            key: (request.query_params.get(key) or "").strip()
            for key in ("date_from", "date_to", "organization", "branch", "service_session", "payment_source", "status")
        }
        date_from = parse_date(filter_values["date_from"])
        date_to = parse_date(filter_values["date_to"])
        summary = sentinel_treasury_summary()
        wallet_ids = eligible_sentinel_treasury_wallets().values_list("id", flat=True)
        receipt_queryset = WalletLedgerEntry.objects.filter(
            wallet_id__in=wallet_ids, entry_type=WalletLedgerEntry.EntryType.TOP_UP
        ).filter(
            Q(bank_transfer_funding_request__status=BankTransferFundingRequest.Status.CREDITED)
            | Q(metadata__provider="paystack")
        )
        if filter_values["payment_source"] == "bank_transfer":
            receipt_queryset = receipt_queryset.filter(
                bank_transfer_funding_request__status=BankTransferFundingRequest.Status.CREDITED
            )
        elif filter_values["payment_source"] == "paystack":
            receipt_queryset = receipt_queryset.filter(metadata__provider="paystack")
        if date_from:
            receipt_queryset = receipt_queryset.filter(created_at__date__gte=date_from)
        if date_to:
            receipt_queryset = receipt_queryset.filter(created_at__date__lte=date_to)
        genuine_receipts = receipt_queryset.aggregate(total=Sum("available_delta"))["total"] or Decimal("0.00")
        pending_queryset = BankTransferFundingRequest.objects.filter(wallet_id__in=wallet_ids).exclude(
            status__in=[BankTransferFundingRequest.Status.CREDITED, BankTransferFundingRequest.Status.REJECTED,
                        BankTransferFundingRequest.Status.EXPIRED, BankTransferFundingRequest.Status.REVERSED]
        )
        if filter_values["payment_source"] == "paystack":
            pending_queryset = pending_queryset.none()
        if date_from:
            pending_queryset = pending_queryset.filter(created_at__date__gte=date_from)
        if date_to:
            pending_queryset = pending_queryset.filter(created_at__date__lte=date_to)
        pending_bank_funding = pending_queryset.aggregate(
            total=Sum("requested_amount")
        )["total"] or Decimal("0.00")
        pending_paystack_queryset = PaymentTransaction.objects.filter(
            wallet_id__in=wallet_ids,
            purpose=PaymentTransaction.Purpose.WALLET_TOP_UP,
            status__in=[
                PaymentTransaction.Status.CREATED,
                PaymentTransaction.Status.INITIALIZED,
                PaymentTransaction.Status.VERIFIED,
            ],
        )
        if filter_values["payment_source"] == "bank_transfer":
            pending_paystack_queryset = pending_paystack_queryset.none()
        if date_from:
            pending_paystack_queryset = pending_paystack_queryset.filter(created_at__date__gte=date_from)
        if date_to:
            pending_paystack_queryset = pending_paystack_queryset.filter(created_at__date__lte=date_to)
        pending_paystack = pending_paystack_queryset.aggregate(
            total=Sum("expected_amount")
        )["total"] or Decimal("0.00")
        pending_funding = pending_bank_funding + pending_paystack
        sponsorship_queryset = EncounterSponsorship.objects.all()
        for parameter, field in (
            ("organization", "encounter__originating_organization_id"),
            ("branch", "encounter__service_branch_id"),
            ("service_session", "encounter__service_session_id"),
            ("status", "status"),
        ):
            value = filter_values[parameter]
            if value and (parameter == "status" or value.isdigit()):
                sponsorship_queryset = sponsorship_queryset.filter(**{field: value})
        if date_from:
            sponsorship_queryset = sponsorship_queryset.filter(created_at__date__gte=date_from)
        if date_to:
            sponsorship_queryset = sponsorship_queryset.filter(created_at__date__lte=date_to)
        sponsorships = {
            status_value: Decimal("0.00")
            for status_value, _label in EncounterSponsorship.Status.choices
        }
        for row in sponsorship_queryset.values("status").annotate(total=Sum("gross_service_value")):
            sponsorships[row["status"]] = row["total"] or Decimal("0.00")
        clinic_payable = EncounterAllocation.objects.filter(
            beneficiary_role=AllocationRule.BeneficiaryRole.CLINIC,
            status__in=[EncounterAllocation.Status.EARNED, EncounterAllocation.Status.SETTLEMENT_PENDING],
        ).aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
        clinic_settled = EncounterAllocation.objects.filter(
            beneficiary_role=AllocationRule.BeneficiaryRole.CLINIC,
            status=EncounterAllocation.Status.SETTLED,
        ).aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
        partner_rows = service_partner_payable_summary()
        partner_outstanding = sum((row["outstanding"] or Decimal("0.00") for row in partner_rows), Decimal("0.00"))
        partner_paid = ServicePartnerSettlementBatch.objects.filter(
            status=ServicePartnerSettlementBatch.Status.PAID
        ).aggregate(
            total=Sum("final_amount")
        )["total"] or Decimal("0.00")
        corrections = WalletLedgerEntry.objects.filter(
            wallet_id__in=wallet_ids,
            entry_type__in=[WalletLedgerEntry.EntryType.REFUND, WalletLedgerEntry.EntryType.REVERSAL,
                            WalletLedgerEntry.EntryType.ADJUSTMENT],
        ).aggregate(total=Sum("available_delta"))["total"] or Decimal("0.00")
        captured = sponsorships.get(EncounterSponsorship.Status.CAPTURED, Decimal("0.00"))
        safeguarded = summary["reserved"] + clinic_payable + partner_outstanding + summary["approved_transfer_commitments"]
        money = lambda value: str(Decimal(value).quantize(Decimal("0.01")))
        return Response({
            "verified_sentinel_cash_received": money(genuine_receipts),
            "pending_unverified_funding": money(pending_funding),
            "available_sentinel_funds": money(summary["available"]),
            "reserved_sentinel_funds": money(summary["reserved"]),
            "sponsorship_commitments": {key: money(value) for key, value in sponsorships.items()},
            "sponsored_services_spent": money(captured),
            "clinic_payables": money(clinic_payable),
            "service_partner_payables": money(partner_outstanding),
            "settled_allocations": money(clinic_settled),
            "settled_service_partner_earnings": money(partner_paid),
            "refunds_reversals_corrections": money(corrections),
            "safeguarded_committed_funds": money(safeguarded),
            "approved_transfer_commitments": money(summary["approved_transfer_commitments"]),
            "transferable_surplus": money(summary["transferable_surplus"]),
            "calculated_at": summary["calculated_at"], "formula": summary["formula"],
            "applied_filters": filter_values,
            "drill_down": {
                "funding": "/api/finance/bank-transfer-funding/", "ledger": "/api/finance/wallet-ledger/",
                "sponsorships": "/api/finance/sponsorships/", "allocations": "/api/finance/financial-records/",
                "service_partner_payables": "/api/finance/internal/service-partner-payables/",
                "transfers": "/api/finance/treasury-transfers/", "corrections": "/api/finance/action-requests/",
            },
        })


from .models import ComplimentaryRequest
from .serializers import ComplimentaryRequestSerializer
from .complimentary import _eligible, request_complimentary, decide_complimentary


class ComplimentaryRequestViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = ComplimentaryRequestSerializer
    queryset = ComplimentaryRequest.objects.select_related("financial_record__encounter").prefetch_related("events")

    def get_permissions(self):
        role = IsFinanceViewer if self.action in {"list", "retrieve"} else (
            IsInternalFinanceApprover if self.action in {"approve", "reject"} else IsInternalFinanceOperator
        )
        return [IsAuthenticated(), role()]

    @action(detail=False, methods=["get"], url_path="eligible-records")
    def eligible_records(self, request):
        candidates = EncounterFinancialRecord.objects.select_related(
            "encounter", "encounter__patient", "encounter__originating_organization",
            "encounter__service_branch", "encounter__service_session", "contract", "pricing_rule",
        ).prefetch_related(
            "allocations", "allocations__beneficiary_organization"
        ).filter(status__in=[
            EncounterFinancialRecord.Status.PRICED,
            EncounterFinancialRecord.Status.AWAITING_PAYMENT,
            EncounterFinancialRecord.Status.EXCEPTION,
        ]).order_by("-created_at")
        eligible = []
        for record in candidates:
            try:
                _eligible(record)
            except DjangoValidationError:
                continue
            eligible.append(record)
        return Response(EncounterFinancialRecordSerializer(eligible, many=True).data)

    def create(self, request):
        from django.shortcuts import get_object_or_404
        record = get_object_or_404(EncounterFinancialRecord, pk=request.data.get("financial_record"))
        try:
            item = request_complimentary(financial_record=record, actor=request.user,
                reason=request.data.get("reason"), idempotency_key=request.data.get("idempotency_key"))
        except DjangoValidationError as exc:
            return _finance_error(exc)
        return Response(self.get_serializer(item).data, status=201)

    def _decide(self, request, action):
        try:
            item = decide_complimentary(self.get_object(), actor=request.user, action=action, reason=request.data.get("reason", ""))
        except DjangoValidationError as exc:
            return _finance_error(exc)
        return Response(self.get_serializer(item).data)

    @action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        return self._decide(request, "approve")

    @action(detail=True, methods=["post"])
    def reject(self, request, pk=None):
        return self._decide(request, "reject")

    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        return self._decide(request, "cancel")
