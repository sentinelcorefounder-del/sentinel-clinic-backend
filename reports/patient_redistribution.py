from django.core.exceptions import ValidationError
from django.db import transaction
from django.shortcuts import get_object_or_404
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from audit.models import PatientTimelineEvent
from audit.services import record_patient_event
from encounters.models import OcularDiagnosticAssessment, ScreeningEncounter
from .amendments import AmendmentConflict
from .audience_artifacts import read_pdf_artifact
from .distribution import financial_clean_pdf_ready
from .eye_health import require_eye_health_authority
from .models import EyeHealthScreeningReport, StructuredReport


def track_patient_correction(*, encounter, pathway, previous_version, replacement_version, actor, clinic):
    events = PatientTimelineEvent.objects.filter(
        patient=encounter.patient, source_type="encounter", source_id=str(encounter.pk),
    )
    receipts = events.filter(event_type="patient_report_delivery_confirmed", **{
        f"metadata__versions__{pathway}": previous_version,
    })
    prior_corrections = events.filter(
        event_type="patient_report_correction_pending", metadata__component=pathway,
        metadata__replacement_version=previous_version,
    )
    delivery_paths = {event.metadata["pathway"] for event in receipts}
    delivery_paths.update(event.metadata["pathway"] for event in prior_corrections)
    pending_by_path = {}
    for delivery_path in sorted(delivery_paths):
        pending_by_path[delivery_path] = record_patient_event(
            patient=encounter.patient,
            event_key=f"patient-correction:{encounter.pk}:{delivery_path}:{pathway}:{replacement_version}",
            category="report", event_type="patient_report_correction_pending",
            title="Patient correction notification and redistribution required",
            source_type="encounter", source_id=encounter.pk, encounter_id=encounter.encounter_id,
            actor=actor, organization=clinic, visibility="clinic_ops",
            metadata={
                "pathway": delivery_path, "component": pathway, "recipient_patient_id": encounter.patient_id,
                "previous_version": previous_version, "replacement_version": replacement_version,
            },
        )
    for previous in prior_corrections:
        if not events.filter(event_key=f"patient-correction-redistributed:{previous.pk}").exists():
            record_patient_event(
                patient=encounter.patient, event_key=f"patient-correction-superseded:{previous.pk}",
                category="report", event_type="patient_report_correction_superseded",
                title="Pending correction replaced by a newer authorised version",
                source_type="encounter", source_id=encounter.pk, encounter_id=encounter.encounter_id,
                actor=actor, organization=clinic, visibility="clinic_ops", metadata={
                    "pending_event_id": previous.pk,
                    "replacement_pending_event_id": pending_by_path[previous.metadata["pathway"]].pk,
                },
            )


def issued_patient_report_versions(encounter, pathway, *, lock=False):
    def records(model, version_field):
        queryset = model.objects.select_related(version_field)
        return queryset.select_for_update(of=("self",)) if lock else queryset

    versions = {}
    diabetic = None
    if pathway in {"diabetic", "combined"}:
        diabetic = records(StructuredReport, "issued_version").filter(
            encounter=encounter, report_status="issued", issued_version__isnull=False,
        ).first()
        if diabetic:
            versions["diabetic"] = diabetic.issued_version
    if pathway in {"targeted", "combined"}:
        targeted = records(EyeHealthScreeningReport, "finalized_version").filter(
            encounter=encounter, status=EyeHealthScreeningReport.Status.FINALIZED, issued_at__isnull=False,
        ).first()
        if targeted and targeted.finalized_version_id:
            versions["targeted"] = targeted.finalized_version
    if pathway == "ocular":
        ocular = records(OcularDiagnosticAssessment, "current_version").filter(
            encounter=encounter, report_status="issued",
        ).first()
        if ocular and ocular.current_version_id:
            versions["ocular"] = ocular.current_version

    return diabetic, versions


