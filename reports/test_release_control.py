from datetime import date
from decimal import Decimal
from io import BytesIO
from unittest.mock import patch
import tempfile

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from rest_framework.test import APIClient
from pypdf import PdfReader

from encounters.models import ScreeningEncounter
from finance.models import AllocationRule, PartnerContract, PricingRule, OrganizationWallet
from finance.services import (
    price_encounter,
    release_wallet_reservation,
    reserve_financial_record_from_originating_wallet,
    top_up_wallet,
)
from ops.models import OpsAuditLog
from organizations.models import Organization, OrganizationBranch, OrganizationProfile, PartnerNotification
from patients.models import Patient
from referrals.models import HospitalReferral
from referrals.serializers import HospitalReferralSerializer
from reports.clinical_integrity import accept_responsibility, create_version_if_changed
from reports.models import ReportStatusEvent, StructuredReport, StructuredReportVersion
from users.models import (
    ClinicalProfessionalProfile,
    UserBranchAccess,
    UserOrganization,
    UserSecurityProfile,
)

class ReleaseControlTestCase(TestCase):
    def setUp(self):
        self.private_storage = tempfile.TemporaryDirectory()
        self.storage_settings = override_settings(
            CLINICAL_ASSETS_USE_PRIVATE_OBJECT_STORAGE=False,
            PRIVATE_CLINICAL_ASSETS_ROOT=self.private_storage.name,
        )
        self.storage_settings.enable()
        self.client = APIClient()
        self.clinic = Organization.objects.create(
            clinic_id="CLINIC-RC", name="Release Clinic", organization_type="clinic"
        )
        self.hospital = Organization.objects.create(
            clinic_id="HOSP-RC", name="Release Hospital", organization_type="hospital"
        )
        self.other_hospital = Organization.objects.create(
            clinic_id="HOSP-OTHER", name="Other Hospital", organization_type="hospital"
        )
        self.branch = OrganizationBranch.objects.create(
            organization=self.clinic, branch_code="RC-MAIN", name="Main", is_head_office=True
        )
        self.clinic_user = self.make_user("clinic-rc", "clinic_admin", self.clinic)
        self.clinic_user.groups.add(Group.objects.get_or_create(name="optometrist")[0])
        UserBranchAccess.objects.create(user=self.clinic_user, branch=self.branch, is_default=True)
        ClinicalProfessionalProfile.objects.create(
            user=self.clinic_user,
            display_name="Dr Clinic",
            professional_role="Optometrist",
            registration_number="OD-RC-1",
            registration_body="Test Registration Body",
            qualifications="Optometrist",
            signature_name="Dr Clinic",
            is_verified=True,
        )
        self.hospital_user = self.make_user("hospital-rc", "hospital_admin", self.hospital)
        self.other_hospital_user = self.make_user(
            "hospital-other", "hospital_admin", self.other_hospital
        )
        self.ops_user = self.make_user("ops-rc", "ops_admin", None)
        UserSecurityProfile.objects.create(user=self.ops_user, is_internal_sentinel_staff=True)
        self.patient = Patient.objects.create(
            patient_id="PAT-RC",
            first_name="Release",
            last_name="Patient",
            date_of_birth=date(1980, 1, 1),
            sex="female",
            consent_status="completed",
            assigned_clinic=self.clinic,
            assigned_branch=self.branch,
            referral_id="REF-RC",
        )
        self.referral = HospitalReferral.objects.create(
            referral_id="REF-RC",
            source_hospital=self.hospital,
            patient=self.patient,
            matched_clinic=self.clinic,
            first_name="Release",
            last_name="Patient",
            dob=date(1980, 1, 1),
            patient_sex="female",
            reason_for_referral="Retinal assessment",
        )
        self.encounter = ScreeningEncounter.objects.create(
            encounter_id="ENC-RC",
            patient=self.patient,
            encounter_date=date.today(),
            originating_organization=self.hospital,
            hospital_referral=self.referral,
            workflow_route="sentinel_managed",
            service_branch=self.branch,
        )
        self.contract = PartnerContract.objects.create(
            organization=self.hospital,
            name="Release-control hospital contract",
            programme="diabetic_screening",
            status=PartnerContract.Status.ACTIVE,
            effective_from=date(2026, 1, 1),
        )
        self.pricing_rule = PricingRule.objects.create(
            contract=self.contract,
            name="Release-control assessment",
            service_type="retinal_assessment",
            source_type="hospital_referral",
            gross_amount=Decimal("15000.00"),
            effective_from=date(2026, 1, 1),
        )
        AllocationRule.objects.create(
            pricing_rule=self.pricing_rule,
            beneficiary_role=AllocationRule.BeneficiaryRole.SENTINEL,
            calculation_type=AllocationRule.CalculationType.FIXED,
            fixed_amount=Decimal("15000.00"),
        )
        self.wallet = OrganizationWallet.objects.create(
            organization=self.hospital,
            currency="NGN",
        )
        top_up_wallet(self.wallet, Decimal("15000.00"), "release-control-topup")
        self.financial_record = price_encounter(self.encounter, force=True)
        reserve_financial_record_from_originating_wallet(self.financial_record)

    def tearDown(self):
        self.storage_settings.disable()
        self.private_storage.cleanup()
        super().tearDown()

    def make_user(self, username, role, organization):
        user = get_user_model().objects.create_user(username=username, password="test-pass")
        group, _ = Group.objects.get_or_create(name=role)
        user.groups.add(group)
        if organization:
            UserOrganization.objects.create(user=user, organization=organization)
        return user

    def report_payload(self, encounter=None, patient=None, report_id="RPT-RC"):
        return {
            "report_id": report_id,
            "encounter": (encounter or self.encounter).id,
            "patient": (patient or self.patient).id,
            "review_date": str(date.today()),
            "ungradable": True,
            "urgency_outcome": "image_retake",
            "recommendation": "Retake images",
            "clinician_name": "Dr Clinic",
            "professional_role": "Optometrist",
            "registration_number": "OD-RC-1",
        }

    def create_report(self):
        report = StructuredReport.objects.create(
            report_id="RPT-RC",
            encounter=self.encounter,
            patient=self.patient,
            review_date=date.today(),
            ungradable=True,
            urgency_outcome="image_retake",
        )
        with transaction.atomic():
            responsibility, _, _ = accept_responsibility(
                user=self.clinic_user, report=report, clinician_name="Dr Clinic",
                professional_role="Optometrist", registration_number="OD-RC-1",
            )
            create_version_if_changed(
                report=report, editor=self.clinic_user,
                responsibility=responsibility, purpose="initial",
            )
            report.lock_version = 1
            report.save(update_fields=["lock_version", "updated_at"])
        return report

    def submit(self, report):
        report.refresh_from_db()
        self.client.force_authenticate(self.clinic_user)
        preview = self.client.get(f"/api/reports/{report.id}/pdf/", {"preview": "1"})
        self.assertEqual(preview.status_code, 200, getattr(preview, "data", None))
        return self.client.post(
            f"/api/reports/{report.id}/submit-to-ops/",
            {"expected_version": report.lock_version, "resubmission_note": "Corrected as requested"},
            format="json",
        )

    def issue(self, report):
        report.refresh_from_db()
        self.client.force_authenticate(self.ops_user)
        return self.client.post(
            f"/api/ops/reports/{report.id}/approve/",
            {
                "signer_name": "Dr Ops",
                "signer_role": "Ophthalmologist",
                "signer_registration_number": "REG-1",
                "expected_version": report.lock_version,
                "submitted_version": report.submitted_version_id,
            },
            format="json",
        )

    def release(self, report):
        report.refresh_from_db()
        self.client.force_authenticate(self.ops_user)
        return self.client.post(
            f"/api/ops/distribution/{report.id}/release-hospital/",
            {"expected_version": report.lock_version}, format="json"
        )

    def test_patient_delivery_uses_shared_clean_pdf_gate(self):
        from django.core import mail

        self.patient.email = "patient@example.test"
        self.patient.save(update_fields=["email"])
        report = self.create_report()
        self.assertEqual(self.submit(report).status_code, 200)
        self.assertEqual(self.issue(report).status_code, 200)
        self.client.force_authenticate(self.ops_user)
        blocked = self.client.post(
            "/api/reports/patient-deliveries/",
            {"report": report.pk, "recipient": "patient@example.test", "consent_confirmed": True},
            format="json",
        )
        self.assertEqual(blocked.status_code, 402)
        self.assertEqual(self.release(report).status_code, 200)
        allowed = self.client.post(
            "/api/reports/patient-deliveries/",
            {"report": report.pk, "recipient": "patient@example.test", "consent_confirmed": True},
            format="json",
        )
        self.assertEqual(allowed.status_code, 201, getattr(allowed, "data", None))
        denied = self.client.post("/api/reports/patient-deliveries/", {
            "report": report.pk, "recipient": "other@example.test", "consent_confirmed": True,
        }, format="json")
        self.assertEqual(denied.status_code, 400)
        send = f"/api/reports/patient-deliveries/{allowed.data['id']}/send/"
        self.assertEqual(self.client.post(send).status_code, 200)
        self.assertEqual(self.client.post(send).status_code, 200)
        self.assertEqual(len(mail.outbox), 1)
        self.assertNotIn(report.report_id, mail.outbox[0].body)
        report.refresh_from_db()
        self.assertIsNone(report.patient_delivered_at)

    def _legacy_report(self, *, status="issued", grandfathered=True, report_id="RPT-LEGACY-RC"):
        report = StructuredReport.objects.create(
            report_id=report_id,
            encounter=self.encounter,
            patient=self.patient,
            review_date=date.today(),
            ungradable=True,
            urgency_outcome="image_retake",
            report_status=status,
        )
        version = StructuredReportVersion.objects.create(
            report=report,
            version_number=1,
            clinical_snapshot={},
            checksum_sha256="0" * 64,
            responsibility_snapshot={"baseline_source": "system_migration"},
            purpose="legacy_baseline",
            legacy_pdf_unbound=grandfathered,
        )
        if status == "issued":
            report.issued_version = version
            report.save(update_fields=["issued_version", "updated_at"])
        return report

    def test_legacy_issued_unbound_pdf_is_clean_without_retroactive_finance(self):
        report = self._legacy_report()
        self.financial_record.refresh_from_db()
        finance_before = (
            self.financial_record.status,
            self.financial_record.financially_releasable,
            self.financial_record.captured_at,
        )

        self.client.force_authenticate(self.clinic_user)
        response = self.client.get(f"/api/reports/{report.pk}/pdf/")

        self.assertEqual(response.status_code, 200)
        text = "\n".join(page.extract_text() or "" for page in PdfReader(BytesIO(response.content)).pages)
        self.assertNotIn("DRAFT", text)
        self.financial_record.refresh_from_db()
        self.assertEqual(
            (
                self.financial_record.status,
                self.financial_record.financially_releasable,
                self.financial_record.captured_at,
            ),
            finance_before,
        )

    def test_new_unissued_report_remains_watermarked(self):
        report = self.create_report()
        self.client.force_authenticate(self.clinic_user)
        response = self.client.get(f"/api/reports/{report.pk}/pdf/")
        self.assertEqual(response.status_code, 200)
        text = "\n".join(page.extract_text() or "" for page in PdfReader(BytesIO(response.content)).pages)
        self.assertIn("DRAFT", text)

    def test_sentinel_ops_pdf_access_requires_internal_staff_and_preserves_hold(self):
        report = self.create_report()
        report.report_status = "issued"
        report.save(update_fields=["report_status"])
        internal_ops = self.make_user("sentinel-ops-pdf", "sentinel_ops", None)
        UserSecurityProfile.objects.create(user=internal_ops, is_internal_sentinel_staff=True)
        external_ops = self.make_user("external-ops-pdf", "sentinel_ops", self.other_hospital)
        pdf_url = f"/api/reports/{report.pk}/pdf/"

        self.client.force_authenticate(internal_ops)
        response = self.client.get(pdf_url, {"report_format": "clinician"})
        self.assertEqual(response.status_code, 200)
        text = "\n".join(page.extract_text() or "" for page in PdfReader(BytesIO(response.content)).pages)
        self.assertIn("DRAFT", text)

        self.client.force_authenticate(external_ops)
        self.assertEqual(self.client.get(pdf_url).status_code, 403)

    def test_historical_draft_is_not_grandfathered(self):
        report = self._legacy_report(
            status="draft", grandfathered=False, report_id="RPT-LEGACY-DRAFT"
        )
        self.client.force_authenticate(self.clinic_user)
        response = self.client.get(f"/api/reports/{report.pk}/pdf/")
        self.assertEqual(response.status_code, 200)
        text = "\n".join(page.extract_text() or "" for page in PdfReader(BytesIO(response.content)).pages)
        self.assertIn("DRAFT", text)

    def test_legacy_grandfathering_does_not_weaken_tenant_or_hospital_access(self):
        report = self._legacy_report()
        other_clinic = Organization.objects.create(
            clinic_id="CLINIC-OTHER-RC", name="Other Release Clinic", organization_type="clinic"
        )
        wrong_clinic_user = self.make_user("clinic-wrong-legacy", "clinic_admin", other_clinic)
        for user in (wrong_clinic_user, self.other_hospital_user):
            self.client.force_authenticate(user)
            response = self.client.get(f"/api/reports/{report.pk}/pdf/")
            self.assertEqual(response.status_code, 403)

    def test_create_update_and_duplicate_protection(self):
        self.client.force_authenticate(self.clinic_user)
        created = self.client.post("/api/reports/", self.report_payload(), format="json")
        self.assertEqual(created.status_code, 201, created.data)
        report_id = created.data["id"]
        updated = self.client.patch(
            f"/api/reports/{report_id}/",
            {
                "ungradable": True,
                "urgency_outcome": "image_retake",
                "recommendation": "Corrected",
                "expected_version": created.data["lock_version"],
            },
            format="json",
        )
        self.assertEqual(updated.status_code, 200, updated.data)
        self.assertEqual(StructuredReport.objects.filter(encounter=self.encounter).count(), 1)
        self.assertEqual(StructuredReport.objects.get(pk=report_id).recommendation, "Corrected")

        duplicate = self.client.post(
            "/api/reports/", self.report_payload(report_id="RPT-RC-2"), format="json"
        )
        self.assertEqual(duplicate.status_code, 409)
        with self.assertRaises(IntegrityError), transaction.atomic():
            StructuredReport.objects.create(
                report_id="RPT-RC-DB",
                encounter=self.encounter,
                patient=self.patient,
                review_date=date.today(),
            )

    def test_submission_is_link_only_and_resubmission_reuses_report(self):
        report = self.create_report()
        response = self.submit(report)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertNotIn("report_pdf_url", response.data)
        report.refresh_from_db()
        self.referral.refresh_from_db()
        self.assertEqual(report.report_status, "submitted_to_ops")
        self.assertEqual(self.referral.report_id, report.id)
        self.assertFalse(self.referral.report_ready)
        self.assertEqual(self.referral.referral_status, "submitted_to_ops")
        self.assertEqual(self.referral.payout_status, "not_due")

        report.report_status = "returned_to_clinic"
        report.save(update_fields=["report_status", "updated_at"])
        second = self.submit(report)
        self.assertEqual(second.status_code, 200, second.data)
        report.refresh_from_db()
        self.assertEqual(report.resubmission_count, 1)
        self.assertEqual(StructuredReport.objects.filter(encounter=self.encounter).count(), 1)

    def test_issuance_does_not_release_or_expose_to_hospital(self):
        report = self.create_report()
        self.submit(report)
        response = self.issue(report)
        self.assertEqual(response.status_code, 200, response.data)
        report.refresh_from_db()
        self.referral.refresh_from_db()
        self.assertEqual(report.report_status, "issued")
        self.assertEqual(report.signed_by, self.clinic_user)
        self.assertEqual(report.signer_name, "Dr Clinic")
        self.assertNotEqual(report.signed_by, self.ops_user)
        self.assertEqual(report.distribution_status, "awaiting_distribution")
        self.assertIsNone(report.hospital_released_at)
        self.assertFalse(self.referral.report_ready)
        self.financial_record.refresh_from_db()
        self.assertEqual(self.financial_record.status, self.financial_record.Status.WALLET_RESERVED)

        self.client.force_authenticate(self.hospital_user)
        reports = self.client.get("/api/referrals/hospital/reports/")
        self.assertEqual(reports.status_code, 200)
        self.assertEqual(reports.data, [])
        referral = self.client.get(f"/api/referrals/hospital/referrals/{self.referral.id}/")
        self.assertFalse(referral.data["report_ready"])
        self.assertEqual(referral.data["report_pdf_url"], "")
        self.assertEqual(referral.data["report_status"], "submitted_to_ops")
        patient = self.client.get(f"/api/referrals/hospital/patients/{self.patient.id}/")
        self.assertEqual(patient.data["reports"], [])
        denied = self.client.get(f"/api/reports/{report.id}/pdf/")
        self.assertEqual(denied.status_code, 403)

    @patch("reports.pdf_renderer.ReportPDFRenderer.build", return_value=b"%PDF-test")
    def test_release_allows_only_correct_hospital_and_is_idempotent(self, _build):
        report = self.create_report()
        self.submit(report)
        self.issue(report)
        first = self.release(report)
        self.assertEqual(first.status_code, 200, first.data)
        report.refresh_from_db()
        self.referral.refresh_from_db()
        self.assertEqual(report.distribution_status, "released_to_hospital")
        self.assertIsNotNone(report.hospital_released_at)
        self.assertEqual(report.hospital_released_by, self.ops_user)
        self.assertTrue(self.referral.report_ready)
        self.financial_record.refresh_from_db()
        self.assertEqual(self.financial_record.status, self.financial_record.Status.CAPTURED)
        self.assertTrue(self.financial_record.financially_releasable)
        self.assertEqual(
            self.financial_record.allocations.filter(
                status=self.financial_record.allocations.model.Status.EARNED
            ).count(),
            1,
        )
        event_count = ReportStatusEvent.objects.filter(
            report=report, event_type="released_to_hospital"
        ).count()
        audit_count = OpsAuditLog.objects.filter(
            entity_type="report", entity_id=report.id, action="report_released_to_hospital"
        ).count()
        second = self.release(report)
        self.assertEqual(second.status_code, 200, second.data)
        self.assertEqual(
            ReportStatusEvent.objects.filter(report=report, event_type="released_to_hospital").count(),
            event_count,
        )
        self.assertEqual(
            OpsAuditLog.objects.filter(
                entity_type="report", entity_id=report.id, action="report_released_to_hospital"
            ).count(),
            audit_count,
        )
        self.assertEqual(
            self.financial_record.wallet_ledger_entries.filter(entry_type="service_capture").count(),
            1,
        )
        self.assertEqual(
            PartnerNotification.objects.filter(
                recipient=self.hospital_user,
                notification_type="report_released",
            ).count(),
            1,
        )
        self.assertFalse(
            PartnerNotification.objects.filter(recipient=self.other_hospital_user).exists()
        )

        self.client.force_authenticate(self.hospital_user)
        self.assertEqual(self.client.get("/api/referrals/hospital/reports/").data[0]["id"], report.id)
        self.assertEqual(self.client.get(f"/api/reports/{report.id}/pdf/").status_code, 200)
        self.client.force_authenticate(self.other_hospital_user)
        self.assertEqual(self.client.get(f"/api/reports/{report.id}/pdf/").status_code, 403)

    def test_release_is_blocked_on_financial_hold(self):
        report = self.create_report()
        self.submit(report)
        self.issue(report)
        reservation = self.financial_record.wallet_reservations.get()
        release_wallet_reservation(
            reservation,
            idempotency_key="release-control-financial-hold",
        )

        response = self.release(report)

        self.assertEqual(response.status_code, 402, response.data)
        self.assertEqual(response.data["code"], "PAYMENT_REQUIRED")
        report.refresh_from_db()
        self.referral.refresh_from_db()
        self.assertEqual(report.distribution_status, "awaiting_distribution")
        self.assertFalse(self.referral.report_ready)

    def test_compatibility_sync_cannot_force_release(self):
        report = self.create_report()
        self.referral.report = report
        self.referral.save(update_fields=["report", "updated_at"])
        with patch.dict("os.environ", {"SENTINEL_SYNC_TOKEN": "sync-secret"}):
            response = self.client.post(
                "/api/referrals/hospital/sync-status/",
                {
                    "referral_id": self.referral.referral_id,
                    "report_ready": True,
                    "referral_status": "completed",
                },
                format="json",
                HTTP_X_SENTINEL_SYNC_TOKEN="sync-secret",
            )
        self.assertEqual(response.status_code, 400)
        self.referral.refresh_from_db()
        self.assertFalse(self.referral.report_ready)
        self.assertNotEqual(self.referral.referral_status, "completed")

    def test_clinic_and_hospital_cannot_use_ops_release(self):
        report = self.create_report()
        report.report_status = "issued"
        report.distribution_status = "awaiting_distribution"
        report.save(update_fields=["report_status", "distribution_status", "updated_at"])
        for user in (self.clinic_user, self.hospital_user):
            self.client.force_authenticate(user)
            response = self.client.post(
                f"/api/ops/distribution/{report.id}/release-hospital/", {}, format="json"
            )
            self.assertEqual(response.status_code, 403)

    def test_return_allows_correction_and_resubmission_of_same_report(self):
        report = self.create_report()
        self.submit(report)
        report.refresh_from_db()
        self.client.force_authenticate(self.ops_user)
        returned = self.client.post(
            f"/api/ops/reports/{report.id}/return/",
            {"reason": "Please correct the grade", "expected_version": report.lock_version, "submitted_version": report.submitted_version_id},
            format="json",
        )
        self.assertEqual(returned.status_code, 200, returned.data)
        self.client.force_authenticate(self.clinic_user)
        report.refresh_from_db()
        corrected = self.client.patch(
            f"/api/reports/{report.id}/",
            {
                "ungradable": True,
                "urgency_outcome": "image_retake",
                "recommendation": "Corrected after Ops return",
                "expected_version": report.lock_version,
                "correction_note": "Corrected grade after Ops return",
            },
            format="json",
        )
        self.assertEqual(corrected.status_code, 200, corrected.data)
        resubmitted = self.submit(report)
        self.assertEqual(resubmitted.status_code, 200, resubmitted.data)
        report.refresh_from_db()
        self.assertEqual(report.report_status, "submitted_to_ops")
        self.assertEqual(report.resubmission_count, 1)
        self.assertEqual(StructuredReport.objects.filter(encounter=self.encounter).count(), 1)

    def test_assisted_diabetic_signing_preserves_independent_ops_review(self):
        from datetime import timedelta
        from consents.models import ConsentRecord
        from django.utils import timezone

        clinician = self.make_user("assisted-diabetic", "sentinel_ops", None)
        self.encounter.right_unaided_va = "6/12 N8"
        self.encounter.left_corrected_pinhole_va = "6/9 N6"
        self.encounter.save(update_fields=["right_unaided_va", "left_corrected_pinhole_va"])
        clinician.groups.add(Group.objects.get(name="optometrist"))
        UserSecurityProfile.objects.create(user=clinician, is_internal_sentinel_staff=True)
        ClinicalProfessionalProfile.objects.create(
            user=clinician, display_name="Synthetic Assisted Diabetic Clinician", professional_role="Optometrist",
            registration_number="SYN-ASSIST-DIABETIC", is_verified=True,
        )
        ConsentRecord.objects.create(
            consent_id="ASSISTED-DIABETIC-CONSENT", patient=self.patient, encounter=self.encounter,
            consent_type="data_sharing", consent_status="granted", consent_date=timezone.localdate(),
        )
        self.client.force_authenticate(self.clinic_user)
        grant = self.client.post("/api/organizations/me/assistance-grants/", {
            "branch": self.branch.pk, "grantee": clinician.username, "purpose": "Synthetic delegated diabetic reporting",
            "expires_at": (timezone.now() + timedelta(hours=1)).isoformat(),
            "can_draft_reports": True, "can_sign_reports": True,
        }, format="json")
        self.assertEqual(grant.status_code, 201, grant.data)
        grant_id = grant.data["id"]
        path = f"/api/organizations/assisted-workspace/{grant_id}/encounters/{self.encounter.pk}/diabetic/"
        assistant = APIClient()
        assistant.force_authenticate(clinician)
        created = assistant.post(path, {
            "encounter": self.encounter.pk, "patient": self.patient.pk, "review_date": date.today().isoformat(),
            "ungradable": True, "urgency_outcome": "image_retake", "clinician_name": "Untrusted value",
            "right_unaided_va": "6/12 N8", "left_corrected_va": "6/9 N6",
        }, format="json")
        self.assertEqual(created.status_code, 201, created.data)
        self.assertEqual(created.data["right_unaided_va"], "6/12 N8")
        self.assertEqual(created.data["left_corrected_va"], "6/9 N6")
        report_id = created.data["id"]
        wrong_eye = assistant.patch(f"{path}{report_id}/", {
            "expected_version": created.data["lock_version"], "left_unaided_va": "6/12 N8",
        }, format="json")
        self.assertEqual(wrong_eye.status_code, 400)
        saved = assistant.patch(f"{path}{report_id}/", {
            "expected_version": created.data["lock_version"], "recommendation": "Synthetic follow-up",
        }, format="json")
        self.assertEqual(saved.status_code, 200, saved.data)
        data = {"expected_version": saved.data["lock_version"], "signoff_confirmed": True}
        submit = f"{path}{report_id}/submit-to-ops/"
        self.assertEqual(assistant.post(submit, data, format="json").status_code, 400)
        self.assertEqual(assistant.get(f"{path}{report_id}/pdf/", {"preview": "1", "report_format": "patient"}).status_code, 200)
        self.assertEqual(assistant.post(submit, data, format="json").status_code, 400)
        preview = assistant.get(f"{path}{report_id}/pdf/", {"preview": "1", "report_format": "clinician"})
        self.assertEqual(preview.status_code, 200)
        result = assistant.post(submit, data, format="json")
        self.assertEqual(result.status_code, 200, result.data)
        report = StructuredReport.objects.get(pk=report_id)
        self.assertEqual(report.signed_by_id, clinician.pk)
        self.assertEqual(report.signer_registration_number, "SYN-ASSIST-DIABETIC")
        self.assertEqual(report.submitted_version.responsibility_snapshot["assisted_grant_id"], grant_id)
        self.assertEqual(assistant.post(f"/api/ops/reports/{report_id}/approve/", {
            "expected_version": report.lock_version, "submitted_version": report.submitted_version_id,
        }, format="json").status_code, 403)
        self.assertEqual(self.issue(report).status_code, 200)
        self.assertEqual(assistant.get(f"{path}{report_id}/pdf/").status_code, 409)
        self.assertTrue(OpsAuditLog.objects.filter(actor=clinician, action="assisted_clinic_diabetic_report_signed").exists())

    def test_clinic_managed_issuance_still_requires_controlled_release(self):
        profile, _ = OrganizationProfile.objects.get_or_create(organization=self.clinic)
        profile.electronic_signature_required = True
        profile.save()
        self.encounter.workflow_route = "clinic_managed"
        self.encounter.save(update_fields=["workflow_route", "updated_at"])
        report = self.create_report()
        self.referral.report = report
        self.referral.save(update_fields=["report", "updated_at"])
        self.client.force_authenticate(self.clinic_user)
        denied = self.client.post(
            f"/api/reports/{report.id}/clinic-issue/",
            {
                "signer_name": "Clinic Signer",
                "signer_role": "Optometrist",
                "signer_registration_number": "OD-1",
                "expected_version": report.lock_version,
            },
            format="json",
        )
        self.assertEqual(denied.status_code, 403)
        profile.workflow_mode = "clinic_managed"
        profile.save(update_fields=["workflow_mode", "can_issue_reports_directly", "updated_at"])
        issue_url = f"/api/reports/{report.id}/clinic-issue/"
        denied_without_preview = self.client.post(issue_url, {"expected_version": report.lock_version}, format="json")
        self.assertEqual(denied_without_preview.status_code, 400, denied_without_preview.data)
        preview = self.client.get(f"/api/reports/{report.id}/pdf/", {"preview": "1", "report_format": "patient"})
        self.assertEqual(preview.status_code, 200, getattr(preview, "data", None))
        response = self.client.post(
            f"/api/reports/{report.id}/clinic-issue/",
            {
                "signer_name": "Clinic Signer",
                "signer_role": "Optometrist",
                "signer_registration_number": "OD-1",
                "expected_version": report.lock_version,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        report.refresh_from_db()
        self.referral.refresh_from_db()
        self.assertEqual(report.distribution_status, "awaiting_distribution")
        self.assertFalse(self.referral.report_ready)
        self.client.force_authenticate(self.hospital_user)
        self.assertEqual(self.client.get(f"/api/reports/{report.id}/pdf/").status_code, 403)

    def test_issued_audience_downloads_use_bound_version_after_live_identity_changes(self):
        import hashlib

        report = self.create_report()
        self.submit(report)
        self.assertEqual(self.issue(report).status_code, 200)
        self.assertEqual(self.release(report).status_code, 200)
        report.refresh_from_db()
        artifact_map = report.issued_version.audience_artifacts
        self.assertNotEqual(artifact_map["patient"]["sha256"], artifact_map["clinician"]["sha256"])
        self.patient.first_name = "Changed after issue"
        self.patient.save(update_fields=["first_name"])
        self.client.force_authenticate(self.hospital_user)
        for audience in ("patient", "clinician"):
            response = self.client.get(f"/api/reports/{report.pk}/pdf/?report_format={audience}")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(hashlib.sha256(response.content).hexdigest(), artifact_map[audience]["sha256"])

    def test_diabetic_amendment_uses_independent_review_and_keeps_previous_hospital_version_until_redistribution(self):
        import hashlib
        from audit.models import PatientTimelineEvent

        report = self.create_report()
        self.assertEqual(self.submit(report).status_code, 200)
        self.assertEqual(self.issue(report).status_code, 200)
        self.assertEqual(self.release(report).status_code, 200)
        report.refresh_from_db()
        original = report.issued_version
        amendment_url = f"/api/reports/{report.pk}/amendment/"
        delivery_url = f"/api/reports/encounter/{report.encounter_id}/patient-redistribution/"
        self.client.force_authenticate(self.clinic_user)
        original_delivery = self.client.post(delivery_url, {
            "pathway": "diabetic", "versions": {"diabetic": original.pk}, "channel": "in_person",
            "recipient_confirmed": True, "consent_confirmed": True,
        }, format="json")
        self.assertEqual(original_delivery.status_code, 200, original_delivery.data)
        requested = self.client.post(amendment_url, {
            "action": "request", "expected_version": report.lock_version, "reason": "Review released advice",
        }, format="json")
        self.assertEqual(requested.status_code, 202, requested.data)
        reviewer = self.make_user("diabetic-amendment-reviewer", "ops_admin", None)
        reviewer.groups.add(Group.objects.get_or_create(name="reviewer")[0])
        UserSecurityProfile.objects.create(user=reviewer, is_internal_sentinel_staff=True)
        ClinicalProfessionalProfile.objects.create(
            user=reviewer, display_name="Synthetic reviewer", professional_role="Optometrist",
            registration_number="OD-AMEND", is_verified=True,
        )
        review_client = APIClient()
        review_client.force_authenticate(reviewer)
        decision_url = f"/api/ops/clinical-reports/diabetic/{report.pk}/amendment-decision/"
        approval = review_client.post(decision_url, {
            "amendment_request_id": requested.data["amendment_request_id"], "expected_version": original.pk,
            "decision": "approved", "reason": "Independent review supports the amendment",
        }, format="json")
        self.assertEqual(approval.status_code, 200, approval.data)
        opened = self.client.post(amendment_url, {"action": "open", "expected_version": report.lock_version}, format="json")
        self.assertEqual(opened.status_code, 200, opened.data)
        saved = self.client.patch(f"/api/reports/{report.pk}/", {
            "expected_version": opened.data["lock_version"], "recommendation": "Corrected synthetic diabetic advice",
        }, format="json")
        self.assertEqual(saved.status_code, 200, saved.data)
        pdf_url = f"/api/reports/{report.pk}/pdf/"
        sign_data = {"action": "sign", "signoff_confirmed": True, "expected_version": saved.data["lock_version"]}
        self.assertEqual(self.client.post(amendment_url, sign_data, format="json").status_code, 400)
        self.assertEqual(self.client.get(pdf_url, {"preview": "1"}).status_code, 200)
        signed = self.client.post(amendment_url, sign_data, format="json")
        self.assertEqual(signed.status_code, 200, signed.data)
        candidate_id = signed.data["amendment_candidate"]
        self.assertEqual(signed.data["issued_version"], original.pk)
        awaiting = review_client.get("/api/ops/clinical-reports/", {"status": "amendment_review"})
        self.assertEqual(awaiting.status_code, 200, awaiting.data)
        self.assertTrue(any(row["kind"] == "diabetic" and row["id"] == report.pk
                            and row["amendment_awaiting_review"] for row in awaiting.data))
        dashboard = review_client.get("/api/ops/dashboard/")
        self.assertEqual(dashboard.data["outstanding"]["amendment_reviews"], 1)
        review_url = f"/api/ops/clinical-reports/diabetic/{report.pk}/amendment-release/"
        review = {"candidate_version": candidate_id, "decision": "issue", "reason": "Reviewed the corrected signed PDF"}
        self.assertEqual(review_client.post(review_url, review, format="json").status_code, 409)
        self.assertEqual(review_client.get(review_url, {"candidate_version": candidate_id}).status_code, 200)
        promoted = review_client.post(review_url, review, format="json")
        self.assertEqual(promoted.status_code, 200, promoted.data)
        report.refresh_from_db()
        self.assertTrue(report.patient_delivery_required)
        pending = PatientTimelineEvent.objects.get(event_type="patient_report_correction_pending", patient=report.patient)
        self.assertEqual(pending.metadata["previous_version"], original.pk)
        self.assertEqual(pending.metadata["replacement_version"], candidate_id)
        self.assertEqual(report.hospital_released_version_id, original.pk)
        self.client.force_authenticate(self.hospital_user)
        self.assertEqual(hashlib.sha256(self.client.get(pdf_url).content).hexdigest(), original.pdf_checksum_sha256)
        with patch("ops.views.capture_finance_for_hospital_publication") as capture:
            self.assertEqual(self.release(report).status_code, 200)
            capture.assert_not_called()
        self.client.force_authenticate(self.hospital_user)
        self.assertEqual(hashlib.sha256(self.client.get(pdf_url).content).hexdigest(), report.issued_version.pdf_checksum_sha256)
        delivery = {
            "pathway": "diabetic", "versions": {"diabetic": candidate_id}, "channel": "in_person",
            "recipient_confirmed": True, "consent_confirmed": True,
        }
        self.assertEqual(self.client.post(delivery_url, delivery, format="json").status_code, 403)
        self.client.force_authenticate(self.clinic_user)
        self.assertEqual(self.client.get(delivery_url, {"pathway": "diabetic"}).data["pending"][0]["replacement_version"], candidate_id)
        stale = self.client.post(delivery_url, {**delivery, "versions": {"diabetic": original.pk}}, format="json")
        self.assertEqual(stale.status_code, 409, stale.data)
        recorded = self.client.post(delivery_url, delivery, format="json")
        self.assertEqual(recorded.status_code, 200, recorded.data)
        self.assertEqual(self.client.post(delivery_url, delivery, format="json").data, recorded.data)
        self.assertEqual(PatientTimelineEvent.objects.filter(
            event_type="patient_report_correction_redistributed", metadata__pending_event_id=pending.pk,
        ).count(), 1)
        self.assertEqual(self.client.get(delivery_url, {"pathway": "diabetic"}).data, {"pending": []})
        report.refresh_from_db()
        self.assertFalse(report.patient_delivery_required)

    def test_secure_patient_access_verifies_code_rechecks_consent_and_reissues_after_correction(self):
        from django.core import mail, signing
        from django.test import override_settings
        from django.utils import timezone
        from reports.models import PatientReportAccess
        from reports.secure_patient_access import TOKEN_SALT, send_correction_access

        self.patient.email = "patient@example.test"
        self.patient.save(update_fields=["email"])
        report = self.create_report()
        self.assertEqual(self.submit(report).status_code, 200)
        self.assertEqual(self.issue(report).status_code, 200)
        self.assertEqual(self.release(report).status_code, 200)
        report.refresh_from_db()
        issued = report.issued_version_id
        url = f"/api/reports/encounter/{report.encounter_id}/patient-access/"
        redeem_url = "/api/reports/patient-access/redeem/"
        data = {"pathway": "diabetic", "versions": {"diabetic": issued}, "recipient": self.patient.email,
                "recipient_confirmed": True, "consent_confirmed": True}
        anonymous = APIClient()
        self.client.force_authenticate(self.hospital_user)
        self.assertEqual(self.client.post(url, data, format="json").status_code, 403)
        self.client.force_authenticate(self.clinic_user)
        with override_settings(FRONTEND_URL="https://test.example.test"):
            with patch("reports.secure_patient_access.send_mail", return_value=0):
                with self.captureOnCommitCallbacks(execute=True):
                    response = self.client.post(url, data, format="json")
            self.assertEqual(response.status_code, 201, response.data)
            link_id = response.data["id"]
            self.assertIsNone(PatientReportAccess.objects.get(pk=link_id).submitted_at)
            observer = APIClient()
            observer.force_authenticate(self.ops_user)
            exceptions = observer.get("/api/ops/clinical-exceptions/")
            self.assertEqual(exceptions.status_code, 200, exceptions.data)
            queued = exceptions.data["secure_delivery"][0]
            self.assertEqual(queued["id"], link_id)
            self.assertTrue(queued["email_failed"])
            self.assertNotIn("recipient", queued)
            same_date = self.encounter.encounter_date.isoformat()
            filtered = observer.get("/api/ops/clinical-exceptions/", {
                "from_date": same_date, "to_date": same_date, "search": self.encounter.encounter_id,
            })
            self.assertEqual(filtered.data["delivery_pagination"], {"page": 1, "pages": 1, "count": 1})
            self.assertEqual(filtered.data["secure_delivery"][0]["id"], link_id)
            unrelated = observer.get("/api/ops/clinical-exceptions/", {"search": "unrelated-reference"})
            self.assertEqual(unrelated.data["delivery_pagination"]["count"], 0)
            with self.captureOnCommitCallbacks(execute=True):
                retry = self.client.patch(url, {"id": link_id}, format="json")
            self.assertEqual(retry.status_code, 202, retry.data)
            self.assertEqual(observer.get("/api/ops/clinical-exceptions/").data["secure_delivery"], [])
            self.assertEqual(len(mail.outbox), 1)
            code = response.data["access_code"]
            self.assertNotIn(code, mail.outbox[0].body)
            self.assertNotIn(report.report_id, mail.outbox[0].body)
            report.refresh_from_db()
            self.assertIsNone(report.patient_delivered_at)
            access = PatientReportAccess.objects.get(pk=response.data["id"])
            token = signing.Signer(salt=TOKEN_SALT).sign(str(access.pk))
            self.assertIn(f"/patient-report/#{token}", mail.outbox[0].body)
            self.assertEqual(anonymous.post(redeem_url, {"token": token, "code": "wrong"}, format="json").status_code, 404)
            self.patient.consent_status = "pending"
            self.patient.save(update_fields=["consent_status"])
            self.assertEqual(anonymous.post(redeem_url, {"token": token, "code": code}, format="json").status_code, 404)
            self.patient.consent_status = "completed"
            self.patient.save(update_fields=["consent_status"])
            content = anonymous.post(redeem_url, {"token": token, "code": code}, format="json")
            self.assertEqual(content.status_code, 200)
            self.assertTrue(content.content.startswith(b"%PDF"))
            report.refresh_from_db()
            self.assertIsNotNone(report.patient_delivered_at)

            source = report.issued_version
            replacement = report.versions.create(
                version_number=source.version_number + 1, clinical_snapshot=source.clinical_snapshot,
                checksum_sha256=source.checksum_sha256, audience_artifacts=source.audience_artifacts,
                purpose="returned_correction", source_version=source,
            )
            StructuredReport.objects.filter(pk=report.pk).update(issued_version=replacement)
            with self.captureOnCommitCallbacks(execute=True):
                send_correction_access(report.encounter_id, "diabetic", issued, replacement.pk, self.ops_user.pk)
            corrected = PatientReportAccess.objects.get(correction_of=access)
            self.assertEqual(corrected.versions, {"diabetic": replacement.pk})
            self.assertEqual(len(mail.outbox), 2)
            self.assertEqual(anonymous.post(redeem_url, {"token": token, "code": code}, format="json").status_code, 404)
            corrected_token = signing.Signer(salt=TOKEN_SALT).sign(str(corrected.pk))
            self.assertEqual(anonymous.post(redeem_url, {"token": corrected_token, "code": code}, format="json").status_code, 200)
            self.assertEqual(self.client.delete(f"{url}?id={corrected.pk}").status_code, 204)
            self.assertEqual(anonymous.post(redeem_url, {"token": corrected_token, "code": code}, format="json").status_code, 404)
            PatientReportAccess.objects.filter(pk=corrected.pk).update(revoked_at=None, expires_at=timezone.now())
            self.assertEqual(anonymous.post(redeem_url, {"token": corrected_token, "code": code}, format="json").status_code, 404)

    def test_legacy_ops_routes_delegate_to_canonical_transitions(self):
        report = self.create_report()
        self.submit(report)
        report.refresh_from_db()
        self.client.force_authenticate(self.ops_user)
        rejected = self.client.post(
            f"/api/reports/{report.id}/ops-reject/",
            {"note": "Correction required", "expected_version": report.lock_version, "submitted_version": report.submitted_version_id},
            format="json",
        )
        self.assertEqual(rejected.status_code, 200, rejected.data)
        report.refresh_from_db()
        self.assertEqual(report.report_status, "ops_rejected")
        self.assertTrue(
            ReportStatusEvent.objects.filter(report=report, event_type="rejected").exists()
        )
        self.client.force_authenticate(self.clinic_user)
        report.refresh_from_db()
        corrected = self.client.patch(
            f"/api/reports/{report.id}/",
            {
                "ungradable": True,
                "urgency_outcome": "image_retake",
                "recommendation": "Corrected after rejection",
                "expected_version": report.lock_version,
                "correction_note": "Corrected after rejection",
            },
            format="json",
        )
        self.assertEqual(corrected.status_code, 200, corrected.data)
        self.assertEqual(StructuredReport.objects.filter(encounter=self.encounter).count(), 1)
