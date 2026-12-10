import logging
import secrets
from datetime import timedelta
from io import BytesIO
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.core import signing
from django.core.mail import send_mail
from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from pypdf import PdfReader, PdfWriter
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from audit.services import record_patient_event
from encounters.models import ScreeningEncounter
from .amendments import AmendmentConflict
from .eye_health import require_eye_health_authority
from .models import PatientReportAccess
from .patient_redistribution import patient_report_artifacts, record_patient_receipt


logger = logging.getLogger(__name__)
TOKEN_SALT = "sentinel.patient-report-access"
LIFETIME = timedelta(days=7)
MAX_FAILURES = 5


def _link(link):
    frontend = settings.FRONTEND_URL.rstrip("/")
    parsed = urlsplit(frontend)
    if (
        not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment
        or (parsed.scheme != "https" and not (
            settings.DEBUG and parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1"}
        ))
    ):
        raise AmendmentConflict("A secure patient report URL is unavailable.")
    return f"{frontend}/patient-report/#{signing.Signer(salt=TOKEN_SALT).sign(str(link.pk))}"


def _matches_verified_contact(link, patient):
    return (
        link.patient_id == patient.pk and link.clinic_id == patient.assigned_clinic_id
        and patient.consent_status == "completed"
        and link.recipient == (patient.email or "").strip()
    )


def _event(link, action, *, actor=None, unique_suffix=""):
    return record_patient_event(
        patient=link.patient, event_key=f"patient-access:{link.pk}:{action}{unique_suffix}",
        category="report", event_type=f"patient_access_{action}",
        title=f"Patient report access {action.replace('_', ' ')}",
        source_type="encounter", source_id=link.encounter_id, encounter_id=link.encounter.encounter_id,
        actor=actor, organization=link.clinic, visibility="clinic_ops",
        metadata={"access_id": link.pk, "versions": link.versions, "pathway": link.pathway},
    )


@transaction.atomic
def submit_access_email(access_id):
    current = PatientReportAccess.objects.select_related("encounter__patient").get(pk=access_id)
    try:
        patient_report_artifacts(current.encounter, current.pathway, current.versions)
    except AmendmentConflict:
        return
    link = PatientReportAccess.objects.select_for_update().get(pk=access_id)
    if link.submitted_at or link.revoked_at or link.expires_at <= timezone.now():
        return
    if not _matches_verified_contact(link, current.encounter.patient):
        return
    try:
        url = _link(link)
        lead = "An updated report is available." if link.correction_of_id else "A report is available."
        delivered = send_mail(
            "A message from Sentinel Health",
            f"{lead}\n\n{url}\n\nOpen the link using the access code provided separately by your clinic.",
            settings.DEFAULT_FROM_EMAIL, [link.recipient], fail_silently=False,
        )
        if delivered != 1:
            raise RuntimeError("Notification not accepted")
    except Exception:
        _event(link, "notification_failed", actor=link.issued_by, unique_suffix=f":{timezone.now().isoformat()}")
        return
    link.submitted_at = timezone.now()
    link.save(update_fields=["submitted_at"])
    _event(link, "notification_submitted", actor=link.issued_by)


def _submit_after_commit(access_id):
    try:
        submit_access_email(access_id)
    except Exception:
        logger.error("Could not process patient report access notification %s", access_id)