def patient_report_artifacts(encounter, pathway, expected_versions):
    if not financial_clean_pdf_ready(encounter):
        raise AmendmentConflict("The report requires existing financial release clearance.")
    diabetic, versions = issued_patient_report_versions(encounter, pathway, lock=True)
    required = {"diabetic", "targeted"} if pathway == "combined" else {pathway}
    if pathway == "combined" and encounter.service_package != ScreeningEncounter.ServicePackage.COMBINED:
        raise AmendmentConflict("This encounter does not have a combined report bundle.")
    exact_versions = {kind: version.pk for kind, version in versions.items()}
    if versions.keys() != required or exact_versions != expected_versions:
        raise AmendmentConflict("The issued version changed or a required component is unavailable.")
    try:
        artifacts = [read_pdf_artifact(version.audience_artifacts["patient"]) for version in versions.values()]
    except (KeyError, ValidationError):
        raise AmendmentConflict("The current patient-facing artifacts could not be verified.")
    return diabetic, artifacts


def record_patient_receipt(encounter, pathway, exact_versions, channel, actor, clinic, diabetic):
    identifiers = ":".join(f"{kind}-{pk}" for kind, pk in sorted(exact_versions.items()))
    event = record_patient_event(
        patient=encounter.patient, event_key=f"patient-report-delivery:{encounter.pk}:{pathway}:{identifiers}",
        category="report", event_type="patient_report_delivery_confirmed",
        title="Patient report delivery confirmed", source_type="encounter", source_id=encounter.pk,
        encounter_id=encounter.encounter_id, actor=actor, organization=clinic, visibility="clinic_ops",
        metadata={
            "pathway": pathway, "versions": exact_versions, "recipient_patient_id": encounter.patient_id,
            "channel": channel, "consent_confirmed": True,
        },
    )
    if event.metadata["channel"] != channel:
        return event
    for component, version_id in exact_versions.items():
        pending = PatientTimelineEvent.objects.filter(
            patient=encounter.patient, event_type="patient_report_correction_pending",
            event_key=f"patient-correction:{encounter.pk}:{pathway}:{component}:{version_id}",
        ).first()
        if pending:
            record_patient_event(
                patient=encounter.patient, event_key=f"patient-correction-redistributed:{pending.pk}",
                category="report", event_type="patient_report_correction_redistributed",
                title="Corrected report receipt confirmed", source_type="encounter", source_id=encounter.pk,
                encounter_id=encounter.encounter_id, actor=actor, organization=clinic,
                visibility="clinic_ops", metadata={"pending_event_id": pending.pk, "delivery_id": event.pk},
            )
    if diabetic and (diabetic.patient_delivery_required or diabetic.patient_delivered_at != event.occurred_at):
        diabetic.patient_delivery_required = False
        diabetic.patient_delivered_at = event.occurred_at
        diabetic.save(update_fields=["patient_delivery_required", "patient_delivered_at", "updated_at"])
    return event


class PatientRedistributionView(APIView):
    """Record an identified patient's confirmed receipt through an approved channel."""

    permission_classes = [IsAuthenticated]

    def get(self, request, encounter_id):
        encounter = get_object_or_404(ScreeningEncounter.objects.select_related(
            "patient__assigned_clinic", "service_branch",
        ), pk=encounter_id)
        require_eye_health_authority(request.user, encounter)
        events = PatientTimelineEvent.objects.filter(
            patient=encounter.patient, source_type="encounter", source_id=str(encounter.pk),
        )
        completed = {
            item["pending_event_id"] for item in events.filter(event_type__in=(
                "patient_report_correction_redistributed", "patient_report_correction_superseded",
            )).values_list("metadata", flat=True)
        }
        pending = events.filter(
            event_type="patient_report_correction_pending", metadata__pathway=request.query_params.get("pathway", ""),
        ).exclude(pk__in=completed)
        return Response({"pending": [{
            "component": event.metadata["component"],
            "replacement_version": event.metadata["replacement_version"],
            "recorded_at": event.occurred_at,
        } for event in pending]})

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
        pathway = data["pathway"]
        diabetic, _ = patient_report_artifacts(encounter, pathway, data["versions"])
        event = record_patient_receipt(
            encounter, pathway, data["versions"], data["channel"], request.user, clinic, diabetic,
        )
        if event.metadata["channel"] != data["channel"]:
            raise AmendmentConflict("Delivery is already recorded for these issued versions.")
        return Response({"delivery_id": event.pk, "versions": data["versions"]})
