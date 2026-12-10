from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.urls import reverse
from rest_framework import serializers, status
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from audit.models import PatientTimelineEvent
from audit.services import record_patient_event
from encounters.models import OcularDiagnosticAssessment
from encounters.serializers import OcularDiagnosticAssessmentSerializer
from reports.amendments import (
    amendment_decision, amendment_requests, amendment_withdrawal, can_decide_amendment,
    has_amendment_review_authority, record_amendment_decision,
)
from reports.models import EyeHealthScreeningReport, HistoricalReportDocument, StructuredReport
from reports.distribution import financial_clean_pdf_ready
from reports.audience_artifacts import read_pdf_artifact
from django.core.exceptions import ValidationError
from django.http import HttpResponse
from reports.permissions import has_internal_ops_authority
from reports.serializers import EyeHealthScreeningReportSerializer


def _require_ops(request):
    if not has_internal_ops_authority(request.user):
        return Response({"detail": "Exact Sentinel Ops authority is required."}, status=status.HTTP_403_FORBIDDEN)
    return None


def _patient_name(patient):
    return " ".join(part for part in [patient.first_name, patient.last_name] if part).strip() or patient.patient_id


def _referral(encounter):
    return getattr(encounter, "hospital_referral", None)


def _amendment_summary(amendment, user, signer_id):
    if not amendment:
        return None
    decision = amendment_decision(amendment)
    withdrawal = amendment_withdrawal(amendment)
    outcome = withdrawal or decision
    return {
        "id": amendment.pk,
        "version": amendment.metadata["version"],
        "version_id": amendment.metadata["version_id"],
        "reason": amendment.metadata["reason"],
        "requested_at": amendment.occurred_at,
        "requested_by": (amendment.actor.get_full_name() or amendment.actor.get_username()) if amendment.actor else "",
        "decision": "withdrawn" if withdrawal else decision.metadata["decision"] if decision else None,
        "decision_reason": outcome.metadata["reason"] if outcome else None,
        "can_decide": not outcome and can_decide_amendment(user, amendment, signer_id),
    }


def _row(kind, object_id, encounter, status_value, submitted_at, signer_snapshot=None):
    patient = encounter.patient
    referral = _referral(encounter)
    clinic = patient.assigned_clinic
    hospital = referral.source_hospital if referral else None
    return {
        "kind": kind,
        "id": object_id,
        "encounter_id": encounter.id,
        "encounter_reference": encounter.encounter_id,
        "programme": encounter.programme,
        "patient_id": patient.id,
        "patient_reference": patient.patient_id,
        "patient_name": _patient_name(patient),
        "clinic_id": clinic.id if clinic else None,
        "clinic_name": clinic.name if clinic else "",
        "hospital_id": hospital.id if hospital else None,
        "hospital_name": hospital.name if hospital else "",
        "status": status_value,
        "submitted_at": submitted_at,
        "signer_snapshot": signer_snapshot or {},
    }