@transaction.atomic
def send_correction_access(encounter_id, component, previous_version, replacement_version, actor_id):
    links = list(PatientReportAccess.objects.filter(
        encounter_id=encounter_id, revoked_at__isnull=True, submitted_at__isnull=False,
        expires_at__gt=timezone.now(), **{f"versions__{component}": previous_version},
    ).select_related("encounter__patient").order_by("-pk"))
    for original in links:
        versions = {**original.versions, component: replacement_version}
        if not _matches_verified_contact(original, original.encounter.patient):
            continue
        try:
            patient_report_artifacts(original.encounter, original.pathway, versions)
        except AmendmentConflict:
            continue
        original = PatientReportAccess.objects.select_for_update().get(pk=original.pk)
        if original.revoked_at or original.expires_at <= timezone.now():
            continue
        link, created = PatientReportAccess.objects.get_or_create(
            correction_of=original, defaults={
                "encounter_id": original.encounter_id, "patient_id": original.patient_id,
                "clinic_id": original.clinic_id, "issued_by_id": actor_id, "pathway": original.pathway,
                "versions": versions, "recipient": original.recipient, "code_hash": original.code_hash,
                "expires_at": min(original.expires_at, timezone.now() + LIFETIME),
            },
        )
        if created:
            _event(link, "created", actor=link.issued_by)
            transaction.on_commit(lambda access_id=link.pk: _submit_after_commit(access_id))


class SecurePatientAccessView(APIView):
    permission_classes = [IsAuthenticated]

    def _scope(self, request, encounter_id, grant_id=None):
        if grant_id is not None:
            from organizations.assisted_access import audit_assisted_access, require_assisted_reporting

            grant, encounter, _ = require_assisted_reporting(request.user, grant_id, encounter_id, action="deliver")
            audit_assisted_access(grant, request.user, f"delivery_{request.method.lower()}", encounter_id=encounter.pk)
            return encounter, grant.branch.organization
        encounter = get_object_or_404(ScreeningEncounter.objects.select_related(
            "patient__assigned_clinic", "service_branch",
        ), pk=encounter_id)
        _, clinic, _ = require_eye_health_authority(request.user, encounter)
        return encounter, clinic

    @transaction.atomic
    def get(self, request, encounter_id, grant_id=None):
        encounter, clinic = self._scope(request, encounter_id, grant_id)
        links = PatientReportAccess.objects.filter(
            encounter=encounter, clinic=clinic, patient=encounter.patient,
            pathway=request.query_params.get("pathway", ""),
        ).order_by("-pk")[:20]
        return Response({"links": [{
            "id": link.pk, "versions": link.versions, "expires_at": link.expires_at,
            "submitted_at": link.submitted_at, "opened_at": link.opened_at, "revoked_at": link.revoked_at,
        } for link in links]})

    @transaction.atomic
    def post(self, request, encounter_id, grant_id=None):
        encounter, clinic = self._scope(request, encounter_id, grant_id)
        fields = serializers.Serializer(data=request.data)
        fields.fields["pathway"] = serializers.ChoiceField(choices=("diabetic", "targeted", "ocular", "combined"))
        fields.fields["versions"] = serializers.DictField(child=serializers.IntegerField(min_value=1))
        fields.fields["recipient"] = serializers.EmailField()
        fields.fields["recipient_confirmed"] = serializers.BooleanField()
        fields.fields["consent_confirmed"] = serializers.BooleanField()
        fields.is_valid(raise_exception=True)
        data = fields.validated_data
        if not (
            data["recipient_confirmed"] and data["consent_confirmed"]
            and encounter.patient.consent_status == "completed"
            and data["recipient"] == (encounter.patient.email or "").strip()
        ):
            raise PermissionDenied("Confirm the patient's identity, recorded email and consent.")
        patient_report_artifacts(encounter, data["pathway"], data["versions"])
        existing = PatientReportAccess.objects.filter(
            encounter=encounter, clinic=clinic, patient=encounter.patient, pathway=data["pathway"],
            recipient=data["recipient"], revoked_at__isnull=True, expires_at__gt=timezone.now(),
        )
        if any(item.versions == data["versions"] for item in existing):
            raise AmendmentConflict("An active link already exists for these versions. Revoke it before replacing the code.")
        code = secrets.token_urlsafe(12)
        link = PatientReportAccess.objects.create(
            encounter=encounter, patient=encounter.patient, clinic=clinic, issued_by=request.user,
            pathway=data["pathway"], versions=data["versions"], recipient=data["recipient"],
            code_hash=make_password(code), expires_at=timezone.now() + LIFETIME,
        )
        _link(link)
        _event(link, "created", actor=request.user)
        transaction.on_commit(lambda: _submit_after_commit(link.pk))
        response = Response({"id": link.pk, "access_code": code, "expires_at": link.expires_at}, status=201)
        response["Cache-Control"] = "no-store"
        return response

    @transaction.atomic
    def patch(self, request, encounter_id, grant_id=None):
        encounter, clinic = self._scope(request, encounter_id, grant_id)
        identifier = serializers.IntegerField(min_value=1).run_validation(request.data.get("id"))
        link = get_object_or_404(PatientReportAccess, pk=identifier, encounter=encounter, clinic=clinic)
        if link.revoked_at or link.expires_at <= timezone.now() or not _matches_verified_contact(link, encounter.patient):
            raise AmendmentConflict("This link is unavailable. Confirm the recipient again before creating a new link.")
        patient_report_artifacts(encounter, link.pathway, link.versions)
        if not link.submitted_at:
            _event(link, "retry_requested", actor=request.user, unique_suffix=f":{timezone.now().isoformat()}")
            transaction.on_commit(lambda: _submit_after_commit(link.pk))
        return Response(status=202)

    @transaction.atomic
    def delete(self, request, encounter_id, grant_id=None):
        encounter, clinic = self._scope(request, encounter_id, grant_id)
        identifier = serializers.IntegerField(min_value=1).run_validation(request.query_params.get("id"))
        links = PatientReportAccess.objects.select_for_update().filter(encounter=encounter, clinic=clinic)
        link = get_object_or_404(links, pk=identifier)
        revoked_at = timezone.now()
        while link:
            if not link.revoked_at:
                link.revoked_at = revoked_at
                link.save(update_fields=["revoked_at"])
                _event(link, "revoked", actor=request.user)
            link = links.filter(correction_of=link).first()
        return Response(status=204)


