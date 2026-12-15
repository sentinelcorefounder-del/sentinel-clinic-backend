from .models import OrganizationProfile


FUNDUS_OPENAI_CLINICS = frozenset({
    "CLI-001-REFLEX", "Clinic-005", "CLN-002", "CLN-003", "CLN-03",
    "CLN_OO4", "CLN OO9", "ct78", "SNT-CLINIC",
})
OCULAR_OPENAI_CLINICS = frozenset({"CLI-001-REFLEX", "CLN-03", "SNT-CLINIC"})


def _allows_external_openai(organization_id, approved_clinics):
    return organization_id is not None and OrganizationProfile.objects.filter(
        organization_id=organization_id,
        organization__organization_type="clinic",
        organization__is_active=True,
        organization__clinic_id__in=approved_clinics,
        ai_enabled=True,
    ).exists()


def allows_ocular_openai(organization_id):
    return _allows_external_openai(organization_id, OCULAR_OPENAI_CLINICS)


def allows_image_openai(image_upload):
    clinic_id = image_upload.encounter.patient.assigned_clinic_id
    return (
        image_upload.asset_organization_id in (None, clinic_id)
        and _allows_external_openai(clinic_id, FUNDUS_OPENAI_CLINICS)
    )
