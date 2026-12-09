from django.db.models import Q

from common.tenant import get_user_organization
from encounters.models import OcularDiagnosticAssessment
from organizations.services.branches import accessible_branch_ids

from .models import EyeHealthScreeningReport
from .permissions import has_internal_ops_authority


def portfolio_register_rows(user, *, search, status):
    if status == "historical":
        return []
    organization = get_user_organization(user)
    internal = has_internal_ops_authority(user)
    if not internal and (not organization or organization.organization_type != "clinic"):
        return []

    def scope(queryset):
        queryset = queryset.select_related("encounter__patient__master_patient")
        if not internal:
            queryset = queryset.filter(encounter__patient__assigned_clinic=organization)
            branch_ids = accessible_branch_ids(user, organization)
            if branch_ids is not None:
                queryset = queryset.filter(
                    Q(encounter__service_branch_id__in=branch_ids)
                    | Q(encounter__service_branch__isnull=True, encounter__patient__assigned_branch_id__in=branch_ids)
                )
        if search:
            queryset = queryset.filter(
                Q(encounter__encounter_id__icontains=search)
                | Q(encounter__patient__patient_id__icontains=search)
                | Q(encounter__patient__master_patient__sentinel_patient_id__icontains=search)
                | Q(encounter__patient__first_name__icontains=search)
                | Q(encounter__patient__last_name__icontains=search)
            )
        return queryset

    rows = []
    for kind, queryset in (
        ("targeted", EyeHealthScreeningReport.objects.all()),
        ("ocular", OcularDiagnosticAssessment.objects.filter(
            ~Q(
                presenting_complaint="", ocular_history="", anterior_eye_findings="", fundus_findings="",
                visual_field_summary="", tonometry_summary="", impression="", management_plan="",
                management_outcome="", selected_fundus_upload_ids=[], selected_ocular_investigation_ids=[],
            ),
        )),
    ):
        for report in scope(queryset):
            encounter = report.encounter
            patient = encounter.patient
            report_status = report.report_status if kind == "ocular" else (
                report.review_status if report.review_status in {"awaiting_ops", "returned_to_clinic"} else report.status
            )
            if status and status != "all" and status != report_status:
                continue
            rows.append({
                "id": report.pk,
                "report_type": kind,
                "report_id": f"{encounter.encounter_id} / {kind}",
                "report_status": report_status,
                "patient": patient.pk,
                "patient_id": patient.patient_id,
                "patient_name": f"{patient.first_name} {patient.last_name}".strip(),
                "sentinel_patient_id": patient.master_patient.sentinel_patient_id if patient.master_patient else None,
                "encounter": encounter.pk,
                "encounter_reference": encounter.encounter_id,
                "programme": encounter.programme,
                "updated_at": report.updated_at.isoformat(),
                "ops_review_note": report.ops_review_note,
            })
    return rows
