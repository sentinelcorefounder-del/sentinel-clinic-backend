from decimal import Decimal
import hashlib
import json

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Case, OuterRef, Prefetch, Q, Subquery, Value, When
from django.db.models.functions import Coalesce, Concat, Greatest
from django.http import FileResponse, Http404, HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import generics, status
from rest_framework.exceptions import APIException, PermissionDenied
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.pagination import PageNumberPagination
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
import uuid

from audit.services import record_encounter_asset_removal, record_patient_event
from audit.models import PatientTimelineEvent
from common.tenant import get_user_organization
from organizations.models import OrganizationProfile
from organizations.services.branches import (
    accessible_branch_ids,
    get_user_default_branch,
)
from referrals.models import HospitalReferral
from users.clinical_authority import exact_clinical_authority
from reports.eye_health import professional_snapshot
from reports.amendments import (
    amendment_decision, amendment_requests, amendment_withdrawal, patient_version_distributed,
    request_formal_amendment, withdraw_amendment,
)
from reports.findings_library import OCULAR_FINDINGS_VERSION, ocular_findings_lines
from reports.permissions import has_internal_ops_authority
from organizations.assisted_access import audit_assisted_access, require_assisted_evidence, require_assisted_reporting
from reports.models import (
    EyeHealthScreeningReport, EyeHealthScreeningReportVersion, PatientReportDelivery,
    ReportStatusEvent, StructuredReport, StructuredReportVersion,
)
from users.models import UserOrganization
from uploads.models import ImageUpload
from finance.models import (
    OrganizationWallet,
    PartnerContract,
    PricingRule,
    WalletLedgerEntry,
)
from consents.models import ConsentRecord

from .models import (
    OcularAIReview,
    OcularDiagnosticAssessment,
    OcularDiagnosticAssessmentVersion,
    OcularInvestigation,
    EncounterServicePackageEvent,
    EncounterWorkingNote,
    ScreeningEncounter,
)
from organizations.ai_access import allows_ocular_openai

from .ocular_ai_service import run_ocular_ai_review
from .ocular_report_pdf import build_ocular_report_pdf
from .serializers import (
    OcularAIReviewSerializer,
    OcularDiagnosticAssessmentSerializer,
    OcularInvestigationSerializer,
    ScreeningEncounterSerializer,
    EncounterWorkingNoteSerializer,
)


CLOSED_REFERRAL_STATUSES = {"completed", "cancelled"}
CLINICAL_INTAKE_FIELDS = frozenset({
    "is_diabetic",
    "diabetes_status",
    "diabetes_duration",
    "symptoms_notes",
    "clinical_notes",
})
MEASUREMENT_FIELDS = frozenset({
    "left_unaided_va", "right_unaided_va", "left_corrected_pinhole_va",
    "right_corrected_pinhole_va", "left_va_method", "right_va_method",
    "visual_acuity_left", "visual_acuity_right",
    "iop_before_dilation_left", "iop_before_dilation_right",
    "iop_after_dilation_left", "iop_after_dilation_right",
    "dilation_drops_used", "dilation_notes",
})


def latest_valid_consent(encounter, consent_type):
    today = timezone.localdate()
    consent = (
        ConsentRecord.objects.filter(
            patient=encounter.patient,
            consent_type=consent_type,
        )
        .filter(Q(encounter=encounter) | Q(encounter__isnull=True))
        .order_by("-consent_date", "-created_at")
        .first()
    )
    if (
        not consent
        or consent.consent_status != "granted"
        or consent.withdrawal_date
        or (consent.expiry_date and consent.expiry_date < today)
    ):
        return None
    return consent


def ocular_ai_price_for(clinic, encounter):
    today = timezone.localdate()
    rule = (
        PricingRule.objects.select_related("contract")
        .filter(
            contract__organization=clinic,
            contract__status=PartnerContract.Status.ACTIVE,
            contract__currency="NGN",
            contract__effective_from__lte=today,
            service_type="ocular_ai_review",
            is_active=True,
            effective_from__lte=today,
        )
        .filter(
            Q(contract__effective_to__isnull=True)
            | Q(contract__effective_to__gte=today)
        )
        .filter(Q(effective_to__isnull=True) | Q(effective_to__gte=today))
        .filter(
            Q(contract__programme=encounter.programme)
            | Q(contract__programme="ocular_ai_review")
            | Q(contract__programme="all")
        )
        .order_by("priority", "-effective_from", "-version", "-id")
        .first()
    )
    if rule:
        return rule.gross_amount.quantize(Decimal("0.01")), rule
    fallback = Decimal(
        str(getattr(settings, "OCULAR_AI_REVIEW_PRICE_NGN", "4000.00"))
    ).quantize(Decimal("0.01"))
    return fallback, None


def clinic_has_free_ocular_ai_review(clinic):
    return not OcularAIReview.objects.filter(
        encounter__patient__assigned_clinic=clinic,
        payment_status__in=["pending", "free"],
    ).exists()


def get_user_clinic(user):
    org = get_user_organization(user)
    if org:
        return org

    user_org = (
        UserOrganization.objects.select_related("organization")
        .filter(user=user)
        .first()
    )
    return user_org.organization if user_org else None


def active_referrals_for_patient(patient, clinic):
    return (
        HospitalReferral.objects.select_related(
            "source_hospital",
            "matched_clinic",
            "patient",
        )
        .filter(patient=patient, matched_clinic=clinic)
        .exclude(referral_status__in=CLOSED_REFERRAL_STATUSES)
        .order_by("-referral_date", "-created_at", "-id")
    )


def user_can_override_source(user):
    if user.is_superuser:
        return True
    roles = set(user.groups.values_list("name", flat=True))
    return bool({"clinic_admin", "reviewer", "optometrist", "clinic_owner_optometrist"} & roles)


class PatientActiveReferralListView(APIView):
    def get(self, request, patient_id):
        org = get_user_clinic(request.user)
        if not org or org.organization_type != "clinic":
            raise PermissionDenied("You are not linked to a clinic.")

        from patients.models import Patient

        patient = Patient.objects.filter(
            pk=patient_id,
            assigned_clinic=org,
        ).first()
        if not patient:
            return Response(
                {"detail": "Patient not found in this clinic."},
                status=status.HTTP_404_NOT_FOUND,
            )

        referrals = active_referrals_for_patient(patient, org)
        return Response({
            "patient_id": patient.id,
            "sentinel_patient_id": patient.patient_id,
            "active_referrals": [
                {
                    "id": referral.id,
                    "referral_id": referral.referral_id,
                    "referral_status": referral.referral_status,
                    "referral_date": referral.referral_date,
                    "reason_for_referral": referral.reason_for_referral or "",
                    "hospital_mrn": referral.hospital_mrn or "",
                    "source_hospital_id": referral.source_hospital_id,
                    "source_hospital_name": (
                        referral.source_hospital.name
                        if referral.source_hospital
                        else ""
                    ),
                }
                for referral in referrals
            ],
            "clinic_direct_override_allowed": user_can_override_source(
                request.user
            ),
        })


