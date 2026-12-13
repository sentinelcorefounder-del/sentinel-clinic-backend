from datetime import date
from io import BytesIO
import base64
import hashlib
import tempfile

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.utils import timezone
from pypdf import PdfReader, PdfWriter
from reportlab.pdfgen import canvas
from rest_framework.test import APIClient

from encounters.models import OcularDiagnosticAssessment, OcularInvestigation, ScreeningEncounter
from organizations.models import Organization, OrganizationBranch
from patients.models import MasterPatient, Patient
from reports.eye_health import LIMITATION, generate_suggested_wording
from reports.models import EyeHealthScreeningReport, HistoricalReportDocument, StructuredReport, StructuredReportVersion
from finance.models import EncounterFinancialRecord
from referrals.models import HospitalReferral
from uploads.storage import get_private_clinical_storage
from users.models import ClinicalProfessionalProfile, UserBranchAccess, UserOrganization, UserSecurityProfile
from uploads.models import ImageUpload


def synthetic_pdf(page_count=1):
    output = BytesIO()
    writer = PdfWriter()
    for _index in range(page_count):
        writer.add_blank_page(width=612, height=792)
    writer.write(output)
    return output.getvalue()


def labelled_pdf(label, page_count=1):
    output = BytesIO()
    document = canvas.Canvas(output)
    for _ in range(page_count):
        document.drawString(72, 720, label)
        document.showPage()
    document.save()
    return output.getvalue()


