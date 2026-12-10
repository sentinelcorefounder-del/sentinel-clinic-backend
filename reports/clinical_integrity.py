import hashlib
import json

from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils import timezone
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError

from uploads.storage import get_private_clinical_storage
from users.clinical_authority import (
    exact_clinical_authority,
    normalized_professional_credentials,
)

from .audience_artifacts import read_pdf_artifact, store_pdf_artifacts
from .findings_library import DIABETIC_FINDINGS, DIABETIC_FINDINGS_VERSION, eye_findings_lines
from .models import (
    ReportClinicalResponsibility,
    ReportStatusEvent,
    StructuredReport,
    StructuredReportVersion,
)


CLINICAL_FIELDS = (
    "review_date", "left_unaided_va", "left_corrected_va", "left_dr_grade",
    "left_maculopathy_grade", "right_unaided_va", "right_corrected_va",
    "right_dr_grade", "right_maculopathy_grade", "ungradable",
    "urgency_outcome", "recommendation", "next_followup_interval",
    "recall_months", "recall_due_date", "recall_status", "recall_note",
    "generated_clinical_summary", "final_clinical_summary",
    "clinical_summary_overridden", "report_layout", "selected_fundus_upload_ids",
    "selected_ocular_investigation_ids", "attachment_captions", "notes", "structured_findings",
)
EDITABLE_STATUSES = {"draft", "under_review", "returned_to_clinic", "ops_rejected"}


class StaleReportError(APIException):
    status_code = 409
    default_detail = "This report changed after it was loaded. Reload and review the latest version."
    default_code = "stale_report"


def _roles(user):
    return set(user.groups.values_list("name", flat=True))


def _strict_branch_access(user, branch):
    if not branch:
        return False
    return user.branch_access.filter(
        branch__organization_id=branch.organization_id,
    ).filter(
        models.Q(branch=branch) | models.Q(has_all_branch_access=True)
    ).exists()


def clinical_authority(user, report, *, assistance=None):
    if not user or not user.is_authenticated:
        raise PermissionDenied("Exact retinal clinical authority is required.")
    authority = exact_clinical_authority(user)
    if not authority:
        raise PermissionDenied("Exact optometrist or qualified retinal-reviewer authority is required.")
    clinic = report.patient.assigned_clinic
    branch = report.encounter.service_branch or report.patient.assigned_branch
    if assistance:
        grant, encounter, _ = assistance
        if (report.encounter_id != encounter.pk or report.patient_id != encounter.patient_id
                or not branch or branch.pk != grant.branch_id or not clinic or clinic.pk != grant.branch.organization_id):
            raise PermissionDenied("The report is outside the assisted encounter scope.")
        return authority, clinic, branch
    organization = getattr(getattr(user, "organization_link", None), "organization", None)
    if not clinic or not organization or organization.pk != clinic.pk:
        raise PermissionDenied("The clinician is outside the performing clinic.")
    if not _strict_branch_access(user, branch):
        raise PermissionDenied("The clinician does not have access to the encounter branch.")
    return authority, clinic, branch


def ops_report_authority(user):
    if not user or not user.is_authenticated:
        raise PermissionDenied("Exact internal report-review authority is required.")
    internal = bool(getattr(getattr(user, "security_profile", None), "is_internal_sentinel_staff", False))
    roles = _roles(user)
    authority = "ops_admin" if "ops_admin" in roles else "sentinel_ops" if "sentinel_ops" in roles else ""
    if not internal or not authority:
        raise PermissionDenied("Exact internal Sentinel report-review authority is required.")
    return authority


def _text(value):
    return (value or "").strip()


