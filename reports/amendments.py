from django.db.models import Q
from rest_framework.exceptions import PermissionDenied

from audit.models import PatientTimelineEvent
from audit.services import record_patient_event
from .clinical_integrity import verified_profile_credentials
from .permissions import has_internal_ops_authority


def targeted_requires_amendment(report):
    from ops.models import OpsAuditLog

    return (
        report.hospital_released_version_id == report.finalized_version_id
        or report.review_status == report.ReviewStatus.LEGACY
        or not report.finalized_version.audience_artifacts
        or OpsAuditLog.objects.filter(
            Q(entity_type="targeted_report", entity_id=str(report.pk))
            | Q(entity_type="combined_report_bundle", entity_id=str(report.encounter_id)),
            action="clean_report_accessed", metadata__report_version_id=report.finalized_version_id,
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