class ScreeningEncounterListCreateView(generics.ListCreateAPIView):
    serializer_class = ScreeningEncounterSerializer

    def get_queryset(self):
        org = get_user_clinic(self.request.user)
        if not org or org.organization_type != "clinic":
            return ScreeningEncounter.objects.none()

        queryset = ScreeningEncounter.objects.select_related(
            "patient",
            "patient__master_patient",
            "patient__assigned_clinic",
            "hospital_referral",
            "hospital_referral__source_hospital",
            "structured_report",
            "eye_health_report",
            "ocular_assessment",
        ).filter(patient__assigned_clinic=org)
        deliveries = PatientReportDelivery.objects.filter(
            report__encounter_id=OuterRef("pk")
        ).order_by("-created_at", "-pk")
        intake_events = PatientTimelineEvent.objects.filter(
            patient_id=OuterRef("patient_id"),
            encounter_id=OuterRef("encounter_id"),
            event_type__in=(
                "screening_encounter_created", "clinical_intake_updated", "encounter_measurements_updated",
                "service_package_corrected", "assessment_location_corrected",
                "ocular_report_signed", "ocular_assessment_amended_after_ai_review", "ocular_correction_opened",
                "clinical_asset_removed", "ocular_draft_saved", "eye_health_draft_saved",
            ),
        ).order_by("-occurred_at", "-pk")
        report_events = ReportStatusEvent.objects.filter(
            report__encounter_id=OuterRef("pk"),
        ).exclude(event_type__in=(
            "queued_for_distribution", "released_to_hospital", "hospital_viewed", "hospital_downloaded",
        )).order_by("-created_at", "-pk")
        queryset = queryset.annotate(
            worklist_delivery_status=Subquery(deliveries.values("status")[:1]),
            worklist_intake_at=Subquery(intake_events.values("occurred_at")[:1]),
            worklist_intake_actor=Subquery(intake_events.values("actor__username")[:1]),
            worklist_report_at=Subquery(report_events.values("created_at")[:1]),
            worklist_report_actor=Subquery(report_events.values("actor__username")[:1]),
        )
        activity_sources = {
            "image": (ImageUpload.objects.filter(encounter_id=OuterRef("pk")), "uploaded_at", "confirmed_by"),
            "investigation": (OcularInvestigation.objects.filter(encounter_id=OuterRef("pk")), "uploaded_at", "uploaded_by"),
            "diabetic_version": (StructuredReportVersion.objects.filter(report__encounter_id=OuterRef("pk")), "created_at", "editor"),
            "targeted_version": (EyeHealthScreeningReportVersion.objects.filter(report__encounter_id=OuterRef("pk")), "created_at", "editor"),
        }
        for name, (records, timestamp, actor) in activity_sources.items():
            latest = records.order_by(f"-{timestamp}", "-pk")
            queryset = queryset.annotate(**{
                f"worklist_{name}_at": Subquery(latest.values(timestamp)[:1]),
                f"worklist_{name}_actor": Subquery(latest.values(f"{actor}__username")[:1]),
            })
        branch_ids = accessible_branch_ids(self.request.user, org)
        if branch_ids is not None:
            queryset = queryset.filter(service_branch_id__in=branch_ids)

        if exact_clinical_authority(self.request.user):
            queryset = queryset.prefetch_related(Prefetch(
                "working_notes",
                queryset=EncounterWorkingNote.objects.select_related("actor")[:1],
                to_attr="latest_working_notes",
            ))

        search = self.request.query_params.get("search")
        status_value = self.request.query_params.get("status")
        encounter_date = self.request.query_params.get("date")

        if search:
            queryset = queryset.alias(patient_full_name=Concat("patient__first_name", Value(" "), "patient__last_name")).filter(
                Q(encounter_id__icontains=search)
                | Q(patient_full_name__icontains=search)
                | Q(patient__patient_id__icontains=search)
                | Q(patient__master_patient__sentinel_patient_id__icontains=search)
                | Q(patient__first_name__icontains=search)
                | Q(patient__last_name__icontains=search)
                | Q(hospital_referral__referral_id__icontains=search)
                | Q(hospital_referral__source_hospital__name__icontains=search)
            )
        if status_value:
            queryset = queryset.filter(screening_status=status_value)
        if encounter_date:
            queryset = queryset.filter(encounter_date=encounter_date)

        return queryset.order_by("-created_at")

    @transaction.atomic
    def perform_create(self, serializer):
        user = self.request.user
        org = get_user_clinic(user)
        if not org or org.organization_type != "clinic":
            raise PermissionDenied("You are not linked to a clinic.")

        patient = serializer.validated_data.get("patient")
        if not patient:
            raise PermissionDenied("A patient is required.")
        if patient.assigned_clinic_id != org.id:
            raise PermissionDenied(
                "You cannot create encounters outside your clinic."
            )

        profile, _ = OrganizationProfile.objects.get_or_create(
            organization=org
        )
        requested_source = (
            serializer.validated_data.get("source_type") or ""
        ).strip()
        requested_package = (serializer.validated_data.get("service_package") or "").strip()
        legacy_programme = (serializer.validated_data.get("programme") or "diabetic_screening").strip()
        if not requested_package:
            requested_package = {
                "diabetic_screening": ScreeningEncounter.ServicePackage.DIABETIC_RETINAL,
                "eye_health_screening": ScreeningEncounter.ServicePackage.EYE_HEALTH_SCREENING,
                "combined_assessment": ScreeningEncounter.ServicePackage.COMBINED,
                "ocular_diagnostics": ScreeningEncounter.ServicePackage.COMPREHENSIVE_OCULAR,
            }.get(legacy_programme, "")
        package_map = {
            ScreeningEncounter.ServicePackage.DIABETIC_RETINAL: ("diabetic_screening", "retinal_assessment"),
            ScreeningEncounter.ServicePackage.EYE_HEALTH_SCREENING: ("eye_health_screening", "eye_health_screening"),
            ScreeningEncounter.ServicePackage.COMBINED: ("combined_assessment", "combined_assessment"),
            ScreeningEncounter.ServicePackage.COMPREHENSIVE_OCULAR: ("ocular_diagnostics", "ocular_assessment"),
        }
        if requested_package not in package_map:
            raise PermissionDenied("Choose a valid service package.")
        requested_programme, requested_encounter_type = package_map[requested_package]
        valid_programmes = {
            "diabetic_screening",
            "eye_health_screening",
            "ocular_diagnostics",
            "combined_assessment",
        }
        if requested_programme not in valid_programmes:
            raise PermissionDenied("Choose a valid assessment type.")
        if (
            requested_package != ScreeningEncounter.ServicePackage.DIABETIC_RETINAL
            and not profile.ocular_diagnostics_enabled
        ):
            raise PermissionDenied(
                "Ocular diagnostics is not enabled for this clinic."
            )
        if (
            requested_package == ScreeningEncounter.ServicePackage.COMPREHENSIVE_OCULAR
            and requested_source != "clinic_direct"
        ):
            raise PermissionDenied(
                "A general ocular assessment must be a clinic-direct episode."
            )
        selected_referral = serializer.validated_data.get(
            "hospital_referral"
        )
        override_reason = (
            serializer.validated_data.get("source_override_reason") or ""
        ).strip()
        active_referrals = list(
            active_referrals_for_patient(patient, org)
        )

        if requested_source == "hospital_referral":
            referral = selected_referral
            if referral is None:
                if len(active_referrals) == 1:
                    referral = active_referrals[0]
                elif len(active_referrals) > 1:
                    raise PermissionDenied(
                        "This patient has more than one active hospital "
                        "referral. Select the exact referral."
                    )
                else:
                    raise PermissionDenied(
                        "No active hospital referral is available for "
                        "this patient and clinic."
                    )

            if referral.patient_id != patient.id:
                raise PermissionDenied(
                    "The selected referral belongs to a different patient."
                )
            if referral.matched_clinic_id != org.id:
                raise PermissionDenied(
                    "The selected referral is not assigned to this clinic."
                )
            if referral.referral_status in CLOSED_REFERRAL_STATUSES:
                raise PermissionDenied(
                    "The selected referral is closed or cancelled."
                )

            values = {
                "originating_organization": org,
                "programme": requested_programme,
                "service_package": requested_package,
                "encounter_type": requested_encounter_type,
                "source_type": "hospital_referral",
                "workflow_route": "sentinel_managed",
                "payment_responsibility": "hospital",
                "hospital_referral": referral,
                "source_override_reason": "",
                "source_overridden_by": None,
                "source_overridden_at": None,
            }

        elif requested_source == "clinic_direct":
            if (
                requested_package != ScreeningEncounter.ServicePackage.COMPREHENSIVE_OCULAR
                and not profile.clinic_direct_screening_enabled
            ):
                raise PermissionDenied(
                    "Clinic-direct diabetic retinal assessment is not "
                    "enabled for this clinic."
                )

            if active_referrals and requested_package != ScreeningEncounter.ServicePackage.COMPREHENSIVE_OCULAR:
                if not override_reason:
                    raise PermissionDenied(
                        "This patient has an active hospital referral. "
                        "Continue under it or provide a reason for a "
                        "separate clinic-direct episode."
                    )
                if not user_can_override_source(user):
                    raise PermissionDenied(
                        "Only an authorised clinic clinician or "
                        "administrator can override an active referral."
                    )

            requested_route = (
                serializer.validated_data.get("workflow_route") or ""
            )
            if requested_package == ScreeningEncounter.ServicePackage.COMPREHENSIVE_OCULAR:
                route = "clinic_managed"
            elif profile.workflow_mode == "sentinel_managed":
                route = "sentinel_managed"
            elif profile.workflow_mode == "clinic_managed":
                route = "clinic_managed"
            elif requested_route in {
                "clinic_managed",
                "sentinel_managed",
            }:
                route = requested_route
            else:
                raise PermissionDenied(
                    "Hybrid clinics must select a workflow."
                )

            values = {
                "originating_organization": org,
                "programme": requested_programme,
                "service_package": requested_package,
                "encounter_type": requested_encounter_type,
                "source_type": "clinic_direct",
                "workflow_route": route,
                # Clinic-direct assessments are funded by the performing clinic.
                # Hospital responsibility is reserved for genuine hospital-referral
                # pathways; accepting a stale/default hospital payer here leaves
                # clinic-direct encounters unable to match their pricing rule.
                "payment_responsibility": "clinic",
                "hospital_referral": None,
                "source_override_reason": (
                    override_reason
                    if active_referrals
                    and requested_package != ScreeningEncounter.ServicePackage.COMPREHENSIVE_OCULAR
                    else ""
                ),
                "source_overridden_by": (
                    user
                    if active_referrals
                    and requested_package != ScreeningEncounter.ServicePackage.COMPREHENSIVE_OCULAR
                    else None
                ),
                "source_overridden_at": (
                    timezone.now()
                    if active_referrals
                    and requested_package != ScreeningEncounter.ServicePackage.COMPREHENSIVE_OCULAR
                    else None
                ),
            }
        else:
            raise PermissionDenied(
                "Choose either a hospital referral or a clinic-direct "
                "assessment pathway."
            )

        values["service_branch"] = (
            patient.assigned_branch or get_user_default_branch(user, org)
        )
        encounter = serializer.save(**values)
        if encounter.includes_ocular_diagnostics:
            OcularDiagnosticAssessment.objects.get_or_create(
                encounter=encounter
            )

        if (
            active_referrals
            and requested_source == "clinic_direct"
            and requested_package != ScreeningEncounter.ServicePackage.COMPREHENSIVE_OCULAR
        ):
            record_patient_event(
                patient=patient,
                event_key=f"encounter:{encounter.pk}:source_override",
                category="encounter",
                event_type="encounter_source_overridden",
                title="Active referral bypassed",
                description=(
                    "An authorised clinic user created a separate "
                    "clinic-direct episode despite an active referral."
                ),
                source_type="encounter",
                source_id=encounter.pk,
                encounter_id=encounter.encounter_id,
                actor=user,
                organization=org,
                visibility="clinic_ops",
                metadata={
                    "override_reason": override_reason,
                    "active_referral_ids": [
                        referral.referral_id
                        for referral in active_referrals
                    ],
                },
                occurred_at=encounter.source_overridden_at,
            )

        record_patient_event(
            patient=patient,
            event_key=f"encounter:{encounter.pk}:created",
            category="encounter",
            event_type="screening_encounter_created",
            title=f"{encounter.get_programme_display()} created",
            description=(
                f"{encounter.get_source_type_display()} encounter "
                f"{encounter.encounter_id} was created."
            ),
            source_type="encounter",
            source_id=encounter.pk,
            encounter_id=encounter.encounter_id,
            referral_id=(
                encounter.hospital_referral.referral_id
                if encounter.hospital_referral
                else ""
            ),
            actor=user,
            organization=org,
            visibility="all" if encounter.hospital_referral else "clinic_ops",
            metadata={
                "source_type": encounter.source_type,
                "workflow_route": encounter.workflow_route,
                "payment_responsibility": encounter.payment_responsibility,
                "source_override_reason": encounter.source_override_reason,
                "programme": encounter.programme,
            },
            occurred_at=encounter.created_at,
        )


class EncounterWorklistPagination(PageNumberPagination):
    page_size = 25
    page_size_query_param = "page_size"
    max_page_size = 100


