from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import OuterRef, Q, Subquery
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from common.tenant import get_user_organization
from consents.models import ConsentRecord
from encounters.models import ScreeningEncounter
from ops.models import OpsAuditLog
from reports.permissions import has_internal_ops_authority
from reports.findings_library import DIABETIC_FINDINGS, DIABETIC_FINDINGS_VERSION, findings_catalogue
from users.clinical_authority import exact_clinical_authority
from .models import AssistedClinicGrant, OrganizationBranch
from .staff import CLINIC_ADMIN_ROLES


def _serialize(grant):
    return {
        "id": grant.pk, "clinic": grant.branch.organization.name, "branch": grant.branch.name,
        "grantee": grant.grantee.username, "purpose": grant.purpose, "expires_at": grant.expires_at,
        "revoked_at": grant.revoked_at, "scope": "read",
        "can_draft_reports": grant.can_draft_reports, "can_sign_reports": grant.can_sign_reports,
        "can_deliver_reports": grant.can_deliver_reports,
        "can_refer_patients": grant.can_refer_patients,
    }


def _clinic_branches(user):
    org = get_user_organization(user)
    if not org or org.organization_type != "clinic" or not user.groups.filter(name__in=CLINIC_ADMIN_ROLES).exists():
        raise PermissionDenied("Clinic management authority is required.")
    branches = OrganizationBranch.objects.filter(organization=org, is_active=True)
    access = user.branch_access.filter(branch__organization=org)
    if not access.filter(has_all_branch_access=True).exists():
        branches = branches.filter(pk__in=access.values("branch_id"))
    return branches


def audit_assisted_access(grant, actor, action, *, encounter_id=None, **details):
    OpsAuditLog.objects.create(
        actor=actor, action=f"assisted_clinic_{action}", entity_type="assisted_clinic_grant",
        entity_id=str(grant.pk), metadata={"clinic_id": grant.branch.organization_id, "branch_id": grant.branch_id,
                                          "grantee_id": grant.grantee_id, "encounter_id": encounter_id,
                                          "can_draft_reports": grant.can_draft_reports,
                                          "can_sign_reports": grant.can_sign_reports,
                                          "can_deliver_reports": grant.can_deliver_reports,
                                          "can_refer_patients": grant.can_refer_patients, **details},
    )