class EyeHealthScreeningWorkflowTests(TestCase):
    def setUp(self):
        self.storage = tempfile.TemporaryDirectory()
        self.override = override_settings(
            MEDIA_ROOT=self.storage.name,
            CLINICAL_ASSETS_USE_PRIVATE_OBJECT_STORAGE=False,
            PRIVATE_CLINICAL_ASSETS_ROOT=self.storage.name,
        )
        self.override.enable()
        self.client = APIClient()
        self.clinic = Organization.objects.create(
            clinic_id="CLINIC-EYE-HEALTH", name="Synthetic Eye Clinic", organization_type="clinic"
        )
        self.other_clinic = Organization.objects.create(
            clinic_id="CLINIC-EYE-OTHER", name="Other Synthetic Clinic", organization_type="clinic"
        )
        self.hospital = Organization.objects.create(
            clinic_id="HOSPITAL-EYE", name="Synthetic Hospital", organization_type="hospital"
        )
        self.branch = OrganizationBranch.objects.create(
            organization=self.clinic, branch_code="MAIN", name="Synthetic Main", address="Synthetic address",
            is_head_office=True,
        )
        self.other_branch = OrganizationBranch.objects.create(
            organization=self.clinic, branch_code="OTHER", name="Synthetic Other"
        )
        self.patient = Patient.objects.create(
            patient_id="PAT-EYE-HEALTH", first_name="Synthetic", last_name="Person",
            date_of_birth=date(1980, 1, 1), sex="female", assigned_clinic=self.clinic,
            assigned_branch=self.branch, consent_status="completed",
        )
        self.encounter = ScreeningEncounter.objects.create(
            encounter_id="ENC-EYE-HEALTH", patient=self.patient, encounter_date=date(2026, 8, 30),
            encounter_type="eye_health_screening", programme="eye_health_screening",
            service_package=ScreeningEncounter.ServicePackage.EYE_HEALTH_SCREENING,
            source_type="clinic_direct", workflow_route="clinic_managed",
            payment_responsibility="patient", originating_organization=self.clinic,
            service_branch=self.branch,
            assessment_location_snapshot={
                "location_type": "mobile", "site_name": "Synthetic client site",
                "address": "Synthetic district", "branch_id": self.branch.pk,
                "branch_code": self.branch.branch_code, "branch_name": self.branch.name,
            },
            left_unaided_va="6/6", right_unaided_va="6/9",
            iop_before_dilation_left="14", iop_before_dilation_right="15",
        )
        self.optometrist = self.make_user("eye-opto", {"optometrist"}, self.clinic, self.branch, profile=True)

    def tearDown(self):
        self.override.disable()
        self.storage.cleanup()
        super().tearDown()

    def make_user(self, name, roles, organization=None, branch=None, *, profile=False, superuser=False):
        user = get_user_model().objects.create_user(
            username=name, password="synthetic", is_superuser=superuser, is_staff=superuser
        )
        for role in roles:
            user.groups.add(Group.objects.get_or_create(name=role)[0])
        if organization:
            UserOrganization.objects.create(user=user, organization=organization)
        if branch:
            UserBranchAccess.objects.create(user=user, branch=branch, is_default=True)
        if profile:
            ClinicalProfessionalProfile.objects.create(
                user=user, display_name="Dr Synthetic", professional_role="Optometrist",
                registration_number="SYN-001", qualifications="OD", is_verified=True,
                verified_at=timezone.now(),
            )
        return user

    def save_draft(self, **extra):
        self.client.force_authenticate(self.optometrist)
        payload = {
            "outcome": "routine_eye_examination",
            "selected_advice": ["Arrange a routine comprehensive eye examination."],
            "advice": "Arrange a synthetic routine examination.",
            "clinical_summary": "No immediate concern was identified within the areas assessed.",
            "right_visual_field_result": "Clinician confirmed right result",
            "left_visual_field_result": "Clinician confirmed left result",
            "right_fundus_result": "Clinician confirmed right fundus",
            "left_fundus_result": "Clinician confirmed left fundus",
        }
        payload.update(extra)
        existing = EyeHealthScreeningReport.objects.filter(encounter=self.encounter).first()
        if existing:
            payload["expected_version"] = existing.lock_version
        response = self.client.post(
            f"/api/reports/eye-health/encounter/{self.encounter.pk}/", payload, format="json"
        )
        self.assertIn(response.status_code, {200, 201}, response.data)
        return EyeHealthScreeningReport.objects.get(encounter=self.encounter)

    def preview_and_finalize(self, report):
        preview = self.client.post(f"/api/reports/eye-health/{report.pk}/preview/", {}, format="json")
        self.assertEqual(preview.status_code, 200, getattr(preview, "data", None))
        report.refresh_from_db()
        finalized = self.client.post(
            f"/api/reports/eye-health/{report.pk}/finalize/",
            {"expected_version": report.lock_version, "signoff_confirmed": True}, format="json",
        )
        self.assertEqual(finalized.status_code, 200, finalized.data)
        report.refresh_from_db()
        return report

    def test_correction_of_draft_without_finalized_version_is_controlled_conflict(self):
        report = self.save_draft()
        self.assertIsNone(report.finalized_version_id)
        response = self.client.post(
            f"/api/reports/eye-health/{report.pk}/correction/",
            {"reason": "Correct the clinical summary"}, format="json",
        )
        self.assertEqual(response.status_code, 409, response.data)
        report.refresh_from_db()
        self.assertEqual(report.status, report.Status.DRAFT)
        self.assertIsNone(report.finalized_version_id)
        self.assertFalse(report.versions.exists())

    def test_assisted_targeted_signing_requires_consent_grant_preview_and_actual_clinician(self):
        from consents.models import ConsentRecord
        from ops.models import OpsAuditLog

        clinician = self.make_user("assisted-targeted-clinician", {"sentinel_ops", "optometrist"}, profile=True)
        UserSecurityProfile.objects.create(user=clinician, is_internal_sentinel_staff=True)
        admin = self.make_user("assisted-targeted-admin", {"clinic_admin"}, self.clinic, self.branch)
        clinic = APIClient()
        clinic.force_authenticate(admin)
        assistant = APIClient()
        assistant.force_authenticate(clinician)
        grant_path = "/api/organizations/me/assistance-grants/"

        def grant(*, draft, sign):
            response = clinic.post(grant_path, {
                "branch": self.branch.pk, "grantee": clinician.username, "purpose": "Synthetic remote reporting",
                "expires_at": "2099-01-01T00:00:00Z", "can_draft_reports": draft, "can_sign_reports": sign,
            }, format="json")
            self.assertEqual(response.status_code, 201, response.data)
            identifier = response.data["id"]
            return identifier, f"/api/organizations/assisted-workspace/{identifier}/encounters/{self.encounter.pk}/targeted/"

        read_only, read_path = grant(draft=False, sign=False)
        self.assertEqual(assistant.post(read_path, {}, format="json").status_code, 404)
        ConsentRecord.objects.create(consent_id="ASSISTED-TARGETED-CONSENT", patient=self.patient,
                                     encounter=self.encounter, consent_type="data_sharing", consent_status="granted",
                                     consent_date=timezone.localdate())
        self.assertEqual(assistant.post(read_path, {}, format="json").status_code, 403)
        self.assertEqual(clinic.delete(f"{grant_path}?id={read_only}").status_code, 204)
        draft_only, draft_path = grant(draft=True, sign=False)
        saved = assistant.post(draft_path, {
            "outcome": "routine_eye_examination", "clinical_summary": "Synthetic delegated findings",
            "advice": "Synthetic clinician-confirmed follow-up",
        }, format="json")
        self.assertEqual(saved.status_code, 201, saved.data)
        report_id = saved.data["id"]
        sign_data = {"expected_version": saved.data["lock_version"], "signoff_confirmed": True}
        self.assertEqual(assistant.post(f"{draft_path}{report_id}/finalize/", sign_data, format="json").status_code, 403)
        self.assertEqual(clinic.delete(f"{grant_path}?id={draft_only}").status_code, 204)
        signer_grant, sign_path = grant(draft=True, sign=True)
        final = f"{sign_path}{report_id}/finalize/"
        preview = f"{sign_path}{report_id}/preview/"
        self.assertEqual(assistant.post(final, sign_data, format="json").status_code, 409)
        self.assertEqual(assistant.post(preview, {"report_format": "patient"}, format="json").status_code, 200)
        self.assertEqual(assistant.post(final, sign_data, format="json").status_code, 409)
        self.assertEqual(assistant.post(preview, {"report_format": "clinician"}, format="json").status_code, 200)
        signed = assistant.post(final, sign_data, format="json")
        self.assertEqual(signed.status_code, 200, signed.data)
        report = EyeHealthScreeningReport.objects.get(pk=report_id)
        self.assertEqual(report.signed_by_id, clinician.pk)
        self.assertEqual(report.finalized_version.clinician_snapshot["assisted_grant_id"], signer_grant)
        self.assertEqual(report.finalized_version.clinician_snapshot["clinic_id"], self.clinic.pk)
        self.assertEqual(report.finalized_version.clinician_snapshot["registration_number"], "SYN-001")
        self.assertEqual(report.encounter.patient.assigned_clinic_id, self.clinic.pk)
        self.assertEqual(assistant.get(f"{sign_path}{report_id}/pdf/").status_code, 409)
        self.assertEqual(clinic.delete(f"{grant_path}?id={signer_grant}").status_code, 204)
        self.assertEqual(assistant.get(sign_path).status_code, 404)
        self.assertTrue(OpsAuditLog.objects.filter(action="assisted_clinic_targeted_report_signed", actor=clinician,
                                                   metadata__version_id=report.finalized_version_id).exists())

    def test_ops_issued_register_includes_clinic_direct_targeted_report(self):
        report = self.preview_and_finalize(self.save_draft())
        self.assertIsNotNone(report.issued_at)
        ops = self.make_user("targeted-register-ops", {"sentinel_ops"})
        UserSecurityProfile.objects.create(user=ops, is_internal_sentinel_staff=True)
        self.client.force_authenticate(ops)

        listing = self.client.get("/api/ops/clinical-reports/", {"status": "issued"})
        self.assertEqual(listing.status_code, 200, listing.data)
        self.assertEqual(
            [(row["kind"], row["id"], row["status"]) for row in listing.data],
            [("eye_health", report.pk, "issued")],
        )

    def test_draft_preview_finalization_freezes_outcome_advice_location_and_identity(self):
        birth_date = self.encounter.encounter_date.replace(year=self.encounter.encounter_date.year - 40, day=1)
        self.patient.date_of_birth = birth_date
        self.patient.master_patient = MasterPatient.objects.create(
            sentinel_patient_id="SENTINEL-SYNTHETIC-TARGETED",
            first_name=self.patient.first_name,
            last_name=self.patient.last_name,
            date_of_birth=birth_date,
        )
        self.patient.save(update_fields=["date_of_birth", "master_patient"])
        self.encounter.right_corrected_pinhole_va = "6/9"
        self.encounter.right_va_method = "pinhole"
        self.encounter.left_corrected_pinhole_va = ""
        self.encounter.left_unaided_va = "6/24"
        self.encounter.save(update_fields=[
            "right_corrected_pinhole_va", "right_va_method", "left_corrected_pinhole_va", "left_unaided_va",
        ])
        report = self.preview_and_finalize(self.save_draft())
        version = report.finalized_version
        self.assertEqual(version.clinical_snapshot["findings_library_version"], "targeted-findings-v1")
        self.assertEqual(version.clinical_snapshot["patient_identity"]["reference"], "SENTINEL-SYNTHETIC-TARGETED")
        self.assertEqual(version.clinical_snapshot["patient_identity"]["age_at_assessment"], 40)
        self.assertEqual(version.clinical_snapshot["right"]["visual_acuity_method"], "pinhole")
        self.assertEqual(version.clinical_snapshot["left"]["visual_acuity_method"], "unaided")
        self.assertEqual(version.clinical_snapshot["outcome"], "routine_eye_examination")
        self.assertEqual(version.clinical_snapshot["advice"], "Arrange a synthetic routine examination.")
        self.assertEqual(version.clinical_snapshot["assessment_location"]["site_name"], "Synthetic client site")
        self.assertEqual(version.clinician_snapshot["user_id"], self.optometrist.pk)
        self.assertEqual(version.clinical_snapshot["limitation"], LIMITATION)
        self.assertTrue(version.clinical_snapshot.get("signed_at"))
        self.assertEqual(report.signed_at.isoformat(), version.clinical_snapshot["signed_at"])
        self.assertNotIn("no glaucoma", str(version.clinical_snapshot).lower())
        with get_private_clinical_storage().open(version.pdf_object_key, "rb") as source:
            # The assessment report is intentionally sectioned and may span more
            # than one page; this test is about immutable finalisation, not layout.
            pages = PdfReader(BytesIO(source.read())).pages
            document = "\n".join(page.extract_text() for page in pages)
            self.assertLess(document.index("Right eye (RE/OD)"), document.index("Left eye (LE/OS)"))
            self.assertLess(document.index("6/9 (pinhole)"), document.index("6/24 (unaided)"))
        denied = self.client.post(
            f"/api/reports/eye-health/encounter/{self.encounter.pk}/",
            {"advice": "Silent overwrite"}, format="json",
        )
        self.assertEqual(denied.status_code, 409)
        repeated = self.client.post(
            f"/api/reports/eye-health/{report.pk}/finalize/",
            {"expected_version": report.lock_version - 1, "signoff_confirmed": True}, format="json",
        )
        self.assertEqual(repeated.status_code, 200, repeated.data)
        self.assertEqual(report.versions.count(), 1)
        admin = self.make_user("eye-final-admin", {"clinic_admin"}, self.clinic, self.branch, profile=True)
        self.client.force_authenticate(admin)
        unauthorized_retry = self.client.post(
            f"/api/reports/eye-health/{report.pk}/finalize/",
            {"expected_version": report.lock_version, "signoff_confirmed": True}, format="json",
        )
        self.assertEqual(unauthorized_retry.status_code, 403)

    def test_patient_and_clinician_formats_share_version_and_clean_gate(self):
        report = self.save_draft(structured_findings={
            "fundus_quality": "good",
            "right": {"visual_field_reliability": "reliable", "visual_field_result": "within_expected_limits", "ght": "within_normal_limits", "vfi": "98"},
            "left": {"visual_field_reliability": "reliable", "visual_field_result": "within_expected_limits", "ght": "within_normal_limits", "vfi": "97"},
        })
        for audience in ("patient", "clinician"):
            preview = self.client.post(
                f"/api/reports/eye-health/{report.pk}/preview/",
                {"report_format": audience}, format="json",
            )
            self.assertEqual(preview.status_code, 200)
            text = " ".join(page.extract_text() or "" for page in PdfReader(BytesIO(preview.content)).pages)
            self.assertIn("DRAFT — NOT FOR DISTRIBUTION", text)
            self.assertIn("Diabetic Retinal Assessment", text)
            self.assertIn("Glaucoma-Risk Assessment", text)
            self.assertIn("Clinical sign-off", text)
            self.assertNotIn("What we found in the retina", text)
            self.assertNotIn("What we found relating to glaucoma risk", text)
            if audience == "patient":
                self.assertNotIn("Detailed clinical findings", text)
                self.assertNotIn("Visual field index", text)
            else:
                self.assertIn("Clinician Report", text)
                self.assertIn("Detailed clinical findings", text)
                self.assertIn("Visual field index", text)
        report.refresh_from_db()
        report = self.preview_and_finalize(report)
        version_id = report.finalized_version_id
        blocked_clean = self.client.get(
            f"/api/reports/eye-health/{report.pk}/pdf/?report_format=patient"
        )
        self.assertEqual(blocked_clean.status_code, 200)
        blocked_text = " ".join(page.extract_text() or "" for page in PdfReader(BytesIO(blocked_clean.content)).pages)
        self.assertIn("DRAFT — NOT FOR DISTRIBUTION", blocked_text)
        EncounterFinancialRecord.objects.update_or_create(
            encounter=self.encounter,
            defaults={
                "status": EncounterFinancialRecord.Status.CAPTURED,
                "financially_releasable": True,
                "captured_at": timezone.now(),
            },
        )
        clean_patient = self.client.get(
            f"/api/reports/eye-health/{report.pk}/pdf/?report_format=patient"
        )
        clean_clinician = self.client.get(
            f"/api/reports/eye-health/{report.pk}/pdf/?report_format=clinician"
        )
        for response in (clean_patient, clean_clinician):
            self.assertEqual(response.status_code, 200)
            self.assertNotIn(
                "DRAFT — NOT FOR DISTRIBUTION",
                " ".join(page.extract_text() or "" for page in PdfReader(BytesIO(response.content)).pages),
            )
        report.refresh_from_db()
        for audience, response in (("patient", clean_patient), ("clinician", clean_clinician)):
            artifact = report.finalized_version.audience_artifacts[audience]
            self.assertEqual(hashlib.sha256(response.content).hexdigest(), artifact["sha256"])
        self.assertNotEqual(clean_patient.content, clean_clinician.content)
        self.assertEqual(report.finalized_version_id, version_id)
        self.assertEqual(report.versions.count(), 1)

    def test_completed_complimentary_non_cash_report_allows_clean_pdf_without_capture(self):
        report = self.preview_and_finalize(self.save_draft())
        EncounterFinancialRecord.objects.update_or_create(
            encounter=self.encounter,
            defaults={
                "disposition": EncounterFinancialRecord.Disposition.COMPLIMENTARY,
                "status": EncounterFinancialRecord.Status.READY_FOR_RELEASE,
                "gross_amount": 15000,
                "allocated_amount": 0,
                "outstanding_amount": 0,
                "financially_releasable": True,
                "captured_at": None,
                "payer_type": "waived",
                "payer_organization": None,
                "collecting_organization": None,
                "collector_type": "none",
                "payment_method": "waived",
            },
        )
        response = self.client.get(f"/api/reports/eye-health/{report.pk}/pdf/?report_format=patient")
        self.assertEqual(response.status_code, 200)
        text = " ".join(page.extract_text() or "" for page in PdfReader(BytesIO(response.content)).pages)
        self.assertNotIn("DRAFT — NOT FOR DISTRIBUTION", text)
        correction = self.client.post(f"/api/reports/eye-health/{report.pk}/correction/", {
            "reason": "Amend a report after its clean PDF was accessed",
        }, format="json")
        self.assertEqual(correction.status_code, 409, correction.data)
        report.refresh_from_db()
        self.assertEqual(report.status, report.Status.FINALIZED)
        correction_url = f"/api/reports/eye-health/{report.pk}/correction/"
        request_payload = {
            "expected_version": report.lock_version, "request_amendment": True,
            "reason": "Review the already accessed targeted report",
        }
        requested = self.client.post(correction_url, request_payload, format="json")
        self.assertEqual(requested.status_code, 202, requested.data)
        self.assertEqual(self.client.post(correction_url, request_payload, format="json").data, requested.data)
        decision_url = f"/api/ops/clinical-reports/eye-health/{report.pk}/amendment-decision/"
        decision = {
            "expected_version": report.finalized_version_id, "decision": "approved", "reason": "Independent clinical review",
            "amendment_request_id": requested.data["amendment_request_id"],
        }
        reviewer = self.make_user("targeted-amendment-reviewer", {"sentinel_ops", "reviewer"}, profile=True)
        UserSecurityProfile.objects.create(user=reviewer, is_internal_sentinel_staff=True)
        reviewer_client = APIClient()
        reviewer_client.force_authenticate(reviewer)
        accepted = reviewer_client.post(decision_url, decision, format="json")
        self.assertEqual(accepted.status_code, 200, accepted.data)
        withdrawn = self.client.post(correction_url, {
            "expected_version": report.lock_version, "withdraw_amendment": True,
            "amendment_request_id": requested.data["amendment_request_id"], "reason": "Request withdrawn before drafting",
        }, format="json")
        self.assertEqual(withdrawn.status_code, 200, withdrawn.data)
        self.assertEqual(reviewer_client.post(decision_url, decision, format="json").status_code, 409)
        report.refresh_from_db()
        self.assertEqual(report.finalized_version_id, decision["expected_version"])

    def test_standard_ready_for_release_record_still_requires_capture_for_clean_pdf(self):
        report = self.preview_and_finalize(self.save_draft())
        EncounterFinancialRecord.objects.update_or_create(
            encounter=self.encounter,
            defaults={
                "disposition": EncounterFinancialRecord.Disposition.STANDARD,
                "status": EncounterFinancialRecord.Status.READY_FOR_RELEASE,
                "financially_releasable": True,
                "captured_at": None,
            },
        )
        response = self.client.get(f"/api/reports/eye-health/{report.pk}/pdf/?report_format=patient")
        self.assertEqual(response.status_code, 200)
        text = " ".join(page.extract_text() or "" for page in PdfReader(BytesIO(response.content)).pages)
        self.assertIn("DRAFT — NOT FOR DISTRIBUTION", text)

    def test_hospital_requires_exact_release_and_repeated_release_does_not_charge(self):
        referral = HospitalReferral.objects.create(
            referral_id="SNT-REF-EYE-RELEASE", source_hospital=self.hospital,
            patient=self.patient, first_name=self.patient.first_name, last_name=self.patient.last_name,
            reason_for_referral="Synthetic targeted screening", matched_clinic=self.clinic,
        )
        self.encounter.source_type = "hospital_referral"
        self.encounter.payment_responsibility = "hospital"
        self.encounter.originating_organization = self.hospital
        self.encounter.hospital_referral = referral
        self.encounter.save()
        report = self.preview_and_finalize(self.save_draft())
        EncounterFinancialRecord.objects.update_or_create(
            encounter=self.encounter,
            defaults={
                "service_pathway": EncounterFinancialRecord.ServicePathway.HOSPITAL_REFERRED,
                "status": EncounterFinancialRecord.Status.CAPTURED,
                "financially_releasable": True,
                "captured_at": timezone.now(),
            },
        )
        hospital_user = self.make_user("eye-hospital-release", {"hospital_admin"}, self.hospital)
        self.client.force_authenticate(hospital_user)
        denied = self.client.get(f"/api/reports/eye-health/{report.pk}/pdf/?report_format=clinician")
        self.assertEqual(denied.status_code, 403)
        ops = self.make_user("eye-release-ops", {"ops_admin"})
        UserSecurityProfile.objects.create(user=ops, is_internal_sentinel_staff=True)
        self.client.force_authenticate(ops)
        blocked = self.client.post(f"/api/reports/eye-health/{report.pk}/release-hospital/", {}, format="json")
        self.assertEqual(blocked.status_code, 409, getattr(blocked, "data", None))
        approved = self.client.post(
            f"/api/reports/eye-health/{report.pk}/ops-approve/",
            {"note": "Synthetic Ops review complete."}, format="json",
        )
        self.assertEqual(approved.status_code, 200, getattr(approved, "data", None))
        report.refresh_from_db()
        self.assertEqual(report.review_status, report.ReviewStatus.APPROVED)
        self.assertEqual(report.signed_by, self.optometrist)
        self.assertEqual(report.ops_reviewed_by, ops)
        first = self.client.post(f"/api/reports/eye-health/{report.pk}/release-hospital/", {}, format="json")
        self.assertEqual(first.status_code, 200, getattr(first, "data", None))
        second = self.client.post(f"/api/reports/eye-health/{report.pk}/release-hospital/", {}, format="json")
        self.assertEqual(second.status_code, 200)
        report.refresh_from_db()
        self.assertEqual(report.hospital_released_version_id, report.finalized_version_id)
        self.client.force_authenticate(hospital_user)
        allowed = self.client.get(f"/api/reports/eye-health/{report.pk}/pdf/?report_format=clinician")
        self.assertEqual(allowed.status_code, 200)
        from unittest.mock import patch
        from ops.models import OpsAuditLog
        from organizations.models import PartnerNotification

        original = report.finalized_version
        correction_url = f"/api/reports/eye-health/{report.pk}/correction/"
        self.client.force_authenticate(self.optometrist)
        requested = self.client.post(correction_url, {
            "expected_version": report.lock_version, "request_amendment": True, "reason": "Correct released clinical advice",
        }, format="json")
        self.assertEqual(requested.status_code, 202, requested.data)
        reviewer = self.make_user("eye-replacement-reviewer", {"sentinel_ops", "reviewer"}, profile=True)
        UserSecurityProfile.objects.create(user=reviewer, is_internal_sentinel_staff=True)
        review_client = APIClient()
        review_client.force_authenticate(reviewer)
        review_base = f"/api/ops/clinical-reports/eye-health/{report.pk}/"
        accepted = review_client.post(f"{review_base}amendment-decision/", {
            "amendment_request_id": requested.data["amendment_request_id"], "expected_version": original.pk,
            "decision": "approved", "reason": "Clinical amendment is justified",
        }, format="json")
        self.assertEqual(accepted.status_code, 200, accepted.data)
        opened = self.client.post(correction_url, {
            "expected_version": report.lock_version, "open_approved_amendment": True,
        }, format="json")
        self.assertEqual(opened.status_code, 200, opened.data)
        report = self.preview_and_finalize(self.save_draft(advice="Corrected advice for redistribution."))
        candidate = report.amendment_candidate
        self.assertEqual(report.finalized_version_id, original.pk)
        self.assertEqual(candidate.source_version_id, original.pk)
        from encounters.serializers import ScreeningEncounterSerializer
        combined_projection = ScreeningEncounter.objects.get(pk=self.encounter.pk)
        combined_projection.programme = "combined_assessment"
        progress = ScreeningEncounterSerializer().get_combined_progress(combined_projection)
        self.assertEqual(progress["targeted"], "finalized")
        self.assertEqual(progress["targeted_amendment"], "awaiting_independent_review")
        queue = review_client.get("/api/ops/clinical-reports/", {"status": "amendment_review"})
        self.assertTrue(any(row["kind"] == "eye_health" and row["id"] == report.pk for row in queue.data))
        release_url = f"{review_base}amendment-release/"
        release_payload = {"candidate_version": candidate.pk, "decision": "issue", "reason": "Verified corrected signed advice"}
        self.assertEqual(review_client.post(release_url, release_payload, format="json").status_code, 409)
        preview = review_client.get(release_url, {"candidate_version": candidate.pk})
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(hashlib.sha256(preview.content).hexdigest(), candidate.audience_artifacts["clinician"]["sha256"])
        issued = review_client.post(release_url, release_payload, format="json")
        self.assertEqual(issued.status_code, 200, issued.data)
        report.refresh_from_db()
        self.assertEqual(report.finalized_version_id, candidate.pk)
        self.assertEqual(report.hospital_released_version_id, original.pk)
        combined_projection.refresh_from_db()
        combined_projection.programme = "combined_assessment"
        self.assertEqual(ScreeningEncounterSerializer().get_combined_progress(combined_projection)["targeted_amendment"], "awaiting_hospital_redistribution")
        self.client.force_authenticate(hospital_user)
        pdf_url = f"/api/reports/eye-health/{report.pk}/pdf/?report_format=clinician"
        self.assertEqual(self.client.get(pdf_url).content, allowed.content)
        with patch("finance.services.capture_finance_for_hospital_publication") as capture:
            redistributed = review_client.post(f"/api/reports/eye-health/{report.pk}/release-hospital/", {}, format="json")
            self.assertEqual(redistributed.status_code, 200, redistributed.data)
            capture.assert_not_called()
        self.assertEqual(hashlib.sha256(self.client.get(pdf_url).content).hexdigest(), candidate.audience_artifacts["clinician"]["sha256"])
        self.assertTrue(OpsAuditLog.objects.filter(
            action="targeted_report_released", metadata__report_version_id=candidate.pk,
            metadata__previous_version_id=original.pk, metadata__hospital_id=self.hospital.pk,
            metadata__is_amendment_redistribution=True,
        ).exists())
        self.assertTrue(PartnerNotification.objects.filter(
            recipient=hospital_user, entity_type="targeted_report_version", entity_id=str(candidate.pk),
        ).exists())
        self.client.force_authenticate(self.optometrist)
        superseded = self.client.get(pdf_url, {"report_format": "clinician", "superseded_version": original.pk})
        self.assertEqual(superseded.status_code, 200)
        self.assertEqual(superseded.content, allowed.content)

    def test_controlled_correction_preserves_first_version(self):
        report = self.preview_and_finalize(self.save_draft())
        original = report.finalized_version
        opened = self.client.post(
            f"/api/reports/eye-health/{report.pk}/correction/",
            {"reason": "Synthetic correction reason"}, format="json",
        )
        self.assertEqual(opened.status_code, 200, opened.data)
        report.refresh_from_db()
        self.assertEqual(report.correction_source_version_id, original.pk)
        repeated = self.client.post(
            f"/api/reports/eye-health/{report.pk}/correction/",
            {"reason": "Synthetic correction reason"}, format="json",
        )
        self.assertEqual(repeated.status_code, 200, repeated.data)
        report = self.save_draft(advice="Corrected synthetic advice.")
        report = self.preview_and_finalize(report)
        self.assertEqual(report.versions.count(), 2)
        corrected = report.finalized_version
        self.assertEqual(corrected.source_version_id, original.pk)
        self.assertEqual(corrected.purpose, "correction")
        self.assertEqual(corrected.correction_note, "Synthetic correction reason")
        original.refresh_from_db()
        self.assertEqual(original.clinical_snapshot["advice"], "Arrange a synthetic routine examination.")

    def test_selected_visual_field_pdfs_put_right_eye_first_and_preserve_pages(self):
        png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        )
        selected_image = ImageUpload.objects.create(
            image_upload_id="IMG-SELECTED", encounter=self.encounter, patient=self.patient,
            eye_laterality="right", image_file=SimpleUploadedFile("selected.png", png, content_type="image/png"),
        )
        unselected_image = ImageUpload.objects.create(
            image_upload_id="IMG-UNSELECTED", encounter=self.encounter, patient=self.patient,
            eye_laterality="left", image_file=SimpleUploadedFile("unselected.png", png, content_type="image/png"),
        )
        first = OcularInvestigation.objects.create(
            investigation_id="INV-VF-1", encounter=self.encounter, investigation_type="visual_field",
            laterality="right", original_filename="right.pdf",
            file=SimpleUploadedFile("right.pdf", labelled_pdf("Synthetic right field", 2), content_type="application/pdf"),
        )
        second = OcularInvestigation.objects.create(
            investigation_id="INV-VF-2", encounter=self.encounter, investigation_type="visual_field",
            laterality="left", original_filename="left.pdf",
            file=SimpleUploadedFile("left.pdf", labelled_pdf("Synthetic left field"), content_type="application/pdf"),
        )
        report = self.preview_and_finalize(self.save_draft(
            selected_fundus_upload_ids=[selected_image.pk],
            selected_visual_field_investigation_ids=[second.pk, first.pk],
        ))
        manifest = report.finalized_version.attachment_manifest
        fundus = [item for item in manifest if item["kind"] == "fundus"]
        self.assertEqual([item["id"] for item in fundus], [selected_image.pk])
        self.assertNotIn(unselected_image.pk, [item["id"] for item in fundus])
        visual = [item for item in manifest if item["kind"] == "visual_field_pdf"]
        self.assertEqual([item["id"] for item in visual], [first.pk, second.pk])
        self.assertEqual([item["page_count"] for item in visual], [2, 1])
        with get_private_clinical_storage().open(report.finalized_version.pdf_object_key, "rb") as source:
            merged = PdfReader(BytesIO(source.read()))
        # The sectioned assessment body now spans two pages for this fixture,
        # followed by one selected fundus page and the three selected visual-field
        # PDF pages (2 + 1), so all selected attachments must still be preserved.
        self.assertEqual(len(merged.pages), 6)
        self.assertEqual(
            [page.extract_text().strip() for page in merged.pages[-3:]],
            ["Synthetic right field", "Synthetic right field", "Synthetic left field"],
        )
        other = ScreeningEncounter.objects.create(
            encounter_id="ENC-EYE-BAD-PDF", patient=self.patient, encounter_date=date.today(),
            programme="eye_health_screening", service_package=ScreeningEncounter.ServicePackage.EYE_HEALTH_SCREENING,
            service_branch=self.branch,
        )
        bad = OcularInvestigation.objects.create(
            investigation_id="INV-BAD", encounter=other, investigation_type="visual_field",
            laterality="right", original_filename="bad.pdf",
            file=SimpleUploadedFile("bad.pdf", b"not a pdf", content_type="application/pdf"),
        )
        response = self.client.post(
            f"/api/reports/eye-health/encounter/{other.pk}/",
            {"outcome": "inconclusive_repeat", "advice": "Repeat.",
             "selected_visual_field_investigation_ids": [bad.pk]}, format="json",
        )
        self.assertIn(response.status_code, {200, 201})
        bad_report = EyeHealthScreeningReport.objects.get(encounter=other)
        blocked = self.client.post(f"/api/reports/eye-health/{bad_report.pk}/preview/", {}, format="json")
        self.assertEqual(blocked.status_code, 400)
        self.assertFalse(bad_report.versions.exists())

    def test_exact_role_clinic_and_branch_boundaries(self):
        report = self.save_draft()
        users = [
            self.make_user("eye-admin", {"clinic_admin"}, self.clinic, self.branch, profile=True),
            self.make_user("eye-wrong-branch", {"optometrist"}, self.clinic, self.other_branch, profile=True),
            self.make_user("eye-super", set(), self.clinic, self.branch, profile=True, superuser=True),
            self.make_user("eye-other", {"optometrist"}, self.other_clinic, profile=True),
            self.make_user("eye-hospital", {"hospital_admin"}, self.hospital, profile=True),
        ]
        for user in users:
            self.client.force_authenticate(user)
            response = self.client.post(
                f"/api/reports/eye-health/encounter/{self.encounter.pk}/",
                {"advice": "Denied"}, format="json",
            )
            self.assertIn(response.status_code, {400, 403, 404})
        combined = self.make_user(
            "eye-combined-role", {"clinic_admin", "optometrist"}, self.clinic, self.branch, profile=True
        )
        self.client.force_authenticate(combined)
        allowed = self.client.post(
            f"/api/reports/eye-health/encounter/{self.encounter.pk}/",
            {"advice": "Combined-role correction", "expected_version": report.lock_version}, format="json",
        )
        self.assertEqual(allowed.status_code, 200, allowed.data)
        report.refresh_from_db()

        super_optometrist = self.make_user(
            "eye-super-opto", {"clinic_admin", "ops_admin", "finance_admin", "optometrist"},
            self.clinic, self.branch, profile=True, superuser=True,
        )
        self.client.force_authenticate(super_optometrist)
        allowed_super = self.client.post(
            f"/api/reports/eye-health/encounter/{self.encounter.pk}/",
            {"advice": "Explicit superuser clinical role", "expected_version": report.lock_version}, format="json",
        )
        self.assertEqual(allowed_super.status_code, 200, allowed_super.data)

        self.client.force_authenticate(user=None)
        anonymous = self.client.get(f"/api/reports/eye-health/encounter/{self.encounter.pk}/")
        self.assertIn(anonymous.status_code, {401, 403})

    def test_clinic_register_includes_targeted_drafts_with_branch_scope(self):
        report = self.save_draft()
        other = ScreeningEncounter.objects.create(
            encounter_id="ENC-EYE-OTHER-BRANCH", patient=self.patient,
            encounter_date=self.encounter.encounter_date, service_branch=self.other_branch,
        )
        EyeHealthScreeningReport.objects.create(encounter=other)
        StructuredReport.objects.create(
            encounter=other, patient=self.patient, report_id="RPT-REGISTER-OTHER",
            review_date=other.encounter_date, report_status="draft",
        )
        HistoricalReportDocument.objects.create(
            encounter=other, patient=self.patient, title="Out of scope",
            report_date=other.encounter_date, uploaded_by=self.optometrist, document="synthetic/other.pdf",
        )
        visible_historical = HistoricalReportDocument.objects.create(
            encounter=self.encounter, patient=self.patient, title="In scope",
            report_date=self.encounter.encounter_date, uploaded_by=self.optometrist, document="synthetic/visible.pdf",
        )
        ocular_encounter = ScreeningEncounter.objects.create(
            encounter_id="ENC-REGISTER-OCULAR", patient=self.patient,
            encounter_date=self.encounter.encounter_date, service_branch=self.branch,
            programme="ocular_diagnostics", service_package=ScreeningEncounter.ServicePackage.COMPREHENSIVE_OCULAR,
        )
        ocular = OcularDiagnosticAssessment.objects.create(
            encounter=ocular_encounter, anterior_eye_findings="Synthetic finding",
        )
        response = self.client.get("/api/reports/clinic/", {"status": "draft"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            {(row["report_type"], row["id"]) for row in response.data},
            {("targeted", report.pk), ("ocular", ocular.pk)},
        )
        historical = self.client.get("/api/reports/clinic/", {"status": "historical"})
        self.assertEqual(historical.status_code, 200)
        self.assertEqual([row["report_id"] for row in historical.data], [visible_historical.historical_report_id])

    def test_stale_draft_save_is_a_controlled_conflict(self):
        report = self.save_draft()
        response = self.client.post(
            f"/api/reports/eye-health/encounter/{self.encounter.pk}/",
            {"advice": "Stale overwrite", "expected_version": report.lock_version - 1},
            format="json",
        )
        self.assertEqual(response.status_code, 409)
        report.refresh_from_db()
        self.assertEqual(report.advice, "Arrange a synthetic routine examination.")

    def test_combined_bundle_keeps_issued_diabetic_report_first(self):
        self.encounter.service_package = ScreeningEncounter.ServicePackage.COMBINED
        self.encounter.programme = "combined_assessment"
        self.encounter.save()
        eye_report = self.preview_and_finalize(self.save_draft())
        diabetic_pdf = labelled_pdf("UNCHANGED DIABETIC REPORT COMPONENT")
        key = "clinical-documents/reports/synthetic-diabetic.pdf"
        get_private_clinical_storage().save(key, ContentFile(diabetic_pdf))
        diabetic_report = StructuredReport.objects.create(
            report_id="RPT-COMBINED-DIABETIC", encounter=self.encounter, patient=self.patient,
            review_date=date.today(), report_status="issued",
        )
        version = StructuredReportVersion.objects.create(
            report=diabetic_report, version_number=1, clinical_snapshot={"synthetic": True},
            checksum_sha256=hashlib.sha256(b"synthetic").hexdigest(), purpose="initial",
            pdf_object_key=key, pdf_checksum_sha256=hashlib.sha256(diabetic_pdf).hexdigest(),
            pdf_size=len(diabetic_pdf), editor=self.optometrist,
        )
        StructuredReport.objects.filter(pk=diabetic_report.pk).update(issued_version=version)
        self.encounter.refresh_from_db()
        self.encounter.update_status_from_related_records()
        EncounterFinancialRecord.objects.update_or_create(
            encounter=self.encounter,
            defaults={
                "status": EncounterFinancialRecord.Status.CAPTURED,
                "financially_releasable": True,
                "captured_at": timezone.now(),
            },
        )
        response = self.client.get(
            f"/api/reports/eye-health/combined/{self.encounter.pk}/bundle/?report_format=clinician"
        )
        self.assertEqual(response.status_code, 200)
        unavailable_patient_bundle = self.client.get(
            f"/api/reports/eye-health/combined/{self.encounter.pk}/bundle/?report_format=patient"
        )
        self.assertEqual(unavailable_patient_bundle.status_code, 409)
        bundle = PdfReader(BytesIO(response.content))
        self.assertIn("UNCHANGED DIABETIC REPORT COMPONENT", bundle.pages[0].extract_text())
        self.assertIn("Diabetic Retinal and Glaucoma-Risk Assessment Report", bundle.pages[1].extract_text())
        from django.core import mail, signing
        from reports.audience_artifacts import store_pdf_artifacts
        from reports.secure_patient_access import TOKEN_SALT

        patient_component = labelled_pdf("DIABETIC PATIENT VERSION")
        artifacts = store_pdf_artifacts("synthetic/combined-diabetic", {"patient": patient_component})
        StructuredReportVersion.objects.filter(pk=version.pk).update(audience_artifacts=artifacts)
        self.patient.email = "synthetic-combined@example.test"
        self.patient.save(update_fields=["email"])
        with override_settings(FRONTEND_URL="https://test.example.test", EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend"):
            with self.captureOnCommitCallbacks(execute=True):
                access = self.client.post(f"/api/reports/encounter/{self.encounter.pk}/patient-access/", {
                    "pathway": "combined", "versions": {"diabetic": version.pk, "targeted": eye_report.finalized_version_id},
                    "recipient": self.patient.email, "recipient_confirmed": True, "consent_confirmed": True,
                }, format="json")
            self.assertEqual(access.status_code, 201, access.data)
            self.assertEqual(len(mail.outbox), 1)
            redeemed = APIClient().post("/api/reports/patient-access/redeem/", {
                "token": signing.Signer(salt=TOKEN_SALT).sign(str(access.data["id"])), "code": access.data["access_code"],
            }, format="json")
        self.assertEqual(redeemed.status_code, 200)
        patient_bundle = PdfReader(BytesIO(redeemed.content))
        self.assertIn("DIABETIC PATIENT VERSION", patient_bundle.pages[0].extract_text())
        self.assertNotIn("UNCHANGED DIABETIC REPORT COMPONENT", patient_bundle.pages[0].extract_text())
        self.assertGreater(len(patient_bundle.pages), 1)
        correction = self.client.post(f"/api/reports/eye-health/{eye_report.pk}/correction/", {
            "reason": "Amend an accessed combined assessment",
        }, format="json")
        self.assertEqual(correction.status_code, 409, correction.data)
        eye_report.refresh_from_db()
        referral = HospitalReferral.objects.create(
            referral_id="SNT-REF-COMBINED-SCOPE", source_hospital=self.hospital,
            patient=self.patient, first_name=self.patient.first_name, last_name=self.patient.last_name,
            reason_for_referral="Synthetic combined assessment", matched_clinic=self.clinic,
        )
        ScreeningEncounter.objects.filter(pk=self.encounter.pk).update(hospital_referral=referral)
        EyeHealthScreeningReport.objects.filter(pk=eye_report.pk).update(
            hospital_released_version_id=eye_report.finalized_version_id, hospital_released_at=timezone.now(),
        )
        hospital_user = self.make_user("combined-release-scope", {"hospital_admin"}, self.hospital)
        self.client.force_authenticate(hospital_user)
        blocked_bundle = self.client.get(
            f"/api/reports/eye-health/combined/{self.encounter.pk}/bundle/?report_format=clinician"
        )
        self.assertEqual(blocked_bundle.status_code, 403)

    def test_targeted_title_limitation_and_safe_deterministic_wording(self):
        findings = {
            "fundus_quality": "mildly_limited",
            "optic_disc": ["possible_physiological_cupping"],
            "retinal_vessels": ["no_concerning_feature"],
            "retina_macula": ["no_visible_abnormality"],
            "right": {"visual_field_reliability": "reduced_reliability", "visual_field_result": "essentially_full", "ght": "borderline"},
            "left": {"visual_field_reliability": "reliable", "visual_field_result": "within_expected_limits", "ght": "within_normal_limits"},
            "iop_interpretation": "within_expected_range",
            "visual_acuity_interpretation": "within_expected_range",
            "clinical_interpretation": "no_immediate_concern",
        }
        wording = generate_suggested_wording(findings)
        self.assertIn("subtle changes may not be detectable", wording)
        self.assertIn("does not exclude glaucoma", wording)
        self.assertIn("No immediate concern was identified within the areas assessed", wording)
        for prohibited in ("Eyes normal", "No ocular disease", "No glaucoma", "No diabetic retinopathy"):
            self.assertNotIn(prohibited, wording)
        report = self.preview_and_finalize(self.save_draft(
            outcome="no_immediate_concern", structured_findings=findings,
            generated_suggestion="Client text must not be trusted",
        ))
        snapshot = report.finalized_version.clinical_snapshot
        self.assertEqual(snapshot["structured_findings"]["fundus_quality"], "mildly_limited")
        self.assertEqual(snapshot["clinical_summary"], "No immediate concern was identified within the areas assessed.")
        self.assertNotEqual(snapshot["generated_suggestion"], "Client text must not be trusted")
        with get_private_clinical_storage().open(report.finalized_version.pdf_object_key, "rb") as source:
            text = "\n".join(page.extract_text() or "" for page in PdfReader(BytesIO(source.read())).pages)
        self.assertIn("Retinal and Glaucoma-Risk Assessment Report", text)
        self.assertNotIn("Diabetic Retinal", text)
        self.assertIn(LIMITATION, text.replace("\n", " "))
        self.assertNotIn("No diabetic retinopathy", text)

    def test_explicit_regeneration_does_not_happen_on_ordinary_save(self):
        report = self.save_draft(
            structured_findings={"fundus_quality": "good"},
            clinical_summary="Clinician-edited wording must survive.",
        )
        response = self.client.post(
            f"/api/reports/eye-health/encounter/{self.encounter.pk}/",
            {
                "expected_version": report.lock_version,
                "structured_findings": {"fundus_quality": "ungradable"},
                "clinical_summary": "Clinician-edited wording must survive.",
            }, format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["clinical_summary"], "Clinician-edited wording must survive.")
        response = self.client.post(
            f"/api/reports/eye-health/encounter/{self.encounter.pk}/",
            {
                "expected_version": response.data["lock_version"],
                "structured_findings": {"fundus_quality": "ungradable"},
                "regenerate_suggested_wording": True,
            }, format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIn("could not be assessed reliably", response.data["clinical_summary"])

    def test_contradictory_or_ungradable_reassurance_is_blocked(self):
        self.client.force_authenticate(self.optometrist)
        contradictory = self.client.post(
            f"/api/reports/eye-health/encounter/{self.encounter.pk}/",
            {"structured_findings": {"optic_disc": ["no_concerning_feature", "disc_haemorrhage"]}},
            format="json",
        )
        self.assertEqual(contradictory.status_code, 400)
        report = self.save_draft(
            outcome="no_immediate_concern",
            structured_findings={"fundus_quality": "ungradable"},
        )
        preview = self.client.post(f"/api/reports/eye-health/{report.pk}/preview/", {}, format="json")
        self.assertEqual(preview.status_code, 400)
        self.assertIn("cannot support the reassuring outcome", str(preview.data))

    def test_package_correction_requires_confirmation_preserves_data_and_locks_after_version(self):
        OcularDiagnosticAssessment.objects.create(
            encounter=self.encounter, presenting_complaint="Synthetic preserved complaint"
        )
        existing_investigation = OcularInvestigation.objects.create(
            investigation_id="INV-PRESERVE", encounter=self.encounter, investigation_type="visual_field",
            laterality="both", file=SimpleUploadedFile("preserve.pdf", synthetic_pdf()),
        )
        self.encounter.service_package = ScreeningEncounter.ServicePackage.COMPREHENSIVE_OCULAR
        self.encounter.programme = "ocular_diagnostics"
        self.encounter.save()
        self.client.force_authenticate(self.optometrist)
        url = f"/api/encounters/{self.encounter.pk}/service-package/"
        missing = self.client.post(url, {
            "service_package": ScreeningEncounter.ServicePackage.COMBINED,
            "reason": "Synthetic package correction",
        }, format="json")
        self.assertEqual(missing.status_code, 400)
        changed = self.client.post(url, {
            "service_package": ScreeningEncounter.ServicePackage.COMBINED,
            "reason": "Synthetic package correction", "diabetic_confirmed": True,
        }, format="json")
        self.assertEqual(changed.status_code, 200, changed.data)
        self.encounter.refresh_from_db()
        self.assertEqual(self.encounter.programme, "combined_assessment")
        self.assertEqual(self.encounter.ocular_assessment.presenting_complaint, "Synthetic preserved complaint")
        self.assertTrue(self.encounter.ocular_investigations.filter(pk=existing_investigation.pk).exists())
        self.assertFalse(StructuredReport.objects.filter(encounter=self.encounter).exists())
        report = self.preview_and_finalize(self.save_draft())
        locked = self.client.post(url, {
            "service_package": ScreeningEncounter.ServicePackage.EYE_HEALTH_SCREENING,
            "reason": "Must be locked",
        }, format="json")
        self.assertEqual(locked.status_code, 409)
        opened = self.client.post(
            f"/api/reports/eye-health/{report.pk}/correction/",
            {"reason": "Correct package through controlled report correction"}, format="json",
        )
        self.assertEqual(opened.status_code, 200, opened.data)
        controlled = self.client.post(url, {
            "service_package": ScreeningEncounter.ServicePackage.EYE_HEALTH_SCREENING,
            "reason": "Corrected within versioned report workflow",
        }, format="json")
        self.assertEqual(controlled.status_code, 200, controlled.data)
        report.finalized_version.refresh_from_db()
        self.assertEqual(
            report.finalized_version.clinical_snapshot["service_package"],
            ScreeningEncounter.ServicePackage.COMBINED,
        )