def accept_responsibility(*, user, report, clinician_name, professional_role, registration_number, reason="", assistance=None):
    authority, clinic, branch = clinical_authority(user, report, assistance=assistance)
    if assistance:
        profile = verified_profile_credentials(user, authority)
        clinician_name, professional_role, registration_number = (
            profile["signature_name"], profile["professional_role"], profile["registration_number"],
        )
    credentials = normalized_professional_credentials(
        clinician_name=clinician_name,
        professional_role=professional_role,
        registration_number=registration_number,
        fallback_name=user.get_full_name(),
    )
    reason = _text(reason)
    if not credentials:
        raise ValidationError("Clinician name, professional role and registration number are required.")
    clinician_name, professional_role, registration_number = credentials
    responsibility = ReportClinicalResponsibility.objects.select_for_update().filter(report=report).first()
    if responsibility and responsibility.current_clinician_id == user.pk:
        return responsibility, authority, False
    if responsibility and not reason:
        raise ValidationError("A professional takeover reason is required.")
    now = timezone.now()
    if responsibility:
        responsibility.previous_clinician = responsibility.current_clinician
        responsibility.current_clinician = user
        responsibility.accepted_by = user
        responsibility.accepted_at = now
        responsibility.authority_used = authority
        responsibility.clinician_name = clinician_name
        responsibility.professional_role = professional_role
        responsibility.registration_number = registration_number
        responsibility.takeover_reason = reason
        responsibility.save()
        responsibility_changed = True
    else:
        responsibility = ReportClinicalResponsibility.objects.create(
            report=report, current_clinician=user, original_clinician=user,
            accepted_by=user, accepted_at=now, authority_used=authority,
            clinician_name=clinician_name, professional_role=professional_role,
            registration_number=registration_number, clinic=clinic, branch=branch,
        )
        responsibility_changed = True
    return responsibility, authority, responsibility_changed


def require_responsible_clinician(user, report, *, lock=True, assistance=None):
    authority, clinic, branch = clinical_authority(user, report, assistance=assistance)
    responsibilities = ReportClinicalResponsibility.objects.filter(report=report)
    if lock:
        responsibilities = responsibilities.select_for_update()
    responsibility = responsibilities.first()
    if not responsibility or responsibility.current_clinician_id != user.pk:
        raise PermissionDenied("Explicit clinical responsibility acceptance is required.")
    if responsibility.clinic_id != clinic.pk or responsibility.branch_id != branch.pk:
        raise PermissionDenied("The recorded clinical responsibility is outside the current clinic or branch.")
    return responsibility, authority



def verified_profile_credentials(user, authority):
    profile = getattr(user, "clinical_professional_profile", None)
    if not profile or not profile.is_verified:
        raise ValidationError("A verified clinical professional profile is required for sign-off.")
    display_name = _text(profile.display_name)
    professional_role = _text(profile.professional_role)
    registration_number = _text(profile.registration_number)
    if not display_name or not professional_role or not registration_number:
        raise ValidationError("The verified professional profile is incomplete.")
    return {
        "user_id": user.pk,
        "display_name": display_name,
        "professional_role": professional_role,
        "registration_number": registration_number,
        "registration_body": _text(profile.registration_body),
        "qualifications": _text(profile.qualifications),
        "signature_name": _text(profile.signature_name) or display_name,
        "authority_used": authority,
    }


def sync_responsibility_to_verified_profile(responsibility, *, user, authority):
    profile = verified_profile_credentials(user, authority)
    changed = []
    mapping = {
        "clinician_name": profile["display_name"],
        "professional_role": profile["professional_role"],
        "registration_number": profile["registration_number"],
    }
    for field, value in mapping.items():
        if getattr(responsibility, field) != value:
            setattr(responsibility, field, value)
            changed.append(field)
    if changed:
        responsibility.save(update_fields=changed + ["updated_at"])
    return profile

def responsibility_snapshot(responsibility):
    if not responsibility:
        return {"historical_author": "unknown"}
    return {
        "user_id": responsibility.current_clinician_id,
        "original_user_id": responsibility.original_clinician_id,
        "name": responsibility.clinician_name,
        "role": responsibility.professional_role,
        "registration_number": responsibility.registration_number,
        "authority_used": responsibility.authority_used,
        "clinic_id": responsibility.clinic_id,
        "clinic_name": responsibility.clinic.name,
        "branch_id": responsibility.branch_id,
        "branch_name": responsibility.branch.name,
        "accepted_at": responsibility.accepted_at.isoformat(),
    }


def clinical_snapshot(report):
    data = {}
    for field in CLINICAL_FIELDS:
        value = getattr(report, field)
        if field == "structured_findings" and not value:
            continue
        data[field] = value.isoformat() if hasattr(value, "isoformat") else value
    if report.structured_findings:
        data["findings_catalogue_version"] = DIABETIC_FINDINGS_VERSION
        data["structured_findings_lines"] = list(eye_findings_lines(report.structured_findings, DIABETIC_FINDINGS))
    return data