class ClinicAssistanceGrantView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        branches = _clinic_branches(request.user)
        grants = AssistedClinicGrant.objects.filter(branch__in=branches).select_related("branch__organization", "grantee")
        return Response({"branches": list(branches.values("id", "name")), "grants": [_serialize(grant) for grant in grants.order_by("-pk")]})

    @transaction.atomic
    def post(self, request):
        branches = _clinic_branches(request.user)
        inputs = serializers.Serializer(data=request.data)
        inputs.fields["branch"] = serializers.IntegerField(min_value=1)
        inputs.fields["grantee"] = serializers.CharField(max_length=150)
        inputs.fields["purpose"] = serializers.CharField(max_length=255)
        inputs.fields["expires_at"] = serializers.DateTimeField()
        inputs.fields["can_draft_reports"] = serializers.BooleanField(default=False)
        inputs.fields["can_sign_reports"] = serializers.BooleanField(default=False)
        inputs.fields["can_deliver_reports"] = serializers.BooleanField(default=False)
        inputs.fields["can_refer_patients"] = serializers.BooleanField(default=False)
        inputs.is_valid(raise_exception=True)
        data = inputs.validated_data
        branch = get_object_or_404(branches.select_for_update(of=("self",)), pk=data["branch"])
        user = get_object_or_404(get_user_model().objects.filter(is_active=True), username=data["grantee"])
        if not has_internal_ops_authority(user) or user.pk == request.user.pk:
            raise ValidationError({"grantee": "Select a named internal Sentinel staff member."})
        if data["can_sign_reports"] and not data["can_draft_reports"]:
            raise ValidationError({"can_sign_reports": "Signing requires an explicit drafting grant as well."})
        if data["can_draft_reports"] and not exact_clinical_authority(user):
            raise ValidationError({"grantee": "Reporting requires a clinician with clinical author authority."})
        if data["can_deliver_reports"] and not exact_clinical_authority(user):
            raise ValidationError({"grantee": "Report delivery requires clinical authority."})
        if data["can_refer_patients"] and not exact_clinical_authority(user):
            raise ValidationError({"grantee": "Onward referrals require clinical authority."})
        if (data["can_sign_reports"] or data["can_refer_patients"]) and not getattr(getattr(user, "clinical_professional_profile", None), "is_verified", False):
            raise ValidationError({"grantee": "Signing and onward referrals require a verified professional profile."})
        if data["expires_at"] <= timezone.now():
            raise ValidationError({"expires_at": "Select a future expiry."})
        if AssistedClinicGrant.objects.filter(
            branch=branch, grantee=user, revoked_at__isnull=True, expires_at__gt=timezone.now(),
        ).exists():
            raise ValidationError({"grantee": "An active grant already exists for this branch and staff member."})
        grant = AssistedClinicGrant.objects.create(
            branch=branch, grantee=user, granted_by=request.user, purpose=data["purpose"], expires_at=data["expires_at"],
            can_draft_reports=data["can_draft_reports"], can_sign_reports=data["can_sign_reports"],
            can_deliver_reports=data["can_deliver_reports"],
            can_refer_patients=data["can_refer_patients"],
        )
        audit_assisted_access(grant, request.user, "granted")
        return Response(_serialize(grant), status=201)

    @transaction.atomic
    def delete(self, request):
        identifier = serializers.IntegerField(min_value=1).run_validation(request.query_params.get("id"))
        grant = get_object_or_404(
            AssistedClinicGrant.objects.select_for_update(), pk=identifier, branch__in=_clinic_branches(request.user),
        )
        if not grant.revoked_at:
            grant.revoked_at = timezone.now()
            grant.revoked_by = request.user
            grant.save(update_fields=["revoked_at", "revoked_by"])
            audit_assisted_access(grant, request.user, "revoked")
        return Response(status=204)


def active_assistance_grants(user):
    if not has_internal_ops_authority(user):
        raise PermissionDenied("Internal Sentinel authority is required.")
    return AssistedClinicGrant.objects.filter(
        grantee=user, branch__is_active=True, branch__organization__is_active=True,
        revoked_at__isnull=True, expires_at__gt=timezone.now(),
    ).select_related("branch__organization", "grantee")


def consented_assessments(grant):
    today = timezone.localdate(timezone=ZoneInfo(grant.branch.organization.timezone_name))
    consent = ConsentRecord.objects.filter(
        patient_id=OuterRef("patient_id"), encounter_id=OuterRef("pk"), consent_type="data_sharing",
        consent_date__lte=today,
    ).order_by("-consent_date", "-pk")
    return ScreeningEncounter.objects.filter(
        service_branch=grant.branch, patient__assigned_clinic_id=grant.branch.organization_id,
        patient__consent_status="completed",
    ).annotate(
        assisted_consent_status=Subquery(consent.values("consent_status")[:1]),
        assisted_consent_expiry=Subquery(consent.values("expiry_date")[:1]),
        assisted_consent_withdrawal=Subquery(consent.values("withdrawal_date")[:1]),
    ).filter(
        Q(assisted_consent_expiry__isnull=True) | Q(assisted_consent_expiry__gte=today),
        assisted_consent_status="granted", assisted_consent_withdrawal__isnull=True,
    ).order_by("-encounter_date", "-pk")