class OpsClinicalReportQueueView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        denied = _require_ops(request)
        if denied:
            return denied
        requested_status = (request.query_params.get("status") or "awaiting_ops").strip()
        search = (request.query_params.get("search") or "").strip()
        ordering = (request.query_params.get("ordering") or "-submitted_at").strip()
        rows = []

        diabetic = StructuredReport.objects.select_related(
            "encounter__patient__assigned_clinic",
            "encounter__hospital_referral__source_hospital",
            "clinical_responsibility",
        )
        if requested_status == "amendment_review":
            diabetic = diabetic.filter(amendment_candidate__isnull=False)
        elif requested_status != "all":
            diabetic_status = "submitted_to_ops" if requested_status == "awaiting_ops" else requested_status
            diabetic = diabetic.filter(report_status=diabetic_status)
        if search:
            diabetic = diabetic.filter(
                Q(report_id__icontains=search)
                | Q(patient__patient_id__icontains=search)
                | Q(patient__first_name__icontains=search)
                | Q(patient__last_name__icontains=search)
                | Q(encounter__encounter_id__icontains=search)
            )
        for report in diabetic.order_by("-submitted_to_ops_at", "-created_at")[:500]:
            responsibility = getattr(report, "clinical_responsibility", None)
            signer = {
                "display_name": getattr(responsibility, "clinician_name", "") if responsibility else "",
                "professional_role": getattr(responsibility, "professional_role", "") if responsibility else "",
                "registration_number": getattr(responsibility, "registration_number", "") if responsibility else "",
            }
            row = _row("diabetic", report.id, report.encounter, report.report_status, report.submitted_to_ops_at, signer)
            row["amendment_awaiting_review"] = bool(report.amendment_candidate_id)
            rows.append(row)

        eye_health = EyeHealthScreeningReport.objects.select_related(
            "encounter__patient__assigned_clinic",
            "encounter__hospital_referral__source_hospital",
            "finalized_version",
        )
        if requested_status == "amendment_review":
            eye_health = eye_health.filter(amendment_candidate__isnull=False)
        elif requested_status != "all":
            eye_status = (
                EyeHealthScreeningReport.ReviewStatus.AWAITING_OPS if requested_status == "awaiting_ops"
                else requested_status
            )
            if requested_status == "issued":
                eye_health = eye_health.filter(issued_at__isnull=False, status=EyeHealthScreeningReport.Status.FINALIZED)
            else:
                eye_health = eye_health.filter(review_status=eye_status)
        if search:
            eye_health = eye_health.filter(
                Q(encounter__encounter_id__icontains=search)
                | Q(encounter__patient__patient_id__icontains=search)
                | Q(encounter__patient__first_name__icontains=search)
                | Q(encounter__patient__last_name__icontains=search)
            )
        for report in eye_health.order_by("-submitted_to_ops_at", "-created_at")[:500]:
            signer = report.finalized_version.clinician_snapshot if report.finalized_version_id else {}
            visible_status = "issued" if report.issued_at and report.status == EyeHealthScreeningReport.Status.FINALIZED else report.review_status
            row = _row("eye_health", report.id, report.encounter, visible_status, report.submitted_to_ops_at, signer)
            row["amendment_awaiting_review"] = bool(report.amendment_candidate_id)
            rows.append(row)

        ocular = OcularDiagnosticAssessment.objects.select_related(
            "encounter__patient__assigned_clinic",
            "encounter__hospital_referral__source_hospital",
            "current_version",
            "amendment_candidate",
        )
        if requested_status == "amendment_review":
            ocular = ocular.filter(amendment_candidate__isnull=False)
        elif requested_status != "all":
            ocular_status = "awaiting_ops" if requested_status == "awaiting_ops" else requested_status
            ocular = ocular.filter(report_status=ocular_status)
        if search:
            ocular = ocular.filter(
                Q(encounter__encounter_id__icontains=search)
                | Q(encounter__patient__patient_id__icontains=search)
                | Q(encounter__patient__first_name__icontains=search)
                | Q(encounter__patient__last_name__icontains=search)
            )
        for assessment in ocular.order_by("-submitted_to_ops_at", "-created_at")[:500]:
            signer = assessment.current_version.clinician_snapshot if assessment.current_version_id else assessment.signer_snapshot
            row = _row("ocular", assessment.id, assessment.encounter, assessment.report_status, assessment.submitted_to_ops_at, signer)
            row["amendment_awaiting_review"] = bool(assessment.amendment_candidate_id)
            rows.append(row)

        if requested_status in {"all", "historical"}:
            historical = HistoricalReportDocument.objects.select_related(
                "encounter__patient__assigned_clinic", "encounter__hospital_referral__source_hospital",
            )
            if search:
                historical = historical.filter(
                    Q(historical_report_id__icontains=search)
                    | Q(encounter__encounter_id__icontains=search)
                    | Q(patient__patient_id__icontains=search)
                    | Q(patient__first_name__icontains=search)
                    | Q(patient__last_name__icontains=search)
                )
            for document in historical.order_by("-created_at", "-pk")[:500]:
                row = _row("historical", document.pk, document.encounter, "historical", None)
                row["report_reference"] = document.historical_report_id
                row["report_date"] = document.report_date
                row["document_url"] = request.build_absolute_uri(reverse("historical-report-content", args=[document.pk]))
                row["recorded_at"] = document.created_at
                rows.append(row)
        if ordering in {"name", "-name"}:
            rows.sort(key=lambda item: str(item.get("patient_name") or "").casefold(), reverse=ordering.startswith("-"))
        elif ordering in {"clinic", "-clinic"}:
            rows.sort(key=lambda item: str(item.get("clinic_name") or "").casefold(), reverse=ordering.startswith("-"))
        elif ordering in {"status", "-status"}:
            rows.sort(key=lambda item: str(item.get("status") or "").casefold(), reverse=ordering.startswith("-"))
        else:
            rows.sort(
                key=lambda item: (item["submitted_at"] or item.get("recorded_at")).timestamp()
                if (item["submitted_at"] or item.get("recorded_at")) else 0,
                reverse=ordering != "submitted_at",
            )
        return Response(rows[:500])


class OpsEyeHealthReportDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        denied = _require_ops(request)
        if denied:
            return denied
        report = EyeHealthScreeningReport.objects.select_related(
            "encounter__patient__assigned_clinic",
            "encounter__hospital_referral__source_hospital",
            "finalized_version", "amendment_candidate",
        ).filter(pk=pk).first()
        if not report:
            return Response({"detail": "Targeted screening report not found."}, status=404)
        encounter = report.encounter
        referral = _referral(encounter)
        version = report.finalized_version
        amendment = amendment_requests("targeted", report.pk, encounter, version.pk).select_related("actor").first() if version else None
        return Response({
            "report": EyeHealthScreeningReportSerializer(report, context={"request": request}).data,
            "signed_snapshot": report.finalized_version.clinical_snapshot if report.finalized_version_id else {},
            "signed_clinician": report.finalized_version.clinician_snapshot if report.finalized_version_id else {},
            "amendment_request": _amendment_summary(amendment, request.user, version.editor_id if version else None),
            "amendment_candidate": {
                "id": report.amendment_candidate_id,
                "snapshot": report.amendment_candidate.clinical_snapshot,
                "can_review": bool(
                    amendment and can_decide_amendment(request.user, amendment, version.editor_id)
                    and report.amendment_candidate.editor_id != request.user.pk
                ),
            } if report.amendment_candidate_id else None,
            "context": {
                "encounter_id": encounter.id,
                "encounter_reference": encounter.encounter_id,
                "patient_id": encounter.patient_id,
                "patient_name": _patient_name(encounter.patient),
                "patient_reference": encounter.patient.patient_id,
                "clinic_name": encounter.patient.assigned_clinic.name if encounter.patient.assigned_clinic else "",
                "hospital_name": referral.source_hospital.name if referral else "",
            },
        })


class OpsOcularReportDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, encounter_id):
        denied = _require_ops(request)
        if denied:
            return denied
        assessment = OcularDiagnosticAssessment.objects.select_related(
            "encounter__patient__assigned_clinic",
            "encounter__hospital_referral__source_hospital",
            "current_version",
            "amendment_candidate",
        ).filter(encounter_id=encounter_id).first()
        if not assessment:
            return Response({"detail": "Ocular report not found."}, status=404)
        encounter = assessment.encounter
        referral = _referral(encounter)
        signed_snapshot = assessment.current_version.clinical_snapshot if assessment.current_version_id else {}
        signed_clinician = assessment.current_version.clinician_snapshot if assessment.current_version_id else assessment.signer_snapshot
        amendment = PatientTimelineEvent.objects.filter(
            patient_id=encounter.patient_id, event_type="ocular_amendment_requested",
            source_type="ocular_report", source_id=str(assessment.pk),
            metadata__version_id=assessment.current_version_id,
        ).select_related("actor").first() if assessment.current_version_id else None
        return Response({
            "assessment": OcularDiagnosticAssessmentSerializer(assessment, context={"request": request}).data,
            "signed_snapshot": signed_snapshot,
            "signed_clinician": signed_clinician,
            "amendment_candidate": {
                "id": assessment.amendment_candidate_id,
                "snapshot": assessment.amendment_candidate.clinical_snapshot,
                "clinician": assessment.amendment_candidate.clinician_snapshot,
                "can_review": bool(
                    amendment
                    and can_decide_amendment(request.user, amendment, assessment.current_version.signed_by_id)
                    and request.user.pk != assessment.amendment_candidate.signed_by_id
                ),
            } if assessment.amendment_candidate_id else None,
            "amendment_request": _amendment_summary(amendment, request.user, assessment.current_version.signed_by_id if assessment.current_version_id else None),
            "context": {
                "encounter_id": encounter.id,
                "encounter_reference": encounter.encounter_id,
                "patient_id": encounter.patient_id,
                "patient_name": _patient_name(encounter.patient),
                "patient_reference": encounter.patient.patient_id,
                "clinic_name": encounter.patient.assigned_clinic.name if encounter.patient.assigned_clinic else "",
                "hospital_name": referral.source_hospital.name if referral else "",
            },
        })