class EncounterWorklistView(ScreeningEncounterListCreateView):
    http_method_names = ["get", "head", "options"]
    pagination_class = EncounterWorklistPagination

    def list(self, request, *args, **kwargs):
        response = super().list(request, *args, **kwargs)
        branches = super().get_queryset().filter(service_branch__isnull=False).order_by(
            "service_branch__name", "service_branch_id"
        ).values("service_branch_id", "service_branch__name").distinct()
        response.data["filters"] = {
            "status": sorted({
                *(key for key, _ in StructuredReport.REPORT_STATUS_CHOICES),
                *(key for key, _ in OcularDiagnosticAssessment.REPORT_STATUS_CHOICES),
                "awaiting_ops", "finalized", "correction_in_progress", "no_separate_report", "not_started",
            }),
            "outcome": sorted({
                *(key for key, _ in StructuredReport.URGENCY_OUTCOME_CHOICES),
                *(key for key, _ in OcularDiagnosticAssessment.MANAGEMENT_CHOICES),
                *EyeHealthScreeningReport.Outcome.values,
            }),
            "delivery": [key for key, _ in PatientReportDelivery.STATUS_CHOICES] + [
                "recorded_sent", "no_delivery_record",
            ],
            "branches": [
                {"id": branch["service_branch_id"], "name": branch["service_branch__name"]}
                for branch in branches
            ],
        }
        return response

    def get_queryset(self):
        queryset = super().get_queryset()
        params = self.request.query_params
        date_field = serializers.DateField()
        for parameter, lookup in (("from_date", "gte"), ("to_date", "lte")):
            if params.get(parameter):
                try:
                    date = date_field.run_validation(params[parameter])
                except serializers.ValidationError as exc:
                    raise serializers.ValidationError({parameter: exc.detail}) from exc
                queryset = queryset.filter(**{f"encounter_date__{lookup}": date})

        for parameter, field in (
            ("source", "source_type"), ("programme", "programme"), ("diabetes_status", "diabetes_status"),
        ):
            if params.get(parameter):
                queryset = queryset.filter(**{field: params[parameter]})
        if params.get("branch"):
            branch = serializers.IntegerField(min_value=1).run_validation(params["branch"])
            queryset = queryset.filter(service_branch_id=branch)
        if params.get("report_status"):
            value = params["report_status"]
            package = ScreeningEncounter.ServicePackage
            diabetic = Q(service_package__in=[package.DIABETIC_RETINAL, package.COMBINED]) | Q(
                service_package__in=[""], programme__in=["diabetic_screening", "combined_assessment"]
            ) | Q(service_package__isnull=True, programme__in=["diabetic_screening", "combined_assessment"])
            ocular = Q(service_package=package.COMPREHENSIVE_OCULAR) | (
                (Q(service_package="") | Q(service_package__isnull=True)) & Q(programme="ocular_diagnostics")
            )
            targeted = Q(service_package__in=[package.EYE_HEALTH_SCREENING, package.COMBINED]) | Q(
                programme="eye_health_screening"
            ) | ((Q(service_package="") | Q(service_package__isnull=True)) & Q(programme="combined_assessment"))
            targeted_review = Q(eye_health_report__review_status__in=["awaiting_ops", "returned_to_clinic"])
            targeted_correction = Q(eye_health_report__status="draft", eye_health_report__correction_source_version__isnull=False)
            if value == "not_started":
                queryset = queryset.filter(
                    (diabetic & Q(structured_report__isnull=True, eye_health_report__isnull=True))
                    | (targeted & Q(eye_health_report__isnull=True))
                    | (ocular & Q(ocular_assessment__isnull=True))
                )
            elif value == "no_separate_report":
                queryset = queryset.filter(diabetic, structured_report__isnull=True, eye_health_report__isnull=False)
            else:
                if value in {"awaiting_ops", "returned_to_clinic"}:
                    targeted_status = Q(eye_health_report__review_status=value)
                elif value == "correction_in_progress":
                    targeted_status = targeted_correction & ~targeted_review
                else:
                    targeted_status = Q(eye_health_report__status=value) & ~targeted_review & ~targeted_correction
                queryset = queryset.filter(
                    (diabetic & Q(structured_report__report_status=value))
                    | (ocular & Q(ocular_assessment__report_status=value))
                    | (targeted & targeted_status)
                )
        if params.get("outcome"):
            value = params["outcome"]
            queryset = queryset.filter(
                Q(structured_report__urgency_outcome=value) | Q(eye_health_report__outcome=value)
                | Q(ocular_assessment__management_outcome=value, ocular_assessment__completed_at__isnull=False)
            )
        if params.get("delivery"):
            value = params["delivery"]
            if value == "recorded_sent":
                queryset = queryset.filter(worklist_delivery_status__isnull=True, structured_report__patient_delivered_at__isnull=False)
            elif value == "no_delivery_record":
                queryset = queryset.filter(
                    worklist_delivery_status__isnull=True, structured_report__isnull=False,
                    structured_report__patient_delivered_at__isnull=True,
                )
            else:
                queryset = queryset.filter(worklist_delivery_status=value)

        ordering = ["-encounter_date", "-pk"]
        if params.get("ordering") == "urgent":
            urgent = (
                Q(structured_report__urgency_outcome="urgent_referral")
                | Q(eye_health_report__outcome="urgent_ophthalmology")
                | Q(
                    ocular_assessment__completed_at__isnull=False,
                    ocular_assessment__management_outcome__in=["refer_urgent", "refer_emergency"],
                )
            )
            queryset = queryset.alias(worklist_urgency_rank=Case(
                When(urgent, then=Value(0)), default=Value(1),
            ))
            ordering.insert(0, "worklist_urgency_rank")
        elif params.get("ordering") == "unfinished":
            queryset = queryset.alias(worklist_finished_rank=Case(
                When(screening_status__in=["completed", "cancelled"], then=Value(1)), default=Value(0),
            ))
            ordering = ["worklist_finished_rank", "encounter_date", "pk"]
        elif params.get("ordering") in {"activity_newest", "activity_oldest"}:
            timestamps = [
                "created_at", Coalesce("worklist_intake_at", "created_at"),
                Coalesce("worklist_report_at", "created_at"),
                *(Coalesce(f"worklist_{name}_at", "created_at") for name in (
                    "image", "investigation", "diabetic_version", "targeted_version",
                )),
            ]
            if exact_clinical_authority(self.request.user):
                notes = EncounterWorkingNote.objects.filter(encounter_id=OuterRef("pk"))
                timestamps.append(Coalesce(Subquery(notes.values("created_at")[:1]), "created_at"))
            queryset = queryset.annotate(worklist_activity_at=Greatest(*timestamps))
            activity_order = "worklist_activity_at"
            ordering.insert(0, f"-{activity_order}" if params["ordering"] == "activity_newest" else activity_order)
        return queryset.order_by(*ordering)


class ScreeningEncounterDetailView(
    generics.RetrieveUpdateDestroyAPIView
):
    serializer_class = ScreeningEncounterSerializer

    def get_queryset(self):
        org = get_user_clinic(self.request.user)
        if not org or org.organization_type != "clinic":
            return ScreeningEncounter.objects.none()

        queryset = ScreeningEncounter.objects.select_related(
            "patient",
            "patient__master_patient",
            "patient__assigned_clinic",
            "hospital_referral",
            "hospital_referral__source_hospital",
        ).filter(patient__assigned_clinic=org)
        branch_ids = accessible_branch_ids(self.request.user, org)
        return queryset if branch_ids is None else queryset.filter(
            service_branch_id__in=branch_ids
        )

    @transaction.atomic
    def perform_update(self, serializer):
        org = get_user_clinic(self.request.user)
        if not org or org.organization_type != "clinic":
            raise PermissionDenied("You are not linked to a clinic.")

        patient = serializer.validated_data.get(
            "patient", serializer.instance.patient
        )
        if patient.assigned_clinic_id != org.id:
            raise PermissionDenied(
                "You cannot update encounters outside your clinic."
            )

        changed_intake_fields = sorted(
            field
            for field in CLINICAL_INTAKE_FIELDS
            if field in serializer.validated_data
            and serializer.validated_data[field] != getattr(serializer.instance, field)
        )
        if changed_intake_fields:
            authority = exact_clinical_authority(self.request.user)
            if not authority:
                raise PermissionDenied(
                    "Exact optometrist or qualified reviewer authority is required "
                    "to update clinical intake."
                )
            branch = serializer.instance.service_branch or patient.assigned_branch
            has_branch_access = bool(branch) and self.request.user.branch_access.filter(
                branch__organization=org,
            ).filter(
                Q(branch=branch) | Q(has_all_branch_access=True)
            ).exists()
            if not has_branch_access:
                raise PermissionDenied(
                    "You do not have access to the encounter branch."
                )

        changed_measurements = sorted(
            field for field in MEASUREMENT_FIELDS
            if field in serializer.validated_data
            and serializer.validated_data[field] != getattr(serializer.instance, field)
        )
        encounter = serializer.save()
        if changed_measurements:
            record_patient_event(
                patient=encounter.patient,
                event_key=f"encounter:{encounter.pk}:measurements:{encounter.updated_at.isoformat()}",
                category="encounter",
                event_type="encounter_measurements_updated",
                title="Encounter measurements updated",
                source_type="encounter",
                source_id=encounter.pk,
                encounter_id=encounter.encounter_id,
                actor=self.request.user,
                organization=org,
                visibility="clinic_ops",
                metadata={"changed_fields": changed_measurements},
                occurred_at=encounter.updated_at,
            )
        if changed_intake_fields:
            record_patient_event(
                patient=encounter.patient,
                event_key=f"encounter:{encounter.pk}:clinical-intake:{encounter.updated_at.isoformat()}",
                category="encounter",
                event_type="clinical_intake_updated",
                title="Clinical intake updated",
                description=f"Clinical intake was updated for encounter {encounter.encounter_id}.",
                source_type="encounter",
                source_id=encounter.pk,
                encounter_id=encounter.encounter_id,
                actor=self.request.user,
                organization=org,
                visibility="clinic_ops",
                metadata={"changed_fields": changed_intake_fields},
                occurred_at=encounter.updated_at,
            )


class EncounterWorkingNoteView(ScreeningEncounterDetailView):
    http_method_names = ["post", "options"]

    @transaction.atomic
    def post(self, request, pk):
        encounter = get_object_or_404(self.get_queryset().select_for_update(of=("self",)), pk=pk)
        if not exact_clinical_authority(request.user):
            raise PermissionDenied("Clinical authority is required to edit working notes.")

        serializer = EncounterWorkingNoteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        previous = encounter.working_notes.select_related("actor").first()
        body = serializer.validated_data["body"]
        if previous and previous.body == body:
            return Response(EncounterWorkingNoteSerializer(previous).data)
        if serializer.validated_data["previous_id"] != (previous.pk if previous else None):
            return Response(
                {"detail": "The working note changed. Reload before editing it."},
                status=status.HTTP_409_CONFLICT,
            )
        note = serializer.save(encounter=encounter, actor=request.user)
        return Response(EncounterWorkingNoteSerializer(note).data, status=status.HTTP_201_CREATED)


