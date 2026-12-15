from .models import OrganizationProfile


def allows_external_openai(organization_id):
    return organization_id is not None and OrganizationProfile.objects.filter(
        organization_id=organization_id,
        organization__organization_type="clinic",
        organization__is_active=True,
        ai_enabled=True,
    ).exists()


def allows_image_openai(image_upload):
    clinic_id = image_upload.encounter.patient.assigned_clinic_id
    return (
        image_upload.asset_organization_id in (None, clinic_id)
        and allows_external_openai(clinic_id)
    )