class OpsAmendmentDecisionView(APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request, identifier):
        if not has_amendment_review_authority(request.user):
            raise PermissionDenied("Verified clinical reviewer authority is required.")
        inputs = serializers.Serializer(data=request.data)
        inputs.fields["amendment_request_id"] = serializers.IntegerField(min_value=1)
        inputs.fields["expected_version"] = serializers.IntegerField(min_value=1)
        inputs.fields["decision"] = serializers.ChoiceField(choices=["approved", "rejected"])
        inputs.fields["reason"] = serializers.CharField(max_length=1000)
        inputs.is_valid(raise_exception=True)
        data = inputs.validated_data
        report, version, signer_id = self.issued_report(identifier)
        if not version or version.pk != data["expected_version"]:
            return Response({"detail": "The issued report version changed. Reload before review."}, status=409)
        amendment = get_object_or_404(
            amendment_requests(self.report_kind, report.pk, report.encounter, version.pk), pk=data["amendment_request_id"],
        )
        if amendment_withdrawal(amendment):
            return Response({"detail": "This amendment has been withdrawn."}, status=409)
        event = record_amendment_decision(
            amendment=amendment, reviewer=request.user, original_signer_id=signer_id,
            decision=data["decision"], reason=data["reason"],
        )
        if (event.actor_id, event.metadata["decision"], event.metadata["reason"]) != (request.user.pk, data["decision"], data["reason"]):
            return Response({"detail": "This request already has a recorded decision."}, status=409)
        return Response({"decision_id": event.pk, "decision": event.metadata["decision"]})


class OpsOcularAmendmentDecisionView(OpsAmendmentDecisionView):
    report_kind = "ocular"

    def issued_report(self, identifier):
        assessment = get_object_or_404(
            OcularDiagnosticAssessment.objects.select_for_update(of=("self",)).select_related("current_version", "encounter"),
            encounter_id=identifier,
        )
        version = assessment.current_version if assessment.report_status == "issued" else None
        return assessment, version, version.signed_by_id if version else None


class OpsTargetedAmendmentDecisionView(OpsAmendmentDecisionView):
    report_kind = "targeted"

    def issued_report(self, identifier):
        report = get_object_or_404(
            EyeHealthScreeningReport.objects.select_for_update(of=("self",)).select_related("finalized_version", "encounter"),
            pk=identifier,
        )
        version = report.finalized_version if report.status == report.Status.FINALIZED else None
        return report, version, version.editor_id if version else None


class OpsDiabeticAmendmentDecisionView(OpsAmendmentDecisionView):
    report_kind = "diabetic"

    def get(self, request, identifier):
        denied = _require_ops(request)
        if denied:
            return denied
        report = get_object_or_404(
            StructuredReport.objects.select_related("encounter", "issued_version", "amendment_candidate"),
            pk=identifier,
        )
        amendment = amendment_requests("diabetic", report.pk, report.encounter, report.issued_version_id).select_related("actor").first() if report.issued_version_id else None
        candidate = report.amendment_candidate
        return Response({
            "amendment_request": _amendment_summary(amendment, request.user, report.signed_by_id),
            "amendment_candidate": {
                "id": candidate.pk,
                "can_review": bool(amendment and can_decide_amendment(request.user, amendment, report.signed_by_id) and candidate.editor_id != request.user.pk),
            } if candidate else None,
            "hospital_redistribution_required": bool(
                report.hospital_released_version_id and report.hospital_released_version_id != report.issued_version_id
            ),
        })

    def issued_report(self, identifier):
        report = get_object_or_404(
            StructuredReport.objects.select_for_update(of=("self",)).select_related("issued_version", "encounter"),
            pk=identifier, report_status="issued",
        )
        return report, report.issued_version, report.signed_by_id