class EncounterServicePackageCorrectionView(APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request, pk):
        encounter = get_object_or_404(
            ScreeningEncounter.objects.select_for_update(of=("self",)).select_related(
                "patient__assigned_clinic", "patient__assigned_branch", "service_branch"
            ), pk=pk,
        )
        clinic = encounter.patient.assigned_clinic
        user_org = get_user_clinic(request.user)
        if not clinic or not user_org or user_org.pk != clinic.pk:
            raise PermissionDenied("The encounter is outside your performing clinic.")
        authority = exact_clinical_authority(request.user)
        if not authority:
            raise PermissionDenied("Exact optometrist or qualified reviewer authority is required.")
        branch = encounter.service_branch or encounter.patient.assigned_branch
        if not branch or not request.user.branch_access.filter(
            branch__organization=clinic,
        ).filter(Q(branch=branch) | Q(has_all_branch_access=True)).exists():
            raise PermissionDenied("You do not have access to the encounter branch.")

        finalized = False
        try:
            finalized = encounter.structured_report.report_status not in {
                "draft", "under_review", "returned_to_clinic", "ops_rejected"
            }
        except Exception:
            pass
        try:
            eye_report = encounter.eye_health_report
            eye_correction_open = bool(
                eye_report.status == "draft" and eye_report.correction_source_version_id
            )
            finalized = finalized or (
                eye_report.versions.exists() and not eye_correction_open
            )
        except Exception:
            pass
        try:
            finalized = finalized or bool(encounter.ocular_assessment.completed_at)
        except Exception:
            pass
        if finalized:
            return Response(
                {"detail": "The service package is locked after report finalization."},
                status=status.HTTP_409_CONFLICT,
            )

        new_package = str(request.data.get("service_package") or "").strip()
        valid = {value for value, _label in ScreeningEncounter.ServicePackage.choices}
        if new_package not in valid:
            return Response({"detail": "Choose a valid service package."}, status=400)
        reason = str(request.data.get("reason") or "").strip()
        if not reason:
            return Response({"detail": "A correction reason is required."}, status=400)
        old_package = encounter.service_package or ""
        if old_package == new_package:
            return Response(ScreeningEncounterSerializer(encounter, context={"request": request}).data)
        diabetic_confirmed = bool(request.data.get("diabetic_confirmed", False))
        if (
            old_package in {"", ScreeningEncounter.ServicePackage.COMPREHENSIVE_OCULAR}
            and new_package == ScreeningEncounter.ServicePackage.COMBINED
            and not diabetic_confirmed
        ):
            return Response(
                {"detail": "Confirm that the patient is diabetic before changing to the combined package."},
                status=400,
            )
        programme, encounter_type = {
            ScreeningEncounter.ServicePackage.DIABETIC_RETINAL: ("diabetic_screening", "retinal_assessment"),
            ScreeningEncounter.ServicePackage.EYE_HEALTH_SCREENING: ("eye_health_screening", "eye_health_screening"),
            ScreeningEncounter.ServicePackage.COMBINED: ("combined_assessment", "combined_assessment"),
            ScreeningEncounter.ServicePackage.COMPREHENSIVE_OCULAR: ("ocular_diagnostics", "ocular_assessment"),
        }[new_package]
        encounter.service_package = new_package
        encounter.programme = programme
        encounter.encounter_type = encounter_type
        encounter.save(update_fields=["service_package", "programme", "encounter_type", "updated_at"])
        if new_package == ScreeningEncounter.ServicePackage.COMPREHENSIVE_OCULAR:
            OcularDiagnosticAssessment.objects.get_or_create(encounter=encounter)
        package_event = EncounterServicePackageEvent.objects.create(
            encounter=encounter, old_package=old_package, new_package=new_package,
            reason=reason, diabetic_confirmed=diabetic_confirmed, actor=request.user,
        )
        record_patient_event(
            patient=encounter.patient,
            event_key=f"encounter:{encounter.pk}:service-package:{package_event.pk}",
            category="encounter", event_type="service_package_corrected",
            title="Service package corrected",
            description=f"Service package corrected for encounter {encounter.encounter_id}.",
            source_type="encounter", source_id=encounter.pk, encounter_id=encounter.encounter_id,
            actor=request.user, organization=clinic, visibility="clinic_ops",
            metadata={"old_package": old_package, "new_package": new_package, "reason": reason},
        )
        return Response(ScreeningEncounterSerializer(encounter, context={"request": request}).data)


class EncounterAssessmentLocationCorrectionView(APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request, pk):
        encounter = get_object_or_404(
            ScreeningEncounter.objects.select_for_update(of=("self",)).select_related(
                "patient__assigned_clinic", "patient__assigned_branch", "service_branch"
            ),
            pk=pk,
        )
        clinic = encounter.patient.assigned_clinic
        user_org = get_user_clinic(request.user)
        if not clinic or not user_org or user_org.pk != clinic.pk:
            raise PermissionDenied("The encounter is outside your performing clinic.")
        if not exact_clinical_authority(request.user):
            raise PermissionDenied("Exact optometrist or qualified reviewer authority is required.")
        branch = encounter.service_branch or encounter.patient.assigned_branch
        if not branch or not request.user.branch_access.filter(
            branch__organization=clinic,
        ).filter(Q(branch=branch) | Q(has_all_branch_access=True)).exists():
            raise PermissionDenied("You do not have access to the encounter branch.")

        reason = str(request.data.get("reason") or "").strip()
        if not reason:
            return Response({"detail": "A correction reason is required."}, status=400)
        location_type = str(request.data.get("location_type") or "").strip()
        site_name = str(request.data.get("site_name") or "").strip()
        address = str(request.data.get("address") or "").strip()
        if location_type not in {"clinic", "hospital", "mobile", "community", "other"} or not site_name:
            return Response({"detail": "A valid location type and site/location name are required."}, status=400)

        previous = dict(encounter.assessment_location_snapshot or {})
        corrected = {
            **previous,
            "location_type": location_type,
            "site_name": site_name,
            "address": address,
            "branch_id": branch.pk,
            "branch_code": branch.branch_code,
            "branch_name": branch.name,
        }
        if corrected == previous:
            return Response(ScreeningEncounterSerializer(encounter, context={"request": request}).data)

        # Intentional controlled bypass of ScreeningEncounter.save(): ordinary snapshot edits remain immutable.
        ScreeningEncounter.objects.filter(pk=encounter.pk).update(
            assessment_location_snapshot=corrected, updated_at=timezone.now()
        )
        encounter.refresh_from_db()
        record_patient_event(
            patient=encounter.patient,
            event_key=f"encounter:{encounter.pk}:assessment-location:{uuid.uuid4().hex}",
            category="encounter", event_type="assessment_location_corrected",
            title="Assessment location corrected",
            description=f"Assessment location corrected for encounter {encounter.encounter_id}.",
            source_type="encounter", source_id=encounter.pk, encounter_id=encounter.encounter_id,
            actor=request.user, organization=clinic, visibility="clinic_ops",
            metadata={"previous_location": previous, "corrected_location": corrected, "reason": reason},
        )
        return Response(ScreeningEncounterSerializer(encounter, context={"request": request}).data)


class PatientEncounterListView(generics.ListAPIView):
    serializer_class = ScreeningEncounterSerializer

    def get_queryset(self):
        org = get_user_clinic(self.request.user)
        if not org or org.organization_type != "clinic":
            return ScreeningEncounter.objects.none()

        return ScreeningEncounter.objects.select_related(
            "patient",
            "patient__assigned_clinic",
            "hospital_referral",
            "hospital_referral__source_hospital",
        ).filter(
            patient_id=self.kwargs["patient_id"],
            patient__assigned_clinic=org,
        ).order_by("-created_at")


class OcularDraftConflict(APIException):
    status_code = 409
    default_detail = "The ocular draft changed. Refresh the saved draft before editing again."
    default_code = "stale_ocular_draft"


def ocular_preview_revision(assessment, user):
    return [user.pk, assessment.updated_at.isoformat(), assessment.encounter.updated_at.isoformat()]