def require_assisted_reporting(user, grant_id, encounter_id, *, action):
    grants = active_assistance_grants(user)
    grant = get_object_or_404(grants.select_for_update(of=("self",)), pk=grant_id)
    encounter = get_object_or_404(consented_assessments(grant).select_related(
        "patient__assigned_clinic", "patient__assigned_branch", "service_branch",
    ), pk=encounter_id)
    authority = exact_clinical_authority(user)
    if action == "refer":
        if not (grant.can_refer_patients and authority and getattr(getattr(user, "clinical_professional_profile", None), "is_verified", False)):
            raise PermissionDenied("An explicit referral grant and verified clinical authority are required.")
        return grant, encounter, authority
    if action == "deliver":
        if not (grant.can_deliver_reports and authority):
            raise PermissionDenied("An explicit delivery grant and clinical authority are required.")
        return grant, encounter, authority
    if action != "read" and not (grant.can_draft_reports and authority):
        raise PermissionDenied("An explicit drafting grant and clinical author authority are required.")
    if action == "sign" and not grant.can_sign_reports:
        raise PermissionDenied("An explicit signing grant is required.")
    return grant, encounter, authority


def assisted_evidence(encounter, grant):
    ownership = (
        (Q(asset_organization_id=grant.branch.organization_id) | Q(asset_organization__isnull=True))
        & (Q(asset_branch_id=grant.branch_id) | Q(asset_branch__isnull=True))
    )
    return (
        encounter.image_uploads.filter(ownership, patient_id=encounter.patient_id, image_type="fundus"),
        encounter.ocular_investigations.filter(ownership),
    )


def require_assisted_evidence(report, grant, updates=None):
    updates = updates or {}
    images, investigations = assisted_evidence(report.encounter, grant)
    for field, queryset in (
        ("selected_fundus_upload_ids", images),
        ("selected_ocular_investigation_ids", investigations),
        ("selected_visual_field_investigation_ids", investigations),
    ):
        selected = set(updates.get(field, getattr(report, field, [])) or [])
        if selected and selected != set(queryset.filter(pk__in=selected).values_list("pk", flat=True)):
            raise PermissionDenied("Selected evidence is outside this assisted branch scope.")