class OpsAmendmentReleaseView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, identifier):
        if not has_amendment_review_authority(request.user):
            raise PermissionDenied("Verified clinical reviewer authority is required.")
        version_id = serializers.IntegerField(min_value=1).run_validation(request.query_params.get("candidate_version"))
        assessment, _, signer_id = self.report_for_review(identifier)
        if assessment.amendment_candidate_id != version_id:
            return Response({"detail": "The candidate version changed. Reload before review."}, status=409)
        candidate = assessment.amendment_candidate
        if (
            not can_decide_amendment(request.user, assessment.amendment_request, signer_id)
            or request.user.pk == self.candidate_signer(candidate)
        ):
            raise PermissionDenied("An independent verified clinical reviewer must preview the signed replacement.")
        try:
            content = read_pdf_artifact(candidate.audience_artifacts["clinician"])
        except (ValidationError, KeyError):
            return Response({"detail": "The signed replacement PDF could not be verified."}, status=409)
        request.session[f"{self.report_kind}_amendment_review:{assessment.pk}"] = [request.user.pk, candidate.pk]
        response = HttpResponse(content, content_type="application/pdf")
        response["Content-Disposition"] = f'inline; filename="{self.report_kind}-amendment-clinical-review.pdf"'
        response["Cache-Control"] = "private, no-store"
        return response

    @transaction.atomic
    def post(self, request, identifier):
        if not has_amendment_review_authority(request.user):
            raise PermissionDenied("Verified clinical reviewer authority is required.")
        inputs = serializers.Serializer(data=request.data)
        inputs.fields["candidate_version"] = serializers.IntegerField(min_value=1)
        inputs.fields["decision"] = serializers.ChoiceField(choices=["issue", "return"])
        inputs.fields["reason"] = serializers.CharField(max_length=1000)
        inputs.is_valid(raise_exception=True)
        data = inputs.validated_data
        assessment, issued_version, signer_id = self.report_for_review(identifier, lock=True)
        candidate = assessment.amendment_candidate
        amendment = assessment.amendment_request
        if (
            not candidate or not amendment or candidate.pk != data["candidate_version"]
            or not issued_version
            or candidate.clinical_snapshot.get("source_version_id") != issued_version.pk
            or candidate.clinical_snapshot.get("amendment_request_id") != amendment.pk
        ):
            return Response({"detail": "The candidate version changed. Reload before review."}, status=409)
        if (
            not can_decide_amendment(request.user, amendment, signer_id)
            or request.user.pk == self.candidate_signer(candidate)
        ):
            raise PermissionDenied("An independent verified clinical reviewer must review the signed replacement.")
        encounter = assessment.encounter
        issuing = data["decision"] == "issue"
        if issuing and request.session.get(f"{self.report_kind}_amendment_review:{assessment.pk}") != [request.user.pk, candidate.pk]:
            return Response({"detail": "Open the signed replacement PDF before authorising issuance."}, status=409)
        if issuing and (not candidate.audience_artifacts or not financial_clean_pdf_ready(encounter)):
            return Response({"detail": "The replacement requires stored PDFs and existing release clearance."}, status=409)
        if issuing:
            try:
                for audience in ("patient", "clinician"):
                    read_pdf_artifact(candidate.audience_artifacts[audience])
            except (ValidationError, KeyError):
                return Response({"detail": "The replacement PDFs could not be verified."}, status=409)

        record_patient_event(
            patient=encounter.patient, event_key=f"{self.report_kind}-amendment-candidate:{candidate.pk}",
            category="report", event_type=f"{self.report_kind}_amendment_candidate_reviewed",
            title="Report amendment issued" if issuing else "Report amendment returned",
            source_type=f"{self.report_kind}_report", source_id=assessment.pk, encounter_id=encounter.encounter_id,
            actor=request.user, organization=amendment.organization, visibility="clinic_ops",
            metadata={
                "request_id": amendment.pk, "version_id": candidate.pk, "source_version_id": issued_version.pk,
                "decision": "issued" if issuing else "returned", "reason": data["reason"],
            },
        )
        assessment.amendment_candidate = None
        fields = ["amendment_candidate", "updated_at"]
        if issuing:
            assessment.amendment_request = None
            fields.extend(["amendment_request", *self.promote(assessment, candidate, request.user)])
        assessment.save(update_fields=list(dict.fromkeys(fields)))
        if issuing:
            from reports.patient_redistribution import track_patient_correction
            from reports.secure_patient_access import send_correction_access

            track_patient_correction(
                encounter=encounter, pathway=self.report_kind, previous_version=issued_version.pk,
                replacement_version=candidate.pk, actor=request.user, clinic=amendment.organization,
            )
            transaction.on_commit(lambda: send_correction_access(
                encounter.pk, self.report_kind, issued_version.pk, candidate.pk, request.user.pk,
            ), robust=True)
        return Response({"issued_version": candidate.pk if issuing else issued_version.pk, "decision": data["decision"]})


