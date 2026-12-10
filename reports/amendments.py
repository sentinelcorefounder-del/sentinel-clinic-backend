from django.db.models import Q
from rest_framework.exceptions import APIException, PermissionDenied

from audit.models import PatientTimelineEvent
from audit.services import record_patient_event
from .clinical_integrity import verified_profile_credentials
from .permissions import has_internal_ops_authority


class AmendmentConflict(APIException):
    status_code = 409
    default_detail = "An amendment request already exists for this version."


def amendment_requests(report_kind, report_id, encounter, version_id):
    return PatientTimelineEvent.objects.filter(
        patient_id=encounter.patient_id, event_type=f"{report_kind}_amendment_requested",
        source_type=f"{report_kind}_report", source_id=str(report_id), metadata__version_id=version_id,
    )


def request_formal_amendment(*, report_kind, report_id, encounter, version, actor, reason):
    previous = amendment_requests(report_kind, report_id, encounter, version.pk).first()
    decision = amendment_decision(previous) if previous else None
    terminal = previous and (
        amendment_withdrawal(previous) or (decision and decision.metadata["decision"] == "rejected")
    )
    if previous and not terminal:
        if previous.actor_id != actor.pk or previous.metadata["reason"] != reason:
            raise AmendmentConflict()
        return previous
    key = f"{report_kind}-amendment-request:{report_id}:v{version.pk}"
    return record_patient_event(
        patient=encounter.patient, event_key=f"{key}:after:{previous.pk}" if previous else key,
        category="report", event_type=f"{report_kind}_amendment_requested",
        title=f"{report_kind.title()} report amendment requested",
        source_type=f"{report_kind}_report", source_id=report_id, encounter_id=encounter.encounter_id,
        actor=actor, organization=encounter.patient.assigned_clinic, visibility="clinic_ops",
        metadata={"version_id": version.pk, "version": version.version_number, "reason": reason},
    )


def patient_version_distributed(encounter, pathway, version_id):
    from .models import PatientReportAccess

    return PatientReportAccess.objects.filter(
        encounter=encounter, submitted_at__isnull=False, **{f"versions__{pathway}": version_id},
    ).exists() or PatientTimelineEvent.objects.filter(
        patient_id=encounter.patient_id, source_type="encounter", source_id=str(encounter.pk),
        event_type="patient_report_delivery_confirmed", **{f"metadata__versions__{pathway}": version_id},
    ).exists()


def targeted_requires_amendment(report):
    from ops.models import OpsAuditLog

    return (
        report.hospital_released_version_id == report.finalized_version_id
        or report.review_status == report.ReviewStatus.LEGACY
        or not report.finalized_version.audience_artifacts
        or patient_version_distributed(report.encounter, "targeted", report.finalized_version_id)
        or OpsAuditLog.objects.filter(
            Q(entity_type="targeted_report", entity_id=str(report.pk))
            | Q(entity_type="combined_report_bundle", entity_id=str(report.encounter_id)),
            action="clean_report_accessed", metadata__report_version_id=report.finalized_version_id,
        ).exists()
    )


def structured_requires_amendment(report):
    from ops.models import OpsAuditLog

    issued = report.issued_version
    if not issued:
        return True
    return bool(
        issued.legacy_pdf_unbound or report.hospital_released_at or report.patient_delivered_at
        or patient_version_distributed(report.encounter, "diabetic", issued.pk)
        or OpsAuditLog.objects.filter(action="clean_report_accessed").filter(
            Q(entity_type="diabetic_report", entity_id=str(report.pk), metadata__report_version_id=issued.pk)
            | Q(entity_type="combined_report_bundle", entity_id=str(report.encounter_id), metadata__diabetic_version_id=issued.pk)
        ).exists()
    )


def has_amendment_review_authority(user):
    profile = getattr(user, "clinical_professional_profile", None)
    return bool(
        has_internal_ops_authority(user)
        and user.groups.filter(name="reviewer").exists()
        and profile and profile.is_verified
        and profile.display_name.strip() and profile.professional_role.strip()
        and profile.registration_number.strip()
    )


def can_decide_amendment(user, amendment, original_signer_id):
    return bool(
        has_amendment_review_authority(user)
        and user.pk not in {amendment.actor_id, original_signer_id}
    )


def amendment_decision(amendment):
    return PatientTimelineEvent.objects.filter(event_key=f"report-amendment-decision:{amendment.pk}").first()


def amendment_withdrawal(amendment):
    return PatientTimelineEvent.objects.filter(event_key=f"report-amendment-withdrawn:{amendment.pk}").first()


def withdraw_amendment(*, amendment, actor, reason):
    if amendment.actor_id != actor.pk:
        raise PermissionDenied("Only the requesting clinician can withdraw this amendment.")
    return record_patient_event(
        patient=amendment.patient, event_key=f"report-amendment-withdrawn:{amendment.pk}",
        category="report", event_type="report_amendment_withdrawn",
        title="Formal report amendment withdrawn", source_type=amendment.source_type,
        source_id=amendment.source_id, encounter_id=amendment.encounter_id,
        actor=actor, organization=amendment.organization, visibility="clinic_ops",
        metadata={"request_id": amendment.pk, "version_id": amendment.metadata["version_id"], "reason": reason},
    )


def record_amendment_baseline(amendment, actor, baseline):
    record_patient_event(
        patient=amendment.patient, event_key=f"{amendment.source_type}-amendment-opened:{amendment.pk}",
        category="report", event_type="report_amendment_opened", title="Report amendment draft opened",
        source_type=amendment.source_type, source_id=amendment.source_id, encounter_id=amendment.encounter_id,
        actor=actor, organization=amendment.organization, visibility="clinic_ops",
        metadata={"draft_baseline": baseline},
    )


def restore_amendment_baseline(amendment, report):
    opened = PatientTimelineEvent.objects.filter(event_key=f"{amendment.source_type}-amendment-opened:{amendment.pk}").first()
    if not opened or report.amendment_request_id != amendment.pk:
        raise AmendmentConflict("The active amendment draft baseline is unavailable.")
    baseline = opened.metadata["draft_baseline"]
    for field, value in baseline.items():
        setattr(report, field, value)
    report.amendment_request = None
    report.amendment_candidate = None
    return [*baseline, "amendment_request", "amendment_candidate"]


def record_amendment_decision(*, amendment, reviewer, original_signer_id, decision, reason):
    if not can_decide_amendment(reviewer, amendment, original_signer_id):
        raise PermissionDenied("An independent verified clinical reviewer is required.")
    return record_patient_event(
        patient=amendment.patient, event_key=f"report-amendment-decision:{amendment.pk}",
        category="report", event_type="report_amendment_decided",
        title="Formal report amendment decision recorded", source_type=amendment.source_type,
        source_id=amendment.source_id, encounter_id=amendment.encounter_id,
        actor=reviewer, organization=amendment.organization, visibility="clinic_ops",
        metadata={
            "amendment_request_id": amendment.pk, "version_id": amendment.metadata["version_id"],
            "decision": decision, "reason": reason,
            "reviewer": verified_profile_credentials(reviewer, "reviewer"),
        },
    )