class OcularDiagnosticAssessmentDetailView(
    generics.RetrieveUpdateAPIView
):
    serializer_class = OcularDiagnosticAssessmentSerializer
    lookup_field = "encounter_id"

    @transaction.atomic
    def retrieve(self, request, *args, **kwargs):
        result = super().retrieve(request, *args, **kwargs)
        if getattr(self, "assisted_grant", None):
            audit_assisted_access(self.assisted_grant, request.user, "ocular_report_viewed",
                                  encounter_id=self.kwargs["encounter_id"], report_id=result.data["id"],
                                  version_id=result.data.get("current_version"))
            result["Cache-Control"] = "private, no-store"
        return result

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        try:
            return super().update(request, *args, **kwargs)
        except ValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc

    def get_queryset(self):
        if "grant_id" in self.kwargs:
            action = "read"
            if self.request.method in {"PATCH", "PUT"}:
                complete = serializers.BooleanField().run_validation(self.request.data.get("mark_complete", False))
                action = "sign" if complete else "draft"
            grant, encounter, authority = require_assisted_reporting(
                self.request.user, self.kwargs["grant_id"], self.kwargs["encounter_id"], action=action,
            )
            if not encounter.includes_ocular_diagnostics:
                raise PermissionDenied("This encounter does not include ocular diagnostics.")
            self.assisted_grant, self.assisted_authority = grant, authority
            assessments = OcularDiagnosticAssessment.objects.select_related(
                "encounter", "encounter__patient", "completed_by",
            ).filter(encounter=encounter)
            return assessments if action == "read" else assessments.select_for_update(of=("self",))
        org = get_user_clinic(self.request.user)
        if not org or org.organization_type != "clinic":
            return OcularDiagnosticAssessment.objects.none()
        queryset = OcularDiagnosticAssessment.objects.select_related(
            "encounter", "encounter__patient", "completed_by"
        ).filter(encounter__patient__assigned_clinic=org)
        if self.request.method in {"PATCH", "PUT"}:
            queryset = queryset.select_for_update(of=("self",))
        return queryset

    def perform_update(self, serializer):
        assessment = serializer.instance
        encounter = assessment.encounter
        if not encounter.includes_ocular_diagnostics:
            raise PermissionDenied(
                "This encounter does not include ocular diagnostics."
            )
        grant = getattr(self, "assisted_grant", None)
        if grant:
            authority = self.assisted_authority
            clinic, branch = grant.branch.organization, grant.branch
            if assessment.report_status in {"awaiting_ops", "ops_approved", "issued"} or assessment.amendment_request_id:
                raise PermissionDenied("This assisted reporting action applies to editable drafts.")
            if any(field.endswith("_performed") for field in serializer.validated_data):
                raise PermissionDenied("Assisted reporting does not change assessment procedure records.")
            require_assisted_evidence(assessment, grant, serializer.validated_data)
        else:
            authority = exact_clinical_authority(self.request.user)
            if not authority:
                raise PermissionDenied("Exact optometrist or qualified reviewer authority is required.")
            clinic = encounter.patient.assigned_clinic
            user_clinic = get_user_clinic(self.request.user)
            if not clinic or not user_clinic or user_clinic.pk != clinic.pk:
                raise PermissionDenied("The clinician is outside the performing clinic.")
            branch = encounter.service_branch or encounter.patient.assigned_branch
            if not branch or not self.request.user.branch_access.filter(
                branch__organization=clinic
            ).filter(Q(branch=branch) | Q(has_all_branch_access=True)).exists():
                raise PermissionDenied("The clinician does not have access to the encounter branch.")
        amendment_draft = bool(assessment.amendment_request_id and not assessment.amendment_candidate_id)
        if assessment.report_status in {"awaiting_ops", "ops_approved", "issued"} and not amendment_draft:
            raise PermissionDenied("This ocular report is locked while awaiting review or after issue.")
        expected = self.request.data.get("expected_updated_at")
        if (amendment_draft or grant) and expected is None:
            raise OcularDraftConflict()
        if expected is not None:
            expected = serializers.DateTimeField().run_validation(expected)
            if expected != assessment.updated_at:
                raise OcularDraftConflict()

        complete = serializers.BooleanField().run_validation(self.request.data.get("mark_complete", False))
        if complete:
            preview_key = f"assisted-ocular-preview:{grant.pk}:{assessment.pk}" if grant else f"ocular_preview:{assessment.pk}"
            preview = self.request.session.get(preview_key)
            changed = any(
                getattr(assessment, field) != value for field, value in serializer.validated_data.items()
            )
            if expected is None or changed or preview != ocular_preview_revision(assessment, self.request.user):
                raise serializers.ValidationError({
                    "detail": "Save and preview the current ocular draft before signing.",
                })
        had_ai_review = encounter.ocular_ai_reviews.exists()
        previous_impression = assessment.impression
        previous_management = assessment.management_plan
        serializer.save()
        assessment.refresh_from_db()

        if complete:
            if not assessment.impression.strip() or not assessment.management_plan.strip() or not assessment.management_outcome:
                raise ValidationError("Clinical impression, management plan and outcome are required before sign-off.")
            clinician = professional_snapshot(self.request.user, authority)
            clinician.update({
                "clinic_id": clinic.pk, "clinic_name": clinic.name,
                "branch_id": branch.pk, "branch_name": branch.name,
            })
            if grant:
                clinician["assisted_grant_id"] = grant.pk
            clinical_snapshot = {
                "presenting_complaint": assessment.presenting_complaint,
                "ocular_history": assessment.ocular_history,
                "anterior_eye_findings": assessment.anterior_eye_findings,
                "fundus_findings": assessment.fundus_findings,
                "visual_field_summary": assessment.visual_field_summary,
                "tonometry_summary": assessment.tonometry_summary,
                "structured_findings": assessment.structured_findings,
                "findings_catalogue_version": OCULAR_FINDINGS_VERSION,
                "structured_findings_lines": list(ocular_findings_lines(assessment.structured_findings)),
                "impression": assessment.impression,
                "management_plan": assessment.management_plan,
                "management_outcome": assessment.management_outcome,
                "report_layout": assessment.report_layout,
                "selected_fundus_upload_ids": list(assessment.selected_fundus_upload_ids or []),
                "selected_ocular_investigation_ids": list(assessment.selected_ocular_investigation_ids or []),
                "attachment_captions": dict(assessment.attachment_captions or {}),
            }
            if assessment.report_status == "returned_to_clinic" and assessment.current_version_id:
                clinical_snapshot["source_version_id"] = assessment.current_version_id
                clinical_snapshot["correction_reason"] = assessment.ops_review_note
            if amendment_draft:
                issued_snapshot = assessment.current_version.clinical_snapshot
                if all(issued_snapshot.get(key) == value for key, value in clinical_snapshot.items()):
                    raise ValidationError("Save a clinical correction before signing an amendment.")
                clinical_snapshot.update({
                    "source_version_id": assessment.current_version_id,
                    "amendment_request_id": assessment.amendment_request_id,
                    "correction_reason": assessment.amendment_request.metadata["reason"],
                })
            checksum = hashlib.sha256(
                json.dumps({"clinical": clinical_snapshot, "clinician": clinician}, sort_keys=True, default=str).encode("utf-8")
            ).hexdigest()
            now = timezone.now()
            version = OcularDiagnosticAssessmentVersion.objects.create(
                assessment=assessment,
                version_number=assessment.versions.count() + 1,
                clinical_snapshot=clinical_snapshot,
                clinician_snapshot=clinician,
                checksum_sha256=checksum,
                signed_by=self.request.user,
                signed_at=now,
            )
            if amendment_draft:
                from copy import copy
                from reports.audience_artifacts import store_pdf_artifacts

                rendering = copy(assessment)
                rendering.current_version = version
                rendering.completed_at = now
                documents = {
                    audience: build_ocular_report_pdf(rendering, audience=audience, enhanced=True)
                    for audience in ("patient", "clinician")
                }
                path = f"clinical-documents/ocular-reports/encounter-{encounter.pk}/v{version.version_number}"
                artifacts = store_pdf_artifacts(path, documents)
                OcularDiagnosticAssessmentVersion.objects.filter(pk=version.pk).update(audience_artifacts=artifacts)
                assessment.amendment_candidate = version
                assessment.save(update_fields=["amendment_candidate", "updated_at"])
                return
            requires_ops = bool(getattr(encounter, "hospital_referral_id", None))
            assessment.completed_at = now
            assessment.completed_by = self.request.user
            assessment.signed_at = now
            assessment.signed_by = self.request.user
            assessment.signer_snapshot = clinician
            assessment.current_version = version
            assessment.ops_review_note = ""
            if requires_ops:
                assessment.report_status = "awaiting_ops"
                assessment.submitted_to_ops_at = now
                assessment.submitted_to_ops_by = self.request.user
                assessment.issued_at = None
                assessment.issued_by = None
            else:
                assessment.report_status = "issued"
                assessment.issued_at = now
                assessment.issued_by = self.request.user
                assessment.submitted_to_ops_at = None
                assessment.submitted_to_ops_by = None
            assessment.save(update_fields=[
                "completed_at", "completed_by", "signed_at", "signed_by",
                "signer_snapshot", "current_version", "report_status",
                "submitted_to_ops_at", "submitted_to_ops_by", "ops_review_note",
                "issued_at", "issued_by", "updated_at",
            ])
            from reports.audience_artifacts import store_pdf_artifacts

            documents = {
                audience: build_ocular_report_pdf(assessment, audience=audience, enhanced=True)
                for audience in ("patient", "clinician")
            }
            path = f"clinical-documents/ocular-reports/encounter-{encounter.pk}/v{version.version_number}"
            artifacts = store_pdf_artifacts(path, documents)
            OcularDiagnosticAssessmentVersion.objects.filter(pk=version.pk).update(audience_artifacts=artifacts)
            record_patient_event(
                patient=encounter.patient,
                event_key=f"encounter:{encounter.pk}:ocular-report-signed:v{version.version_number}",
                category="encounter", event_type="ocular_report_signed",
                title="Ocular report signed",
                description=(
                    "Ocular report signed and submitted for Ops review." if requires_ops
                    else "Ocular report signed and issued directly by the clinic."
                ),
                source_type="encounter", source_id=encounter.pk,
                encounter_id=encounter.encounter_id, actor=self.request.user,
                organization=clinic, visibility="clinic_ops",
                metadata={"version": version.version_number, "report_status": assessment.report_status},
            )

        assessment.refresh_from_db()
        if had_ai_review and (
            assessment.impression != previous_impression
            or assessment.management_plan != previous_management
        ):
            record_patient_event(
                patient=assessment.encounter.patient,
                event_key=(
                    f"encounter:{assessment.encounter.pk}:ocular-amendment:"
                    f"{timezone.now().timestamp()}"
                ),
                category="encounter",
                event_type="ocular_assessment_amended_after_ai_review",
                title="Ocular assessment amended after AI review",
                description=(
                    "The clinician amended the clinical impression or management "
                    "plan after the one-time AI review."
                ),
                source_type="encounter",
                source_id=assessment.encounter.pk,
                encounter_id=assessment.encounter.encounter_id,
                actor=self.request.user,
                organization=clinic,
                visibility="clinic_ops",
                metadata={
                    "previous_impression": previous_impression,
                    "previous_management_plan": previous_management,
                    "new_impression": assessment.impression,
                    "new_management_plan": assessment.management_plan,
                },
            )
        if complete:
            assessment.encounter.update_status_from_related_records()
        if grant:
            audit_assisted_access(grant, self.request.user, "ocular_report_signed" if complete else "ocular_draft_saved",
                                  encounter_id=encounter.pk, report_id=assessment.pk,
                                  version_id=assessment.current_version_id, revision=assessment.updated_at.isoformat())