class AssistedEvidenceContentView(APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def get(self, request, grant_id, encounter_id, kind, asset_id):
        from encounters.views import investigation_content_response
        from uploads.asset_views import image_content_response

        grant, encounter, _ = require_assisted_reporting(request.user, grant_id, encounter_id, action="read")
        images, investigations = assisted_evidence(encounter, grant)
        if kind == "fundus":
            response = image_content_response(get_object_or_404(images, pk=asset_id))
        elif kind == "investigations":
            response = investigation_content_response(get_object_or_404(investigations, pk=asset_id))
        else:
            from django.http import Http404
            raise Http404
        audit_assisted_access(grant, request.user, "evidence_viewed", encounter_id=encounter.pk,
                              evidence_kind=kind, evidence_id=asset_id)
        return response


def recorded_fundus_findings(images, encounter):
    from organizations.ai_access import allows_image_openai
    from uploads.models import AIAnalysis

    entries = []
    for image in images.select_related("ai_analysis"):
        try:
            analysis = image.ai_analysis
        except AIAnalysis.DoesNotExist:
            analysis = None
        row = {"id": image.pk, "eye_laterality": image.eye_laterality, "image_type": image.image_type}
        if analysis and analysis.encounter_id == encounter.pk and analysis.patient_id == encounter.patient_id and (
            analysis.provider == "sentinel"
            or analysis.provider in {"openai", "hybrid"} and allows_image_openai(image)
        ):
            row["ai_analysis"] = {
                "provider": analysis.provider, "status": analysis.ai_status,
                "prediction": analysis.prediction, "severity": analysis.severity_label,
                "quality": analysis.image_quality, "message": analysis.message,
                "disclaimer": analysis.disclaimer,
            }
        entries.append(row)
    return entries


class AssistedClinicWorkspaceView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, pk=None, encounter_id=None):
        grants = active_assistance_grants(request.user)
        if pk is None:
            return Response([_serialize(grant) for grant in grants.order_by("branch__name", "pk")])
        return self._read(request, grants, pk, encounter_id)

    @transaction.atomic
    def _read(self, request, grants, pk, encounter_id):
        grant = get_object_or_404(grants.select_for_update(of=("self",)), pk=pk)
        encounters = consented_assessments(grant)
        data = {"grant": _serialize(grant)}
        if encounter_id is None:
            data["encounters"] = list(encounters.values("id", "encounter_id", "encounter_date", "programme", "screening_status")[:50])
            audit_assisted_access(grant, request.user, "workspace_viewed")
        else:
            encounter = get_object_or_404(encounters.select_related("patient"), pk=encounter_id)
            data["encounter"] = {
                "id": encounter.pk, "reference": encounter.encounter_id, "date": encounter.encounter_date,
                "programme": encounter.programme, "status": encounter.screening_status,
                "patient_name": f"{encounter.patient.first_name} {encounter.patient.last_name}".strip(),
                "patient_reference": encounter.patient.patient_id,
                "includes_targeted": encounter.includes_eye_health_screening,
                "includes_ocular": encounter.includes_ocular_diagnostics,
                "includes_diabetic": encounter.includes_diabetic_screening,
                "workflow_route": encounter.workflow_route,
                "patient_id": encounter.patient_id,
                "diabetic_findings_catalogue": findings_catalogue(DIABETIC_FINDINGS_VERSION, DIABETIC_FINDINGS)
                if encounter.includes_diabetic_screening else None,
                "measurements": {
                    "right": {
                        "unaided": encounter.right_unaided_va, "corrected": encounter.right_corrected_pinhole_va,
                        "method": encounter.get_right_va_method_display(), "iop_before": encounter.iop_before_dilation_right,
                        "iop_after": encounter.iop_after_dilation_right,
                    },
                    "left": {
                        "unaided": encounter.left_unaided_va, "corrected": encounter.left_corrected_pinhole_va,
                        "method": encounter.get_left_va_method_display(), "iop_before": encounter.iop_before_dilation_left,
                        "iop_after": encounter.iop_after_dilation_left,
                    },
                },
            }
            if encounter.includes_eye_health_screening or encounter.includes_ocular_diagnostics or encounter.includes_diabetic_screening:
                images, investigations = assisted_evidence(encounter, grant)
                data["encounter"].update(
                    uploads=recorded_fundus_findings(images, encounter),
                    investigations=list(investigations.values(
                        "id", "investigation_type", "laterality", "test_type", "original_filename",
                    )),
                )
            if encounter.includes_ocular_diagnostics:
                from encounters.views import latest_valid_consent
                from organizations.ai_access import allows_ocular_openai

                if allows_ocular_openai(grant.branch.organization_id) and latest_valid_consent(encounter, "ai_clinical_review"):
                    data["encounter"]["ocular_ai_findings"] = list(
                        encounter.ocular_ai_reviews.filter(status="completed")
                        .order_by("-completed_at").values(
                            "supporting_findings", "suggested_urgency", "limitations", "completed_at",
                        )[:5]
                    )
            if grant.can_deliver_reports and exact_clinical_authority(request.user):
                from reports.distribution import financial_clean_pdf_ready
                from reports.patient_redistribution import issued_patient_report_versions

                deliveries = []
                if financial_clean_pdf_ready(encounter):
                    _, versions = issued_patient_report_versions(encounter, "combined")
                    if encounter.includes_ocular_diagnostics:
                        _, ocular_versions = issued_patient_report_versions(encounter, "ocular")
                        versions.update(ocular_versions)
                    deliveries = [
                        {"pathway": kind, "versions": {kind: version.pk}}
                        for kind, version in versions.items() if version.audience_artifacts.get("patient")
                    ]
                    ready = {item["pathway"]: next(iter(item["versions"].values())) for item in deliveries}
                    if encounter.service_package == ScreeningEncounter.ServicePackage.COMBINED and {"diabetic", "targeted"} <= ready.keys():
                        deliveries.append({"pathway": "combined", "versions": {kind: ready[kind] for kind in ("diabetic", "targeted")}})
                data["encounter"]["patient_delivery_options"] = deliveries
            audit_assisted_access(grant, request.user, "encounter_viewed", encounter_id=encounter.pk)
        response = Response(data)
        response["Cache-Control"] = "private, no-store"
        return response