def snapshot_checksum(snapshot):
    encoded = json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def structured_preview_evidence(report, user):
    return [
        user.pk, report.lock_version, report.encounter.updated_at.isoformat(),
        report.patient.updated_at.isoformat(), snapshot_checksum(clinical_snapshot(report)),
    ]


def structured_preview_key(report, assistance):
    return f"assisted-diabetic-preview:{assistance[0].pk}:{report.pk}" if assistance else f"structured_preview:{report.pk}"


def require_structured_preview(request, report, assistance=None):
    if request.session.get(structured_preview_key(report, assistance)) != structured_preview_evidence(report, request.user):
        raise ValidationError({"detail": "Save and preview the current diabetic report before signing."})


def latest_version(report):
    return report.versions.order_by("-version_number").first()


def create_version_if_changed(*, report, editor, responsibility, purpose, correction_note="", assistance=None):
    snapshot = clinical_snapshot(report)
    checksum = snapshot_checksum(snapshot)
    previous = latest_version(report)
    attribution = responsibility_snapshot(responsibility)
    if assistance:
        attribution["assisted_grant_id"] = assistance[0].pk
    if previous and previous.checksum_sha256 == checksum and (not assistance or previous.responsibility_snapshot == attribution):
        return previous, False
    version = StructuredReportVersion.objects.create(
        report=report,
        version_number=(previous.version_number + 1 if previous else 1),
        clinical_snapshot=snapshot,
        checksum_sha256=checksum,
        editor=editor,
        responsibility_snapshot=attribution,
        purpose=purpose,
        correction_note=_text(correction_note),
        source_version=previous,
    )
    return version, True


def expected_version(data):
    raw = data.get("expected_version")
    try:
        return int(raw)
    except (TypeError, ValueError):
        raise ValidationError("expected_version is required.")


def assert_expected(report, expected):
    if report.lock_version != expected:
        raise StaleReportError()


def event_once(*, report, event_type, actor, from_status, to_status, source_version=None,
               target_version=None, authority_used="", note="", correction_note="",
               idempotency_key=""):
    if idempotency_key:
        existing = ReportStatusEvent.objects.filter(
            report=report, idempotency_key=idempotency_key
        ).first()
        if existing:
            return existing, False
    event = ReportStatusEvent.objects.create(
        report=report, event_type=event_type, actor=actor,
        from_status=from_status, to_status=to_status,
        source_version=source_version, target_version=target_version,
        authority_used=authority_used, note=note,
        correction_note=correction_note, idempotency_key=idempotency_key,
    )
    return event, True


def bind_issued_pdf(report, version, request=None):
    from .pdf_renderer import ReportPDFRenderer

    if version.pdf_object_key:
        return False
    documents = {
        audience: ReportPDFRenderer(report=report, request=request, report_format=audience).build()
        for audience in ("patient", "clinician", "hospital", "ops")
    }
    path = f"clinical-documents/retinal-reports/{report.report_id}/v{version.version_number}"
    try:
        artifacts = store_pdf_artifacts(path, documents)
    except DjangoValidationError as exc:
        raise ValidationError(exc.messages) from exc
    clinician = artifacts["clinician"]
    fields = {
        "audience_artifacts": artifacts,
        "pdf_object_key": clinician["key"],
        "pdf_checksum_sha256": clinician["sha256"],
        "pdf_size": clinician["size"],
        "pdf_generated_at": timezone.now(),
    }
    for name, value in fields.items():
        setattr(version, name, value)
    try:
        StructuredReportVersion.objects.filter(pk=version.pk).update(**fields)
    except Exception:
        delete_bound_pdf(version)
        raise
    return True


def issued_structured_pdf(version, audience):
    artifact = version.audience_artifacts.get(audience)
    if artifact:
        return read_pdf_artifact(artifact)
    if audience != "patient" and version.pdf_object_key and version.pdf_checksum_sha256:
        return read_pdf_artifact({"key": version.pdf_object_key, "sha256": version.pdf_checksum_sha256})
    raise DjangoValidationError("This signed version has no stored PDF for the selected audience.")


def delete_bound_pdf(version):
    if version:
        for artifact in version.audience_artifacts.values():
            try:
                get_private_clinical_storage().delete(artifact["key"])
            except OSError:
                pass


# Imported late to keep the role helper compact and avoid a broad branch-service change.
from django.db import models  # noqa: E402