class OcularDiagnosticAssessmentOpsReviewView(APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request, encounter_id):
        if not has_internal_ops_authority(request.user):
            raise PermissionDenied("Exact Sentinel Ops authority is required.")
        assessment = get_object_or_404(
            OcularDiagnosticAssessment.objects.select_for_update(of=("self",)).select_related(
                "encounter__patient__assigned_clinic", "encounter__hospital_referral", "current_version"
            ),
            encounter_id=encounter_id,
        )
        if not assessment.encounter.hospital_referral_id:
            return Response({"detail": "Clinic-direct ocular reports do not require Ops review."}, status=400)
        if assessment.report_status != "awaiting_ops" or not assessment.current_version_id:
            return Response({"detail": "Only a signed ocular report awaiting Ops review can be reviewed."}, status=409)
        decision = str(request.data.get("decision") or "").strip().lower()
        note = str(request.data.get("note") or "").strip()
        if decision not in {"approve", "return"}:
            return Response({"detail": "Decision must be approve or return."}, status=400)
        if (decision == "approve" and assessment.signed_by_id == request.user.pk
                and assessment.current_version.clinician_snapshot.get("assisted_grant_id")):
            raise PermissionDenied("An assisted report signer cannot also approve the hospital report.")
        now = timezone.now()
        assessment.ops_reviewed_at = now
        assessment.ops_reviewed_by = request.user
        assessment.ops_review_note = note
        if decision == "approve":
            assessment.report_status = "issued"
            assessment.issued_at = now
            assessment.issued_by = request.user
            event_type = "ocular_report_ops_approved"
            title = "Ocular report approved by Ops"
        else:
            if not note:
                return Response({"detail": "A return note is required."}, status=400)
            assessment.report_status = "returned_to_clinic"
            assessment.completed_at = None
            assessment.completed_by = None
            assessment.issued_at = None
            assessment.issued_by = None
            event_type = "ocular_report_returned"
            title = "Ocular report returned for correction"
        assessment.save(update_fields=[
            "report_status", "ops_reviewed_at", "ops_reviewed_by", "ops_review_note",
            "completed_at", "completed_by", "issued_at", "issued_by", "updated_at",
        ])
        record_patient_event(
            patient=assessment.encounter.patient,
            event_key=f"encounter:{assessment.encounter.pk}:ocular-ops:{assessment.current_version_id}:{decision}",
            category="encounter", event_type=event_type, title=title,
            description=note or title, source_type="encounter",
            source_id=assessment.encounter.pk, encounter_id=assessment.encounter.encounter_id,
            actor=request.user, organization=assessment.encounter.patient.assigned_clinic,
            visibility="clinic_ops", metadata={"decision": decision, "version_id": assessment.current_version_id},
        )
        assessment.encounter.update_status_from_related_records()
        return Response(OcularDiagnosticAssessmentSerializer(assessment, context={"request": request}).data)


class OcularDiagnosticAssessmentCorrectionView(OcularDiagnosticAssessmentDetailView):
    http_method_names = ["post", "options"]

    @transaction.atomic
    def post(self, request, encounter_id):
        from ops.models import OpsAuditLog

        assessment = get_object_or_404(
            self.get_queryset().select_for_update(of=("self",)), encounter_id=encounter_id,
        )
        encounter = assessment.encounter
        clinic = encounter.patient.assigned_clinic
        branch = encounter.service_branch or encounter.patient.assigned_branch
        if not exact_clinical_authority(request.user) or not branch or not request.user.branch_access.filter(
            branch__organization=clinic,
        ).filter(Q(branch=branch) | Q(has_all_branch_access=True)).exists():
            raise PermissionDenied("Clinical authority for the encounter branch is required.")
        inputs = serializers.Serializer(data=request.data)
        inputs.fields["reason"] = serializers.CharField(max_length=1000, required=False)
        inputs.fields["expected_version"] = serializers.IntegerField(min_value=1)
        inputs.fields["request_amendment"] = serializers.BooleanField(required=False, default=False)
        inputs.fields["open_approved_amendment"] = serializers.BooleanField(required=False, default=False)
        inputs.fields["withdraw_amendment"] = serializers.BooleanField(required=False, default=False)
        inputs.fields["amendment_request_id"] = serializers.IntegerField(min_value=1, required=False)
        inputs.is_valid(raise_exception=True)
        reason = inputs.validated_data.get("reason")
        version = assessment.current_version
        if not version or version.pk != inputs.validated_data["expected_version"]:
            return Response({"detail": "The report version changed. Reload before correcting."}, status=409)
        amendments = amendment_requests("ocular", assessment.pk, encounter, version.pk)
        if inputs.validated_data["withdraw_amendment"]:
            request_id = inputs.validated_data.get("amendment_request_id")
            if not reason or not request_id:
                return Response({"detail": "A withdrawal reason and amendment request ID are required."}, status=400)
            amendment = get_object_or_404(amendments, pk=request_id)
            decision = amendment_decision(amendment)
            if assessment.report_status != "issued" or (decision and decision.metadata["decision"] == "rejected"):
                return Response({"detail": "Only an open amendment can be withdrawn."}, status=409)
            if amendment.actor_id != request.user.pk:
                raise PermissionDenied("Only the requesting clinician can withdraw this amendment.")
            if assessment.amendment_request_id:
                opened = PatientTimelineEvent.objects.filter(event_key=f"ocular-amendment-opened:{amendment.pk}").first()
                if not opened or assessment.amendment_request_id != amendment.pk:
                    return Response({"detail": "The original draft baseline is unavailable for this amendment."}, status=409)
                baseline = opened.metadata["draft_baseline"]
                for field, value in baseline.items():
                    setattr(assessment, field, value)
                assessment.amendment_candidate = None
                assessment.amendment_request = None
                assessment.save(update_fields=[*baseline, "amendment_candidate", "amendment_request", "updated_at"])
            event = withdraw_amendment(amendment=amendment, actor=request.user, reason=reason)
            if event.metadata["reason"] != reason:
                return Response({"detail": "A different withdrawal is already recorded."}, status=409)
            return Response(self.get_serializer(assessment).data)
        if inputs.validated_data["open_approved_amendment"]:
            amendment = amendments.first()
            decision = amendment_decision(amendment) if amendment else None
            if assessment.report_status != "issued" or not decision or decision.metadata["decision"] != "approved" or amendment_withdrawal(amendment):
                return Response({"detail": "An approved amendment for this issued version is required."}, status=409)
            if not version.audience_artifacts:
                return Response({"detail": "The original signed artifacts must be bound before an amendment can open."}, status=409)
            if not assessment.amendment_request_id:
                baseline = {
                    name: getattr(assessment, name)
                    for name, field in self.get_serializer(assessment).fields.items()
                    if not field.read_only
                }
                record_patient_event(
                    patient=encounter.patient, event_key=f"ocular-amendment-opened:{amendment.pk}",
                    category="report", event_type="ocular_amendment_opened", title="Ocular amendment draft opened",
                    source_type="ocular_report", source_id=assessment.pk, encounter_id=encounter.encounter_id,
                    actor=request.user, organization=clinic, visibility="clinic_ops",
                    metadata={"draft_baseline": baseline},
                )
                assessment.amendment_request = amendment
                assessment.save(update_fields=["amendment_request", "updated_at"])
            return Response(self.get_serializer(assessment).data)
        if not reason:
            return Response({"detail": "A correction reason is required."}, status=400)
        requires_formal_review = (
            encounter.hospital_referral_id or not version.audience_artifacts
            or patient_version_distributed(encounter, "ocular", version.pk)
            or OpsAuditLog.objects.filter(
                action="clean_report_accessed", entity_type="ocular_report",
                entity_id=str(assessment.pk), metadata__report_version_id=version.pk,
            ).exists()
        )
        if inputs.validated_data["request_amendment"]:
            if assessment.report_status != "issued":
                return Response({"detail": "Formal amendment applies to an issued report."}, status=409)
            if not requires_formal_review:
                return Response({"detail": "Open a correction draft for this unaccessed report."}, status=409)
            amendment = request_formal_amendment(
                report_kind="ocular", report_id=assessment.pk, encounter=encounter, version=version,
                actor=request.user, reason=reason,
            )
            return Response({"amendment_request_id": amendment.pk}, status=202)
        if assessment.report_status != "issued" or requires_formal_review:
            return Response({"detail": "This version requires formal amendment review."}, status=409)
        assessment.report_status = "returned_to_clinic"
        assessment.ops_review_note = reason
        assessment.completed_at = None
        assessment.completed_by = None
        assessment.save(update_fields=["report_status", "ops_review_note", "completed_at", "completed_by", "updated_at"])
        encounter.update_status_from_related_records()
        record_patient_event(
            patient=encounter.patient, encounter_id=encounter.encounter_id,
            event_key=f"encounter:{encounter.pk}:ocular-correction:v{version.version_number}",
            category="encounter", event_type="ocular_correction_opened",
            title="Ocular report correction opened",
            source_type="ocular_report", source_id=assessment.pk,
            actor=request.user, organization=clinic, visibility="clinic_ops",
            metadata={"version": version.version_number, "reason": reason},
        )
        return Response(self.get_serializer(assessment).data)