class RedeemPatientReportView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    @transaction.atomic
    def post(self, request):
        denied = Response({"detail": "This link or access code is unavailable."}, status=404)
        denied["Cache-Control"] = "no-store"
        token, code = request.data.get("token"), request.data.get("code")
        if not isinstance(token, str) or not isinstance(code, str) or len(token) > 128 or len(code) > 64:
            return denied
        try:
            pk = int(signing.Signer(salt=TOKEN_SALT).unsign(token))
        except (ValueError, signing.BadSignature):
            return denied
        current = PatientReportAccess.objects.filter(pk=pk).select_related("encounter__patient").first()
        if not current or current.revoked_at or current.expires_at <= timezone.now() or current.failed_attempts >= MAX_FAILURES:
            return denied
        try:
            diabetic, artifacts = patient_report_artifacts(current.encounter, current.pathway, current.versions)
        except AmendmentConflict:
            return denied
        link = PatientReportAccess.objects.select_for_update().get(pk=pk)
        if (
            link.revoked_at or link.expires_at <= timezone.now() or link.failed_attempts >= MAX_FAILURES
            or not link.submitted_at or not _matches_verified_contact(link, current.encounter.patient)
        ):
            return denied
        if not check_password(code, link.code_hash):
            link.failed_attempts += 1
            link.save(update_fields=["failed_attempts"])
            return denied
        content = artifacts[0]
        if len(artifacts) > 1:
            writer = PdfWriter()
            for artifact in artifacts:
                writer.append(PdfReader(BytesIO(artifact)))
            buffer = BytesIO()
            writer.write(buffer)
            content = buffer.getvalue()
        if not link.opened_at:
            link.opened_at = timezone.now()
            link.save(update_fields=["opened_at"])
            _event(link, "opened")
            record_patient_receipt(
                current.encounter, link.pathway, link.versions, "verified_link_access", None, link.clinic, diabetic,
            )
        response = HttpResponse(content, content_type="application/pdf")
        response["Content-Disposition"] = 'attachment; filename="Sentinel-report.pdf"'
        response["Cache-Control"] = "private, no-store"
        response["Referrer-Policy"] = "no-referrer"
        response["X-Content-Type-Options"] = "nosniff"
        return response