class OpsOcularAmendmentReleaseView(OpsAmendmentReleaseView):
    report_kind = "ocular"

    def report_for_review(self, identifier, *, lock=False):
        reports = OcularDiagnosticAssessment.objects.select_related("encounter", "amendment_request", "amendment_candidate", "current_version")
        if lock:
            reports = reports.select_for_update(of=("self",))
        report = get_object_or_404(reports, encounter_id=identifier, report_status="issued", current_version__isnull=False)
        return report, report.current_version, report.current_version.signed_by_id

    def candidate_signer(self, candidate):
        return candidate.signed_by_id

    def promote(self, report, candidate, reviewer):
        report.current_version = candidate
        report.signed_at = candidate.signed_at
        report.signed_by_id = candidate.signed_by_id
        report.signer_snapshot = candidate.clinician_snapshot
        report.issued_at = timezone.now()
        report.issued_by = reviewer
        return ["current_version", "signed_at", "signed_by", "signer_snapshot", "issued_at", "issued_by"]


class OpsTargetedAmendmentReleaseView(OpsAmendmentReleaseView):
    report_kind = "targeted"

    def report_for_review(self, identifier, *, lock=False):
        reports = EyeHealthScreeningReport.objects.select_related("encounter", "amendment_request", "amendment_candidate", "finalized_version")
        if lock:
            reports = reports.select_for_update(of=("self",))
        report = get_object_or_404(reports, pk=identifier, status=EyeHealthScreeningReport.Status.FINALIZED, finalized_version__isnull=False)
        return report, report.finalized_version, report.finalized_version.editor_id

    def candidate_signer(self, candidate):
        return candidate.editor_id

    def promote(self, report, candidate, reviewer):
        report.finalized_version = candidate
        report.signed_at = parse_datetime(candidate.clinical_snapshot["signed_at"])
        report.signed_by_id = candidate.editor_id
        report.issued_at = timezone.now()
        report.issued_by = reviewer
        report.lock_version += 1
        if report.encounter.hospital_referral_id:
            report.review_status = report.ReviewStatus.APPROVED
        if report.hospital_released_version_id and report.encounter.hospital_referral_id:
            record_patient_event(
                patient=report.encounter.patient, event_key=f"targeted-redistribution-required:{candidate.pk}",
                category="report", event_type="targeted_redistribution_required",
                title="Hospital redistribution of targeted amendment required",
                source_type="targeted_report", source_id=report.pk, encounter_id=report.encounter.encounter_id,
                actor=reviewer, organization=report.encounter.patient.assigned_clinic, visibility="clinic_ops",
                metadata={
                    "version_id": candidate.pk, "previous_released_version_id": report.hospital_released_version_id,
                    "hospital_id": report.encounter.hospital_referral.source_hospital_id,
                },
            )
        return ["finalized_version", "signed_at", "signed_by", "issued_at", "issued_by", "lock_version", "review_status"]


class OpsDiabeticAmendmentReleaseView(OpsAmendmentReleaseView):
    report_kind = "diabetic"

    def report_for_review(self, identifier, *, lock=False):
        reports = StructuredReport.objects.select_related("encounter", "amendment_request", "amendment_candidate", "issued_version")
        if lock:
            reports = reports.select_for_update(of=("self",))
        report = get_object_or_404(reports, pk=identifier, report_status="issued", issued_version__isnull=False)
        return report, report.issued_version, report.signed_by_id

    def candidate_signer(self, candidate):
        return candidate.editor_id

    def promote(self, report, candidate, reviewer):
        previous = report.issued_version_id
        if report.hospital_released_at and not report.hospital_released_version_id:
            report.hospital_released_version_id = previous
        profile = candidate.clinical_snapshot["amendment_signer"]
        report.issued_version = candidate
        report.signed_at = parse_datetime(candidate.clinical_snapshot["signed_at"])
        report.signed_by_id = candidate.editor_id
        report.signer_name = profile["signature_name"]
        report.signer_role = profile["professional_role"]
        report.signer_registration_number = profile["registration_number"]
        report.issued_at = timezone.now()
        report.issued_by = reviewer
        report.lock_version += 1
        if report.patient_delivered_at:
            report.patient_delivery_required = True
            record_patient_event(
                patient=report.patient, event_key=f"diabetic-redistribution-required:{candidate.pk}",
                category="report", event_type="diabetic_redistribution_required",
                title="Patient delivery of amended diabetic report required",
                source_type="diabetic_report", source_id=report.pk, encounter_id=report.encounter.encounter_id,
                actor=reviewer, organization=report.patient.assigned_clinic, visibility="clinic_ops",
                metadata={"version_id": candidate.pk, "previous_version_id": previous},
            )
        return [
            "issued_version", "hospital_released_version", "signed_at", "signed_by", "signer_name", "signer_role",
            "signer_registration_number", "issued_at", "issued_by", "lock_version", "patient_delivery_required",
        ]