class OcularDiagnosticAssessmentPDFView(APIView):
    @transaction.atomic
    def get(self, request, encounter_id, grant_id=None):
        grant = None
        preview_requested = request.query_params.get("preview") == "1"
        if grant_id is not None:
            grant, _, _ = require_assisted_reporting(request.user, grant_id, encounter_id,
                                                     action="draft" if preview_requested else "read")
            org = grant.branch.organization
        else:
            org = get_user_clinic(request.user)
        if not org or org.organization_type != "clinic":
            raise PermissionDenied("You are not linked to a clinic.")
        assessment = OcularDiagnosticAssessment.objects.select_for_update(of=("self",)).select_related(
            "encounter", "encounter__patient",
            "encounter__patient__assigned_clinic", "completed_by",
        ).filter(
            encounter_id=encounter_id,
            encounter__patient__assigned_clinic=org,
        ).first()
        if not assessment:
            raise PermissionDenied("Ocular assessment not found for this clinic.")
        from reports.audience_artifacts import read_pdf_artifact
        from reports.distribution import audit_clean_pdf_access, financial_clean_pdf_ready

        encounter = assessment.encounter
        branch_ids = accessible_branch_ids(request.user, org)
        branch_id = encounter.service_branch_id or encounter.patient.assigned_branch_id
        if not grant and branch_id and branch_ids is not None and branch_id not in branch_ids:
            raise PermissionDenied("Ocular assessment not found for this branch.")
        audience = request.query_params.get("report_format", "clinician")
        if audience not in {"patient", "clinician"}:
            return Response({"detail": "Report format must be patient or clinician."}, status=400)
        version = assessment.current_version
        previous_version = request.query_params.get("superseded_version")
        if grant:
            if previous_version is not None or (not preview_requested and audience != "clinician"):
                raise PermissionDenied("Assisted access only permits an issued clinician report or an authorised draft preview.")
            if preview_requested:
                if assessment.report_status not in {"draft", "returned_to_clinic"} or assessment.amendment_request_id:
                    raise PermissionDenied("This assisted preview applies to editable drafts.")
                require_assisted_evidence(assessment, grant)
            elif not version or not version.audience_artifacts:
                return Response({"detail": "No issued clinician artifact is available."}, status=409)
            elif (version.clinician_snapshot.get("clinic_id") != grant.branch.organization_id
                  or version.clinician_snapshot.get("branch_id") != grant.branch_id):
                raise PermissionDenied("The signed report is outside this assisted clinic and branch.")
        if previous_version is not None:
            if not exact_clinical_authority(request.user):
                raise PermissionDenied("Clinical authority is required to access superseded reports.")
            if not version or assessment.report_status != "issued" or not financial_clean_pdf_ready(encounter):
                return Response({"detail": "Superseded reports are available after replacement release clearance."}, status=409)
            version_id = serializers.IntegerField(min_value=1).run_validation(previous_version)
            source = get_object_or_404(assessment.versions, pk=version_id, version_number__lt=version.version_number)
            if source.clinical_snapshot.get("amendment_request_id") and not PatientTimelineEvent.objects.filter(
                event_key=f"ocular-amendment-candidate:{source.pk}", metadata__decision="issued",
            ).exists():
                raise Http404("Issued historical version not found.")
            try:
                content = read_pdf_artifact(source.audience_artifacts[audience])
            except (ValidationError, KeyError):
                return Response({"detail": "The signed historical PDF is unavailable."}, status=409)
            audit_clean_pdf_access(
                actor=request.user, report_kind="ocular_report", report_id=assessment.pk,
                version_id=source.pk, audience=audience, context="superseded_clinical_audit",
            )
            response = HttpResponse(content, content_type="application/pdf")
            response["Content-Disposition"] = f'inline; filename="{encounter.encounter_id}-v{source.version_number}-superseded-{audience}.pdf"'
            response["Cache-Control"] = "private, no-store"
            return response
        if preview_requested and (
            assessment.report_status in {"draft", "returned_to_clinic"}
            or (assessment.amendment_request_id and not assessment.amendment_candidate_id)
        ):
            assessment.current_version = None
            assessment.signer_snapshot = {}
            assessment.signed_at = assessment.completed_at = None
            assessment.completed_by = None
            content = build_ocular_report_pdf(assessment, audience=audience, draft=True, enhanced=True)
            if grant:
                if audience == "clinician":
                    request.session[f"assisted-ocular-preview:{grant.pk}:{assessment.pk}"] = ocular_preview_revision(assessment, request.user)
            else:
                request.session[f"ocular_preview:{assessment.pk}"] = ocular_preview_revision(assessment, request.user)
        elif version and version.audience_artifacts:
            if assessment.report_status != "issued" or not financial_clean_pdf_ready(encounter):
                return Response({"detail": "Signed report distribution is awaiting release clearance."}, status=409)
            try:
                content = read_pdf_artifact(version.audience_artifacts[audience])
            except (ValidationError, KeyError):
                return Response({"detail": "The signed PDF is unavailable."}, status=409)
            audit_clean_pdf_access(
                actor=request.user, report_kind="ocular_report", report_id=assessment.pk,
                version_id=version.pk, audience=audience, context="assisted_clinic" if grant else "internal",
            )
        elif assessment.completed_at or version:
            if audience == "patient":
                return Response({"detail": "This legacy report has no signed patient PDF."}, status=409)
            content = build_ocular_report_pdf(assessment)
        else:
            content = build_ocular_report_pdf(assessment, audience=audience, draft=True, enhanced=True)
        response = HttpResponse(
            content,
            content_type="application/pdf",
        )
        response["Content-Disposition"] = (
            f'inline; filename="{assessment.encounter.encounter_id}-ocular-{audience}-report.pdf"'
        )
        response["Cache-Control"] = "private, no-store"
        if grant:
            audit_assisted_access(grant, request.user, "ocular_draft_previewed" if preview_requested else "ocular_pdf_accessed",
                                  encounter_id=encounter_id, report_id=assessment.pk, audience=audience,
                                  version_id=None if preview_requested else version.pk,
                                  revision=assessment.updated_at.isoformat())
        return response


def allowed_investigation_types_for_encounter(encounter):
    """Return encounter-level investigation types permitted by the active clinical portfolio.

    Existing investigations remain encounter records even if the service package later changes.
    Fundus photography continues to use the dedicated fundus upload workflow.
    """
    allowed = set()
    if encounter.includes_diabetic_screening:
        allowed.update({"oct", "other"})
    if encounter.includes_eye_health_screening:
        allowed.update({"visual_field", "oct", "other"})
    if encounter.includes_ocular_diagnostics:
        allowed.update({"visual_field", "oct", "anterior_segment", "other"})
    return allowed


def encounter_supports_additional_investigations(encounter):
    return bool(allowed_investigation_types_for_encounter(encounter))


class OcularInvestigationListCreateView(generics.ListCreateAPIView):
    serializer_class = OcularInvestigationSerializer
    parser_classes = [MultiPartParser, FormParser]

    def _encounter(self):
        org = get_user_clinic(self.request.user)
        if not org or org.organization_type != "clinic":
            raise PermissionDenied("You are not linked to a clinic.")
        encounter = ScreeningEncounter.objects.filter(
            pk=self.kwargs["encounter_id"],
            patient__assigned_clinic=org,
        ).first()
        if not encounter or not encounter_supports_additional_investigations(encounter):
            raise PermissionDenied(
                "This assessment portfolio does not support additional ocular investigations."
            )
        branch = encounter.service_branch or encounter.patient.assigned_branch
        if not branch or not (
            self.request.user.branch_access.filter(branch=branch).exists()
            or self.request.user.branch_access.filter(
                branch__organization=org, has_all_branch_access=True,
            ).exists()
        ):
            raise PermissionDenied("You do not have access to this encounter branch.")
        return encounter

    def get_queryset(self):
        return OcularInvestigation.objects.filter(
            encounter=self._encounter()
        ).select_related("uploaded_by")

    def perform_create(self, serializer):
        from uploads.private_uploads import delete_private_object, save_private_upload

        encounter = self._encounter()
        investigation_type = serializer.validated_data.get("investigation_type")
        allowed_types = allowed_investigation_types_for_encounter(encounter)
        if investigation_type not in allowed_types:
            raise PermissionDenied(
                "This investigation type is not available for the current assessment portfolio."
            )
        uploaded_file = serializer.validated_data["file"]
        organization = encounter.originating_organization or encounter.patient.assigned_clinic
        branch = encounter.service_branch or encounter.patient.assigned_branch
        private = save_private_upload(uploaded_file, category="investigations")
        serializer.validated_data.pop("file")
        try:
            serializer.save(
                encounter=encounter, file="", storage_kind="private_clinical",
                private_object_key=private["key"], content_sha256=private["sha256"],
                asset_organization=organization, asset_branch=branch,
                investigation_id=f"INV-{uuid.uuid4().hex[:10].upper()}",
                original_filename=uploaded_file.name,
                uploaded_by=self.request.user,
            )
        except Exception:
            delete_private_object(private["key"])
            raise


class OcularInvestigationDetailView(generics.RetrieveDestroyAPIView):
    serializer_class = OcularInvestigationSerializer

    def get_queryset(self):
        org = get_user_clinic(self.request.user)
        if not org or org.organization_type != "clinic":
            return OcularInvestigation.objects.none()
        # Investigation records belong to the encounter and remain accessible to the
        # owning clinic even if the service package is subsequently corrected.
        return OcularInvestigation.objects.filter(
            encounter__patient__assigned_clinic=org,
        )

    @transaction.atomic
    def perform_destroy(self, instance):
        if instance.encounter.ocular_ai_reviews.exists():
            raise PermissionDenied(
                "This investigation is part of an AI review audit record "
                "and cannot be deleted."
            )
        key = instance.private_object_key if instance.storage_kind == "private_clinical" else ""
        record_encounter_asset_removal(
            instance.encounter, asset_id=instance.pk, asset_kind="ocular_investigation", actor=self.request.user,
        )
        instance.delete()
        if key:
            from uploads.private_uploads import delete_private_object
            transaction.on_commit(lambda: delete_private_object(key), robust=True)


class OcularInvestigationContentView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        from uploads.access import can_access_clinical_asset

        investigation = get_object_or_404(
            OcularInvestigation.objects.select_related(
                "asset_organization", "asset_branch", "encounter__patient__assigned_clinic",
                "encounter__patient__assigned_branch", "encounter__hospital_referral__report",
            ), pk=pk,
        )
        organization = (
            investigation.asset_organization
            or investigation.encounter.originating_organization
            or investigation.encounter.patient.assigned_clinic
        )
        branch = (
            investigation.asset_branch
            or investigation.encounter.service_branch
            or investigation.encounter.patient.assigned_branch
        )
        if not can_access_clinical_asset(
            request.user, encounter=investigation.encounter,
            organization=organization, branch=branch,
        ):
            raise PermissionDenied("You do not have access to this investigation.")
        return investigation_content_response(investigation)


def investigation_content_response(investigation):
    from encounters.clinical_assets import open_ocular_investigation

    name = investigation.private_object_key or investigation.file.name
    content_type = (
        "application/pdf" if name.lower().endswith(".pdf")
        else "image/png" if name.lower().endswith(".png")
        else "image/jpeg"
    )
    response = FileResponse(
        open_ocular_investigation(investigation),
        content_type=content_type,
    )
    response["Cache-Control"] = "private, no-store, max-age=0"
    response["Pragma"] = "no-cache"
    response["X-Content-Type-Options"] = "nosniff"
    response["Content-Disposition"] = "inline"
    return response


