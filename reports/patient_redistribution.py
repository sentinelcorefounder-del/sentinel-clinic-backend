from django.core.exceptions import ValidationError
from django.db import transaction
from django.shortcuts import get_object_or_404
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from audit.services import record_patient_event
from encounters.models import OcularDiagnosticAssessment, ScreeningEncounter
from .amendments import AmendmentConflict
from .audience_artifacts import read_pdf_artifact
from .distribution import financial_clean_pdf_ready
from .eye_health import require_eye_health_authority
from .models import EyeHealthScreeningReport, StructuredReport


class PatientRedistributionView(APIView):
    """Record an identified patient's confirmed receipt through an approved channel."""

    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request, encounter_id):
        inputs = serializers.Serializer(data=request.data)
        inputs.fields["pathway"] = serializers.ChoiceField(choices=["diabetic", "targeted", "ocular", "combined"])
        inputs.fields["versions"] = serializers.DictField(child=serializers.IntegerField(min_value=1))
        inputs.fields["channel"] = serializers.ChoiceField(choices=["in_person", "approved_secure_channel"])
        inputs.fields["recipient_confirmed"] = serializers.BooleanField()
        inputs.fields["consent_confirmed"] = serializers.BooleanField()
        inputs.is_valid(raise_exception=True)
        data = inputs.validated_data
        encounter = get_object_or_404(ScreeningEncounter.objects.select_related("patient__assigned_clinic", "service_branch"), pk=encounter_id)
        _, clinic, _ = require_eye_health_authority(request.user, encounter)
        if not data["recipient_confirmed"] or not data["consent_confirmed"] or encounter.patient.consent_status != "completed":
            raise PermissionDenied("Patient identity and delivery consent must both be confirmed.")
        if not financial_clean_pdf_ready(encounter):
            raise AmendmentConflict("The report requires existing financial release clearance.")
        pathway = data["pathway"]
        versions = {}
        diabetic = None
        if pathway in {"diabetic", "combined"}:
            diabetic = StructuredReport.objects.select_for_update(of=("self",)).select_related("issued_version").filter(
                encounter=encounter, report_status="issued", issued_version__isnull=False,
            ).first()
            if diabetic:
                versions["diabetic"] = diabetic.issued_version
        if pathway in {"targeted", "combined"}:
            targeted = EyeHealthScreeningReport.objects.select_for_update(of=("self",)).select_related("finalized_version").filter(
                encounter=encounter, status=EyeHealthScreeningReport.Status.FINALIZED, issued_at__isnull=False,
            ).first()
            if targeted and targeted.finalized_version_id:
                versions["targeted"] = targeted.finalized_version
        if pathway == "ocular":
            ocular = OcularDiagnosticAssessment.objects.select_for_update(of=("self",)).select_related("current_version").filter(
                encounter=encounter, report_status="issued",
            ).first()
            if ocular and ocular.current_version_id:
                versions["ocular"] = ocular.current_version

        required = {"diabetic", "targeted"} if pathway == "combined" else {pathway}
        if pathway == "combined" and encounter.service_package != ScreeningEncounter.ServicePackage.COMBINED:
            raise AmendmentConflict("This encounter does not have a combined report bundle.")
        exact_versions = {kind: version.pk for kind, version in versions.items()}
        if versions.keys() != required or exact_versions != data["versions"]:
            raise AmendmentConflict("The issued version changed or a required component is unavailable.")
        try:
            for version in versions.values():
                read_pdf_artifact(version.audience_artifacts["patient"])
        except (KeyError, ValidationError):
            raise AmendmentConflict("The current patient-facing artifacts could not be verified.")

        identifiers = ":".join(f"{kind}-{pk}" for kind, pk in exact_versions.items())
        event = record_patient_event(
            patient=encounter.patient, event_key=f"patient-report-delivery:{encounter.pk}:{pathway}:{identifiers}",
            category="report", event_type="patient_report_delivery_confirmed",
            title="Patient report delivery confirmed", source_type="encounter", source_id=encounter.pk,
            encounter_id=encounter.encounter_id, actor=request.user, organization=clinic, visibility="clinic_ops",
            metadata={
                "pathway": pathway, "versions": exact_versions, "recipient_patient_id": encounter.patient_id,
                "channel": data["channel"], "consent_confirmed": True,
            },
        )
        if event.metadata["channel"] != data["channel"]:
            raise AmendmentConflict("Delivery is already recorded for these issued versions.")
        if diabetic and (diabetic.patient_delivery_required or diabetic.patient_delivered_at != event.occurred_at):
            diabetic.patient_delivery_required = False
            diabetic.patient_delivered_at = event.occurred_at
            diabetic.save(update_fields=["patient_delivery_required", "patient_delivered_at", "updated_at"])
        return Response({"delivery_id": event.pk, "versions": exact_versions})
