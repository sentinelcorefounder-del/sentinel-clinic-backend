from copy import copy

from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .amendments import (
    AmendmentConflict, amendment_decision, amendment_requests, amendment_withdrawal,
    record_amendment_baseline, request_formal_amendment, restore_amendment_baseline,
    structured_requires_amendment, withdraw_amendment,
)
from .clinical_integrity import (
    CLINICAL_FIELDS, assert_expected, bind_issued_pdf, clinical_snapshot, delete_bound_pdf,
    latest_version, require_responsible_clinician, require_structured_preview, responsibility_snapshot,
    snapshot_checksum, verified_profile_credentials,
)
from .models import StructuredReport, StructuredReportVersion
from .serializers import StructuredReportSerializer


class StructuredAmendmentView(APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request, pk):
        inputs = serializers.Serializer(data=request.data)
        inputs.fields["action"] = serializers.ChoiceField(choices=["request", "open", "withdraw", "sign"])
        inputs.fields["expected_version"] = serializers.IntegerField(min_value=0)
        inputs.fields["amendment_request_id"] = serializers.IntegerField(min_value=1, required=False)
        inputs.fields["reason"] = serializers.CharField(max_length=1000, required=False)
        inputs.fields["signoff_confirmed"] = serializers.BooleanField(default=False)
        inputs.is_valid(raise_exception=True)
        data = inputs.validated_data
        report = get_object_or_404(
            StructuredReport.objects.select_for_update(of=("self",)).select_related("issued_version", "encounter", "patient"),
            pk=pk,
        )
        responsibility, authority = require_responsible_clinician(request.user, report)
        assert_expected(report, data["expected_version"])
        issued = report.issued_version
        if not issued or report.report_status != "issued":
            raise AmendmentConflict("This amendment requires a current issued report version.")
        requests = amendment_requests("diabetic", report.pk, report.encounter, issued.pk)
        action = data["action"]
        reason = data.get("reason")
        if action == "request":
            if not reason:
                raise serializers.ValidationError({"reason": "Provide the clinical amendment reason."})
            if not structured_requires_amendment(report):
                raise AmendmentConflict("Use the ordinary correction workflow for an unaccessed clinic-direct report.")
            amendment = request_formal_amendment(
                report_kind="diabetic", report_id=report.pk, encounter=report.encounter,
                version=issued, actor=request.user, reason=reason,
            )
            return Response({"amendment_request_id": amendment.pk}, status=202)

        if action == "open":
            amendment = requests.first()
            decision = amendment_decision(amendment) if amendment else None
            if not decision or decision.metadata["decision"] != "approved" or amendment_withdrawal(amendment):
                raise AmendmentConflict("An approved amendment for this issued version is required.")
            if not issued.audience_artifacts:
                raise AmendmentConflict("The original signed artifacts must be bound before an amendment can open.")
            if not report.amendment_request_id:
                baseline = {field: value for field, value in clinical_snapshot(report).items() if field in CLINICAL_FIELDS}
                baseline.setdefault("structured_findings", {})
                record_amendment_baseline(amendment, request.user, baseline)
                report.amendment_request = amendment
                report.lock_version += 1
                report.save(update_fields=["amendment_request", "lock_version", "updated_at"])
        elif action == "withdraw":
            if not reason or not data.get("amendment_request_id"):
                raise serializers.ValidationError({"detail": "A withdrawal reason and amendment request ID are required."})
            amendment = get_object_or_404(requests, pk=data["amendment_request_id"])
            decision = amendment_decision(amendment)
            if decision and decision.metadata["decision"] == "rejected":
                raise AmendmentConflict("This amendment was rejected.")
            event = withdraw_amendment(amendment=amendment, actor=request.user, reason=reason)
            if event.metadata["reason"] != reason:
                raise AmendmentConflict("A different withdrawal is already recorded.")
            if report.amendment_request_id == amendment.pk:
                fields = restore_amendment_baseline(amendment, report)
                report.lock_version += 1
                report.save(update_fields=[*fields, "lock_version", "updated_at"])
                report.refresh_from_db()
        else:
            if not report.amendment_request_id or report.amendment_candidate_id:
                raise AmendmentConflict("An editable approved amendment is required.")
            if not data["signoff_confirmed"] or report.patient.consent_status != "completed":
                raise PermissionDenied("Explicit sign-off and completed patient consent are required.")
            require_structured_preview(request, report)
            self.sign_candidate(report, responsibility, authority, request)
        return Response(StructuredReportSerializer(report, context={"request": request}).data)

    def sign_candidate(self, report, responsibility, authority, request):
        profile = verified_profile_credentials(request.user, authority)
        snapshot = clinical_snapshot(report)
        issued = report.issued_version
        if all(snapshot.get(key) == issued.clinical_snapshot.get(key) for key in set(snapshot) | (set(issued.clinical_snapshot) & set(CLINICAL_FIELDS))):
            raise serializers.ValidationError({"detail": "Save a clinical change before signing an amendment."})
        signed_at = timezone.now()
        snapshot.update(
            source_version_id=issued.pk, amendment_request_id=report.amendment_request_id,
            signed_at=signed_at.isoformat(), amendment_signer=profile,
        )
        latest = latest_version(report)
        candidate = StructuredReportVersion.objects.create(
            report=report, version_number=latest.version_number + 1,
            clinical_snapshot=snapshot, checksum_sha256=snapshot_checksum(snapshot),
            editor=request.user, responsibility_snapshot=responsibility_snapshot(responsibility),
            purpose="returned_correction", correction_note=report.amendment_request.metadata["reason"],
            source_version=issued,
        )
        rendering = copy(report)
        rendering.issued_version = candidate
        rendering.signed_by = request.user
        rendering.signed_at = signed_at
        rendering.signer_name = profile["signature_name"]
        rendering.signer_role = profile["professional_role"]
        rendering.signer_registration_number = profile["registration_number"]
        try:
            bind_issued_pdf(rendering, candidate, request)
            report.amendment_candidate = candidate
            report.lock_version += 1
            report.save(update_fields=["amendment_candidate", "lock_version", "updated_at"])
        except Exception:
            if candidate.pdf_object_key:
                delete_bound_pdf(candidate)
            raise
