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
from .models import AssistedClinicGrant, OrganizationBranch
from .staff import CLINIC_ADMIN_ROLES


def _serialize(grant):
    return {
        "id": grant.pk, "clinic": grant.branch.organization.name, "branch": grant.branch.name,
        "grantee": grant.grantee.username, "purpose": grant.purpose, "expires_at": grant.expires_at,
        "revoked_at": grant.revoked_at, "scope": "read",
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


def _audit(grant, actor, action, *, encounter_id=None):
    OpsAuditLog.objects.create(
        actor=actor, action=f"assisted_clinic_{action}", entity_type="assisted_clinic_grant",
        entity_id=str(grant.pk), metadata={"clinic_id": grant.branch.organization_id, "branch_id": grant.branch_id,
                                          "grantee_id": grant.grantee_id, "scope": "read", "encounter_id": encounter_id},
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
        inputs.is_valid(raise_exception=True)
        data = inputs.validated_data
        branch = get_object_or_404(branches.select_for_update(of=("self",)), pk=data["branch"])
        user = get_object_or_404(get_user_model().objects.filter(is_active=True), username=data["grantee"])
        if not has_internal_ops_authority(user) or user.pk == request.user.pk:
            raise ValidationError({"grantee": "Select a named internal Sentinel staff member."})
        if data["expires_at"] <= timezone.now():
            raise ValidationError({"expires_at": "Select a future expiry."})
        if AssistedClinicGrant.objects.filter(
            branch=branch, grantee=user, revoked_at__isnull=True, expires_at__gt=timezone.now(),
        ).exists():
            raise ValidationError({"grantee": "An active grant already exists for this branch and staff member."})
        grant = AssistedClinicGrant.objects.create(
            branch=branch, grantee=user, granted_by=request.user, purpose=data["purpose"], expires_at=data["expires_at"],
        )
        _audit(grant, request.user, "granted")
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
            _audit(grant, request.user, "revoked")
        return Response(status=204)


class AssistedClinicWorkspaceView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, pk=None, encounter_id=None):
        if not has_internal_ops_authority(request.user):
            raise PermissionDenied("Internal Sentinel authority is required.")
        grants = AssistedClinicGrant.objects.filter(
            grantee=request.user, branch__is_active=True, branch__organization__is_active=True,
            revoked_at__isnull=True, expires_at__gt=timezone.now(),
        ).select_related("branch__organization", "grantee")
        if pk is None:
            return Response([_serialize(grant) for grant in grants.order_by("branch__name", "pk")])
        return self._read(request, grants, pk, encounter_id)

    @transaction.atomic
    def _read(self, request, grants, pk, encounter_id):
        grant = get_object_or_404(grants.select_for_update(of=("self",)), pk=pk)
        today = timezone.localdate(timezone=ZoneInfo(grant.branch.organization.timezone_name))
        consent = ConsentRecord.objects.filter(
            patient_id=OuterRef("patient_id"), encounter_id=OuterRef("pk"), consent_type="data_sharing",
            consent_date__lte=today,
        ).order_by("-consent_date", "-pk")
        encounters = ScreeningEncounter.objects.filter(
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
        data = {"grant": _serialize(grant)}
        if encounter_id is None:
            data["encounters"] = list(encounters.values("id", "encounter_id", "encounter_date", "programme", "screening_status")[:50])
            _audit(grant, request.user, "workspace_viewed")
        else:
            encounter = get_object_or_404(encounters.select_related("patient"), pk=encounter_id)
            data["encounter"] = {
                "id": encounter.pk, "reference": encounter.encounter_id, "date": encounter.encounter_date,
                "programme": encounter.programme, "status": encounter.screening_status,
                "patient_name": f"{encounter.patient.first_name} {encounter.patient.last_name}".strip(),
                "patient_reference": encounter.patient.patient_id,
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
            _audit(grant, request.user, "encounter_viewed", encounter_id=encounter.pk)
        response = Response(data)
        response["Cache-Control"] = "private, no-store"
        return response