class OcularAIReviewListCreateView(APIView):
    def _encounter(self, request, encounter_id):
        org = get_user_clinic(request.user)
        if not org or org.organization_type != "clinic":
            raise PermissionDenied("You are not linked to a clinic.")
        encounter = ScreeningEncounter.objects.select_related(
            "patient", "ocular_assessment"
        ).filter(
            pk=encounter_id,
            patient__assigned_clinic=org,
        ).first()
        if not encounter or not encounter.includes_ocular_diagnostics:
            raise PermissionDenied(
                "This encounter does not include ocular diagnostics."
            )
        return encounter

    def get(self, request, encounter_id):
        encounter = self._encounter(request, encounter_id)
        clinic = get_user_clinic(request.user)
        reviews = encounter.ocular_ai_reviews.select_related(
            "requested_by", "decided_by"
        )
        amount, pricing_rule = ocular_ai_price_for(clinic, encounter)
        free_available = clinic_has_free_ocular_ai_review(clinic)
        clinical_ai_consent = latest_valid_consent(
            encounter, "ai_clinical_review"
        )
        training_consent = latest_valid_consent(encounter, "ai_training")
        return Response({
            "reviews": OcularAIReviewSerializer(reviews, many=True).data,
            "pricing": {
                "amount": str(amount),
                "currency": "NGN",
                "one_review_per_encounter": True,
                "free_review_available": free_available,
                "amount_due": "0.00" if free_available else str(amount),
                "pricing_source": "contract" if pricing_rule else "default",
            },
            "consent": {
                "clinical_ai_review_granted": bool(clinical_ai_consent),
                "ai_training_granted": bool(training_consent),
                "ai_training_optional": True,
            },
        })

    def post(self, request, encounter_id):
        encounter = self._encounter(request, encounter_id)
        assessment = encounter.ocular_assessment
        if not assessment.completed_at:
            return Response(
                {
                    "detail": (
                        "Complete and lock the optometrist's clinical "
                        "impression and management plan before AI review."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        investigations = list(encounter.ocular_investigations.all())
        fundus_images = list(encounter.image_uploads.filter(image_type="fundus"))
        if not investigations and not fundus_images:
            return Response(
                {
                    "detail": (
                        "Upload at least one fundus photograph or additional "
                        "ocular investigation first."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        clinical_ai_consent = latest_valid_consent(
            encounter, "ai_clinical_review"
        )
        training_consent = latest_valid_consent(encounter, "ai_training")
        if not clinical_ai_consent:
            return Response(
                {
                    "detail": (
                        "A current, granted AI Clinical Review consent is "
                        "required before any charge or external processing."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        if request.data.get("privacy_confirmed") is not True:
            return Response(
                {
                    "detail": (
                        "Confirm that every selected file has been checked and "
                        "contains no visible patient name, date of birth, patient "
                        "number, contact detail, or other identifying label."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        clinic = get_user_clinic(request.user)
        try:
            with transaction.atomic():
                clinic = type(clinic).objects.select_for_update().get(pk=clinic.pk)
                if not allows_ocular_openai(clinic.pk):
                    raise PermissionDenied("External AI is not authorised for this clinic.")
                locked_encounter = ScreeningEncounter.objects.select_for_update().get(
                    pk=encounter.pk
                )
                existing = locked_encounter.ocular_ai_reviews.first()
                if existing:
                    return Response(
                        {
                            "detail": (
                                "This encounter has already used its one-time "
                                "Sentinel AI Clinical Review."
                            ),
                            "review": OcularAIReviewSerializer(existing).data,
                        },
                        status=status.HTTP_409_CONFLICT,
                    )
                contracted_fee, pricing_rule = ocular_ai_price_for(
                    clinic, locked_encounter
                )
                is_free = clinic_has_free_ocular_ai_review(clinic)
                fee = Decimal("0.00") if is_free else contracted_fee
                review_id = f"OAI-{uuid.uuid4().hex[:10].upper()}"
                deidentified_reference = f"REV-{uuid.uuid4().hex.upper()}"
                charge = None
                if not is_free:
                    wallet = OrganizationWallet.objects.select_for_update().filter(
                        organization=clinic,
                        currency="NGN",
                        is_active=True,
                    ).first()
                    if not wallet:
                        return Response(
                            {"detail": "This clinic has no active NGN wallet."},
                            status=status.HTTP_402_PAYMENT_REQUIRED,
                        )
                    if wallet.spendable_balance < fee:
                        return Response(
                            {
                                "detail": (
                                    "Insufficient clinic wallet balance. Fund the "
                                    "wallet through the existing Paystack flow, then retry."
                                ),
                                "required_amount": str(fee),
                                "currency": "NGN",
                                "available_amount": str(wallet.spendable_balance),
                            },
                            status=status.HTTP_402_PAYMENT_REQUIRED,
                        )
                    charge = WalletLedgerEntry.objects.create(
                        wallet=wallet,
                        entry_type=WalletLedgerEntry.EntryType.ADJUSTMENT,
                        available_delta=-fee,
                        reserved_delta=Decimal("0.00"),
                        currency="NGN",
                        idempotency_key=f"ocular-ai-review:{encounter.pk}:charge",
                        reference=review_id,
                        description="Sentinel AI Clinical Review",
                        metadata={
                            "service_type": "ocular_ai_review",
                            "encounter_id": encounter.encounter_id,
                            "one_review_per_encounter": True,
                            "pricing_rule_id": pricing_rule.pk if pricing_rule else None,
                        },
                        actor=request.user,
                    )
                review = OcularAIReview.objects.create(
                    review_id=review_id,
                    encounter=locked_encounter,
                    requested_by=request.user,
                    clinician_impression_snapshot=assessment.impression,
                    clinician_management_snapshot=assessment.management_plan,
                    provider="openai",
                    fee_amount=fee,
                    fee_currency="NGN",
                    payment_status="free" if is_free else "charged",
                    pricing_rule=pricing_rule,
                    charge_ledger_entry=charge,
                    clinical_ai_consent=clinical_ai_consent,
                    training_consent=training_consent,
                    consent_checked_at=timezone.now(),
                    privacy_verified_by=request.user,
                    privacy_verified_at=timezone.now(),
                    deidentified_review_reference=deidentified_reference,
                    transmitted_data_manifest={
                        "direct_identifiers_included": False,
                        "age_instead_of_date_of_birth": True,
                        "source_filenames_included": False,
                        "sentinel_patient_or_encounter_ids_included": False,
                        "image_metadata_removed": True,
                        "visible_identifiers_checked_by_clinician": True,
                        "investigation_count": len(investigations),
                        "linked_fundus_count": len(fundus_images),
                        "training_consent_granted": bool(training_consent),
                    },
                )
        except (IntegrityError, ValidationError):
            existing = encounter.ocular_ai_reviews.first()
            return Response(
                {
                    "detail": (
                        "This encounter has already used its one-time "
                        "Sentinel AI Clinical Review."
                    ),
                    "review": (
                        OcularAIReviewSerializer(existing).data if existing else None
                    ),
                },
                status=status.HTTP_409_CONFLICT,
            )
        try:
            result, api_response = run_ocular_ai_review(
                encounter,
                assessment,
                investigations,
                fundus_images,
                review.deidentified_review_reference,
            )
            agreement = result.get(
                "agreement_status", "insufficient_data"
            )
            allowed_agreements = {
                key for key, _ in OcularAIReview.AGREEMENT_CHOICES
            }
            if agreement not in allowed_agreements:
                agreement = "insufficient_data"
            review.status = "completed"
            review.model_version = getattr(api_response, "model", "") or ""
            review.suspected_conditions = result.get(
                "suspected_conditions", []
            )
            review.supporting_findings = result.get(
                "supporting_findings", []
            )
            review.differential_diagnoses = result.get(
                "differential_diagnoses", []
            )
            review.suggested_urgency = result.get(
                "suggested_urgency", ""
            )
            review.suggested_management = result.get(
                "suggested_management", ""
            )
            review.limitations = result.get("limitations", [])
            review.agreement_status = agreement
            review.disagreement_reasons = result.get(
                "disagreement_reasons", []
            )
            review.expert_review_required = bool(
                result.get("expert_review_required")
                or agreement == "material_disagreement"
            )
            review.raw_response_json = result
            review.completed_at = timezone.now()
        except Exception as exc:
            review.status = "failed"
            review.error_message = str(exc)
            review.agreement_status = "insufficient_data"
            review.expert_review_required = True
            review.completed_at = timezone.now()
            if review.payment_status == "free":
                review.payment_status = "free_failed"
            else:
                with transaction.atomic():
                    wallet = OrganizationWallet.objects.select_for_update().get(
                        pk=review.charge_ledger_entry.wallet_id
                    )
                    refund, _ = WalletLedgerEntry.objects.get_or_create(
                        idempotency_key=f"ocular-ai-review:{encounter.pk}:refund",
                        defaults={
                            "wallet": wallet,
                            "entry_type": WalletLedgerEntry.EntryType.REFUND,
                            "available_delta": fee,
                            "reserved_delta": Decimal("0.00"),
                            "currency": "NGN",
                            "related_entry": review.charge_ledger_entry,
                            "reference": review.review_id,
                            "description": "Refund: Sentinel AI Clinical Review failed",
                            "metadata": {
                                "service_type": "ocular_ai_review",
                                "encounter_id": encounter.encounter_id,
                            },
                            "actor": request.user,
                        },
                    )
                    review.refund_ledger_entry = refund
                    review.payment_status = "refunded"
        review.save()

        http_status = (
            status.HTTP_201_CREATED
            if review.status == "completed"
            else status.HTTP_503_SERVICE_UNAVAILABLE
        )
        return Response(
            OcularAIReviewSerializer(review).data,
            status=http_status,
        )


class OcularAIReviewDecisionView(APIView):
    def post(self, request, pk):
        org = get_user_clinic(request.user)
        if not org or org.organization_type != "clinic":
            raise PermissionDenied("You are not linked to a clinic.")
        review = OcularAIReview.objects.filter(
            pk=pk,
            encounter__patient__assigned_clinic=org,
        ).first()
        if not review:
            return Response(status=status.HTTP_404_NOT_FOUND)
        decision = (request.data.get("decision") or "").strip()
        allowed = {"accepted", "modified", "rejected"}
        if decision not in allowed:
            return Response(
                {"detail": "Choose accepted, modified, or rejected."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        notes = (request.data.get("notes") or "").strip()
        if decision in {"modified", "rejected"} and not notes:
            return Response(
                {"detail": "Decision notes are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        review.clinician_decision = decision
        review.clinician_decision_notes = notes
        review.decided_by = request.user
        review.decided_at = timezone.now()
        review.save(update_fields=[
            "clinician_decision", "clinician_decision_notes",
            "decided_by", "decided_at",
        ])
        return Response(OcularAIReviewSerializer(review).data)
