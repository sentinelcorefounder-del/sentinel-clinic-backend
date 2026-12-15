from datetime import date
from decimal import Decimal
import hashlib
import tempfile

from django.contrib.auth.models import Group, User
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient
from unittest.mock import patch

from organizations.models import Organization, OrganizationBranch, OrganizationProfile
from patients.models import MasterPatient, Patient
from users.models import ClinicalProfessionalProfile, UserBranchAccess, UserOrganization, UserSecurityProfile
from finance.models import (
    EncounterFinancialRecord,
    OrganizationWallet,
    PartnerContract,
    PricingRule,
    WalletLedgerEntry,
)
from finance.services import attach_encounter_to_service_session, top_up_wallet
from consents.models import ConsentRecord
from audit.models import PatientTimelineEvent
from reports.models import StructuredReport, StructuredReportVersion, EyeHealthScreeningReport, EyeHealthScreeningReportVersion

from .models import (
    AssessmentServiceSession,
    OcularAIReview,
    OcularDiagnosticAssessment,
    OcularInvestigation,
    ScreeningEncounter,
)


class ClinicalIntakeAccessTests(TestCase):
    def setUp(self):
        self.clinic = Organization.objects.create(
            clinic_id="CLINIC-INTAKE", name="Clinical Intake Clinic",
            organization_type="clinic",
        )
        self.other_clinic = Organization.objects.create(
            clinic_id="CLINIC-INTAKE-OTHER", name="Other Intake Clinic",
            organization_type="clinic",
        )
        self.hospital = Organization.objects.create(
            clinic_id="HOSPITAL-INTAKE", name="Intake Hospital",
            organization_type="hospital",
        )
        self.branch = OrganizationBranch.objects.create(
            organization=self.clinic, branch_code="MAIN", name="Main",
            is_head_office=True,
        )
        self.other_branch = OrganizationBranch.objects.create(
            organization=self.clinic, branch_code="OTHER", name="Other",
        )
        self.patient = Patient.objects.create(
            patient_id="PAT-INTAKE-1", first_name="Synthetic", last_name="Intake",
            date_of_birth=date(1980, 1, 1), sex="female",
            assigned_clinic=self.clinic, assigned_branch=self.branch,
        )
        self.encounter = ScreeningEncounter.objects.create(
            encounter_id="ENC-INTAKE-1", patient=self.patient,
            encounter_date=date(2026, 8, 30), encounter_type="retinal_assessment",
            programme="diabetic_screening", source_type="clinic_direct",
            workflow_route="clinic_managed", payment_responsibility="patient",
            originating_organization=self.clinic, service_branch=self.branch,
            diabetes_duration="Ten years", symptoms_notes="Synthetic symptoms",
            clinical_notes="Synthetic internal note",
        )
        self.client = APIClient()

    def user(self, username, roles=(), organization=None, branch=None, superuser=False):
        user = User.objects.create_user(username=username, password="test", is_superuser=superuser)
        for role in roles:
            user.groups.add(Group.objects.get_or_create(name=role)[0])
        if organization:
            UserOrganization.objects.create(user=user, organization=organization)
        if branch:
            UserBranchAccess.objects.create(user=user, branch=branch, is_default=True)
        return user

    def patch(self, user, payload):
        self.client.force_authenticate(user)
        return self.client.patch(
            f"/api/encounters/{self.encounter.pk}/", payload, format="json"
        )

    def test_worklist_paginates_after_filtering_and_preserves_branch_scope(self):
        clinician = self.user("worklist-author", {"optometrist"}, self.clinic, self.branch)
        for suffix, branch in (("2", self.branch), ("outside", self.other_branch)):
            ScreeningEncounter.objects.create(
                encounter_id=f"ENC-INTAKE-{suffix}", patient=self.patient,
                encounter_date=self.encounter.encounter_date, service_branch=branch,
            )
        self.client.force_authenticate(clinician)
        params = {"search": "Synthetic Intake", "page_size": 1, "report_status": "not_started"}
        first = self.client.get("/api/encounters/worklist/", params)
        second = self.client.get("/api/encounters/worklist/", {**params, "page": 2})
        self.assertEqual(first.status_code, 200, first.data)
        self.assertEqual(second.status_code, 200, second.data)
        self.assertEqual(first.data["count"], 2)
        self.assertEqual(first.data["results"][0]["encounter_id"], "ENC-INTAKE-2")
        self.assertEqual(second.data["results"][0]["encounter_id"], self.encounter.encounter_id)
        self.assertIsNone(second.data["next"])
        legacy = self.client.get("/api/encounters/")
        self.assertIsInstance(legacy.data, list)

    def test_fresh_retrieval_returns_all_values_and_safe_blanks(self):
        optometrist = self.user("intake-retrieve", {"optometrist"}, self.clinic, self.branch)
        self.client.force_authenticate(optometrist)
        response = self.client.get(f"/api/encounters/{self.encounter.pk}/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["diabetes_duration"], "Ten years")
        self.assertEqual(response.data["symptoms_notes"], "Synthetic symptoms")
        self.assertEqual(response.data["clinical_notes"], "Synthetic internal note")
        self.encounter.diabetes_duration = ""
        self.encounter.symptoms_notes = ""
        self.encounter.clinical_notes = ""
        self.encounter.save()
        response = self.client.get(f"/api/encounters/{self.encounter.pk}/")
        self.assertEqual(
            [response.data[field] for field in ("diabetes_duration", "symptoms_notes", "clinical_notes")],
            ["", "", ""],
        )

    def test_working_notes_are_scoped_versioned_and_returned_on_reload(self):
        clinician = self.user("note-author", {"optometrist"}, self.clinic, self.branch)
        outsider = self.user("note-outside", {"optometrist"}, self.clinic, self.other_branch)
        admin = self.user("note-admin", {"clinic_admin"}, self.clinic, self.branch)
        self.patient.master_patient = MasterPatient.objects.create(
            sentinel_patient_id="SENTINEL-SYNTHETIC-NOTES",
            first_name=self.patient.first_name, last_name=self.patient.last_name,
            date_of_birth=self.patient.date_of_birth,
        )
        self.patient.save(update_fields=["master_patient"])
        url = f"/api/encounters/{self.encounter.pk}/working-note/"
        initial = {"body": "Synthetic working note", "previous_id": None}
        for user, expected in ((outsider, 404), (admin, 403)):
            self.client.force_authenticate(user)
            self.assertEqual(self.client.post(url, initial, format="json").status_code, expected)

        self.client.force_authenticate(clinician)
        created = self.client.post(url, initial, format="json")
        self.assertEqual(created.status_code, 201, created.data)
        first_id = created.data["id"]
        self.assertEqual(self.client.post(url, initial, format="json").data["id"], first_id)
        updated = self.client.post(url, {"body": "Revised note", "previous_id": first_id}, format="json")
        self.assertEqual(updated.status_code, 201, updated.data)
        self.assertEqual(self.client.post(url, initial, format="json").status_code, 409)

        response = self.client.get("/api/encounters/", {"search": "SENTINEL-SYNTHETIC-NOTES"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        row = response.data[0]
        self.assertEqual(row["patient_name"], "Synthetic Intake")
        self.assertEqual(row["age_at_assessment"], 46)
        self.assertEqual(row["working_note"], updated.data)
        self.assertEqual(row["working_note"]["modified_by"], clinician.username)
        self.assertEqual(row["clinical_activity"]["modified_by"], clinician.username)
        reread = self.client.get("/api/encounters/").data[0]
        self.assertEqual(reread["clinical_activity"], row["clinical_activity"])
        self.assertEqual(self.encounter.working_notes.count(), 2)
        self.encounter.refresh_from_db()
        self.assertEqual(self.encounter.clinical_notes, "Synthetic internal note")

        self.client.force_authenticate(admin)
        row = self.client.get("/api/encounters/").data[0]
        self.assertIsNone(row["working_note"])
        self.assertFalse(row["can_edit_working_note"])

    def test_exact_clinical_roles_can_update_and_partial_patch_preserves_other_fields(self):
        optometrist = self.user("intake-opto", {"optometrist"}, self.clinic, self.branch)
        response = self.patch(optometrist, {"clinical_notes": "Corrected synthetic note"})
        self.assertEqual(response.status_code, 200, response.data)
        self.encounter.refresh_from_db()
        self.assertEqual(self.encounter.diabetes_duration, "Ten years")
        self.assertEqual(self.encounter.symptoms_notes, "Synthetic symptoms")
        self.assertEqual(self.encounter.clinical_notes, "Corrected synthetic note")

        master = self.user(
            "intake-master", {"clinic_admin", "optometrist"}, self.clinic, self.branch
        )
        self.assertEqual(self.patch(master, {"symptoms_notes": "Master correction"}).status_code, 200)
        reviewer = self.user("intake-reviewer", {"reviewer"}, self.clinic, self.branch)
        self.assertEqual(self.patch(reviewer, {"diabetes_duration": "Eleven years"}).status_code, 200)

        super_optometrist = self.user(
            "intake-super-opto", {"clinic_admin", "ops_admin", "finance_admin", "optometrist"},
            self.clinic, self.branch, superuser=True,
        )
        self.assertEqual(
            self.patch(super_optometrist, {"clinical_notes": "Superuser explicit-role correction"}).status_code,
            200,
        )

    def test_diabetes_status_requires_documentation_and_preserves_legacy_recall_flag(self):
        clinician = self.user("diabetes-author", {"optometrist"}, self.clinic, self.branch)
        self.encounter.is_diabetic = True
        self.encounter.save(update_fields=["is_diabetic"])
        response = self.patch(clinician, {"diabetes_status": "unknown"})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["diabetes_status"], "unknown")
        self.assertTrue(response.data["is_diabetic"])

        response = self.patch(clinician, {"diabetes_status": "no"})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["diabetes_status"], "no")
        self.assertFalse(response.data["is_diabetic"])
        self.assertEqual(self.patch(clinician, {"diabetes_status": "yes", "is_diabetic": False}).status_code, 400)

        response = self.patch(clinician, {"diabetes_status": "yes"})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["diabetes_status"], "yes")
        self.assertTrue(response.data["is_diabetic"])

    def test_nonclinical_and_out_of_scope_users_cannot_update(self):
        users = [
            self.user("intake-admin", {"clinic_admin"}, self.clinic, self.branch),
            self.user("intake-generic", {"admin"}, self.clinic, self.branch),
            self.user("intake-super", (), self.clinic, self.branch, superuser=True),
            self.user("intake-other-org", {"optometrist"}, self.other_clinic),
            self.user("intake-wrong-branch", {"optometrist"}, self.clinic, self.other_branch),
            self.user("intake-hospital", {"optometrist"}, self.hospital),
        ]
        for index, user in enumerate(users):
            response = self.patch(user, {"clinical_notes": f"Denied {index}"})
            self.assertIn(response.status_code, {403, 404})
        self.encounter.refresh_from_db()
        self.assertEqual(self.encounter.clinical_notes, "Synthetic internal note")

    def test_mixed_patch_cannot_bypass_intake_authority(self):
        admin = self.user("intake-mixed-admin", {"clinic_admin"}, self.clinic, self.branch)
        response = self.patch(admin, {
            "clinical_notes": "Denied mixed update",
            "dilation_notes": "Must also roll back",
        })
        self.assertEqual(response.status_code, 403)
        self.encounter.refresh_from_db()
        self.assertEqual(self.encounter.clinical_notes, "Synthetic internal note")
        self.assertEqual(self.encounter.dilation_notes, "")

    def test_safe_audit_names_changed_fields_without_note_content(self):
        optometrist = self.user("intake-audit", {"optometrist"}, self.clinic, self.branch)
        secret_text = "Distinctive synthetic private note"
        response = self.patch(optometrist, {"clinical_notes": secret_text})
        self.assertEqual(response.status_code, 200)
        event = PatientTimelineEvent.objects.get(event_type="clinical_intake_updated")
        self.assertEqual(event.metadata, {"changed_fields": ["clinical_notes"]})
        self.assertNotIn(secret_text, event.description)
        self.assertNotIn(secret_text, str(event.metadata))

    def test_issued_report_and_versions_are_unchanged(self):
        report = StructuredReport.objects.create(
            report_id="REP-INTAKE-1", encounter=self.encounter, patient=self.patient,
            review_date=date(2026, 8, 30), report_status="clinic_issued",
            notes="Controlled report note",
        )
        version = StructuredReportVersion.objects.create(
            report=report, version_number=1,
            clinical_snapshot={"notes": "Controlled report note"},
            checksum_sha256="a" * 64, purpose="initial",
        )
        StructuredReport.objects.filter(pk=report.pk).update(issued_version=version)
        optometrist = self.user("intake-issued", {"optometrist"}, self.clinic, self.branch)
        response = self.patch(optometrist, {"clinical_notes": "Updated after issue"})
        self.assertEqual(response.status_code, 200)
        report.refresh_from_db()
        version.refresh_from_db()
        self.assertEqual(report.notes, "Controlled report note")
        self.assertEqual(report.issued_version_id, version.pk)
        self.assertEqual(report.versions.count(), 1)
        self.assertEqual(version.clinical_snapshot, {"notes": "Controlled report note"})


class EncounterCorrectionControlTests(TestCase):
    def setUp(self):
        self.clinic = Organization.objects.create(clinic_id="CORR-CLINIC", name="Correction Clinic", organization_type="clinic")
        self.other_clinic = Organization.objects.create(clinic_id="CORR-OTHER", name="Other Clinic", organization_type="clinic")
        self.hospital = Organization.objects.create(clinic_id="CORR-HOSP", name="Hospital", organization_type="hospital")
        self.branch = OrganizationBranch.objects.create(organization=self.clinic, branch_code="MAIN", name="Main")
        self.other_branch = OrganizationBranch.objects.create(organization=self.clinic, branch_code="OTHER", name="Other")
        self.patient = Patient.objects.create(patient_id="CORR-PAT", first_name="Synthetic", last_name="Patient", date_of_birth=date(1980,1,1), sex="female", assigned_clinic=self.clinic, assigned_branch=self.branch)
        self.encounter = ScreeningEncounter.objects.create(
            encounter_id="CORR-ENC", patient=self.patient, encounter_date=date(2026,9,1),
            service_package=ScreeningEncounter.ServicePackage.EYE_HEALTH_SCREENING,
            programme="eye_health_screening", encounter_type="eye_health_screening",
            originating_organization=self.clinic, service_branch=self.branch,
            assessment_location_snapshot={"location_type":"clinic","site_name":"Old Site","address":"Old address","branch_id":self.branch.pk,"branch_code":self.branch.branch_code,"branch_name":self.branch.name},
        )
        self.client = APIClient()

    def user(self, name, roles=(), org=None, branch=None, superuser=False):
        user = User.objects.create_user(name, password="test", is_superuser=superuser)
        for role in roles:
            user.groups.add(Group.objects.get_or_create(name=role)[0])
        if org: UserOrganization.objects.create(user=user, organization=org)
        if branch: UserBranchAccess.objects.create(user=user, branch=branch, is_default=True)
        return user

    def post(self, user, suffix, payload):
        self.client.force_authenticate(user)
        return self.client.post(f"/api/encounters/{self.encounter.pk}/{suffix}/", payload, format="json")

    def test_service_package_correction_requires_reason_and_explicit_clinical_scope(self):
        allowed = self.user("corr-super-opto", {"clinic_admin","ops_admin","finance_admin","optometrist"}, self.clinic, self.branch, superuser=True)
        missing_reason = self.post(allowed, "service-package", {"service_package":"diabetic_retinal_assessment"})
        self.assertEqual(missing_reason.status_code, 400)
        response = self.post(allowed, "service-package", {"service_package":"diabetic_retinal_assessment","reason":"Corrected booking selection"})
        self.assertEqual(response.status_code, 200, response.data)
        self.encounter.refresh_from_db()
        self.assertTrue(self.encounter.includes_diabetic_screening)
        event = PatientTimelineEvent.objects.get(event_type="service_package_corrected")
        self.assertEqual(event.metadata["reason"], "Corrected booking selection")

    def test_service_package_finalized_report_is_locked(self):
        user = self.user("corr-opto-lock", {"optometrist"}, self.clinic, self.branch)
        StructuredReport.objects.create(encounter=self.encounter, patient=self.patient, review_date=date(2026,9,1), report_status="issued")
        response = self.post(user, "service-package", {"service_package":"diabetic_retinal_assessment","reason":"Should be locked"})
        self.assertEqual(response.status_code, 409)

    def test_location_correction_is_audited_and_ordinary_update_remains_immutable(self):
        user = self.user("corr-location", {"optometrist"}, self.clinic, self.branch)
        response = self.post(user, "assessment-location", {"location_type":"community","site_name":"Corrected Site","address":"New address","reason":"Capture location corrected"})
        self.assertEqual(response.status_code, 200, response.data)
        self.encounter.refresh_from_db()
        self.assertEqual(self.encounter.assessment_location_snapshot["site_name"], "Corrected Site")
        event = PatientTimelineEvent.objects.get(event_type="assessment_location_corrected")
        self.assertEqual(event.metadata["previous_location"]["site_name"], "Old Site")
        self.assertEqual(event.metadata["corrected_location"]["site_name"], "Corrected Site")
        self.assertEqual(event.metadata["reason"], "Capture location corrected")
        self.encounter.assessment_location_snapshot = {"site_name":"Silent rewrite"}
        with self.assertRaises(Exception):
            self.encounter.save()

    def test_location_correction_does_not_rewrite_finalized_report_version_snapshot(self):
        user = self.user("corr-location-history", {"optometrist"}, self.clinic, self.branch)
        report = EyeHealthScreeningReport.objects.create(encounter=self.encounter, status="finalized")
        version = EyeHealthScreeningReportVersion.objects.create(
            report=report, version_number=1,
            clinical_snapshot={"assessment_location": dict(self.encounter.assessment_location_snapshot)},
            checksum_sha256="b" * 64, clinician_snapshot={"name":"Synthetic"}, editor=user,
        )
        EyeHealthScreeningReport.objects.filter(pk=report.pk).update(finalized_version=version)
        response = self.post(user, "assessment-location", {"location_type":"community","site_name":"Corrected Site","reason":"Correct snapshot only"})
        self.assertEqual(response.status_code, 200, response.data)
        version.refresh_from_db()
        self.assertEqual(version.clinical_snapshot["assessment_location"]["site_name"], "Old Site")

    def test_location_correction_scope_boundaries(self):
        users = [
            self.user("corr-super-only", (), self.clinic, self.branch, superuser=True),
            self.user("corr-admin", {"clinic_admin"}, self.clinic, self.branch),
            self.user("corr-wrong-branch", {"optometrist"}, self.clinic, self.other_branch),
            self.user("corr-wrong-org", {"optometrist"}, self.other_clinic),
            self.user("corr-hospital", {"optometrist"}, self.hospital),
        ]
        for user in users:
            response = self.post(user, "assessment-location", {"location_type":"clinic","site_name":"Denied","reason":"Denied"})
            self.assertIn(response.status_code, {403,404})
        self.encounter.refresh_from_db()
        self.assertEqual(self.encounter.assessment_location_snapshot["site_name"], "Old Site")



class OcularDiagnosticWorkflowTests(TestCase):
    def setUp(self):
        self.clinical_temp = tempfile.TemporaryDirectory()
        self.storage_override = override_settings(
            CLINICAL_ASSETS_USE_PRIVATE_OBJECT_STORAGE=False,
            PRIVATE_CLINICAL_ASSETS_ROOT=self.clinical_temp.name,
        )
        self.storage_override.enable()
        self.clinic = Organization.objects.create(
            clinic_id="CLN-03",
            name="Ocular Test Clinic",
            organization_type="clinic",
        )
        self.profile = OrganizationProfile.objects.create(
            organization=self.clinic,
            ocular_diagnostics_enabled=True,
            clinic_direct_screening_enabled=True,
            workflow_mode="clinic_managed",
            default_payment_responsibility="patient",
        )
        self.branch = OrganizationBranch.objects.create(
            organization=self.clinic, branch_code="MAIN", name="Main",
            is_head_office=True,
        )
        self.user = User.objects.create_user("ocular-clinician", password="test")
        self.user.groups.add(Group.objects.create(name="optometrist"))
        UserOrganization.objects.create(
            user=self.user, organization=self.clinic
        )
        UserBranchAccess.objects.create(user=self.user, branch=self.branch, is_default=True)
        self.patient = Patient.objects.create(
            patient_id="PAT-OCULAR-1",
            first_name="Test",
            last_name="Patient",
            date_of_birth=date(1980, 1, 1),
            sex="female",
            assigned_clinic=self.clinic,
        )
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.wallet = OrganizationWallet.objects.create(
            organization=self.clinic,
            currency="NGN",
        )
        top_up_wallet(
            self.wallet,
            "10000.00",
            "ocular-ai-test-opening-balance",
        )
        self.clinical_ai_consent = ConsentRecord.objects.create(
            consent_id="CNS-OCULAR-AI-1",
            patient=self.patient,
            consent_type="ai_clinical_review",
            consent_status="granted",
            consent_date=date(2026, 7, 26),
            captured_by="Test clinician",
        )

    def tearDown(self):
        self.storage_override.disable()
        self.clinical_temp.cleanup()

    def payload(self, programme):
        return {
            "encounter_id": f"ENC-{programme}",
            "patient": self.patient.id,
            "encounter_date": "2026-07-26",
            "programme": programme,
            "source_type": "clinic_direct",
            "workflow_route": "clinic_managed",
            "payment_responsibility": "patient",
        }

    def test_ocular_encounter_creates_separate_clinical_record(self):
        response = self.client.post(
            "/api/encounters/",
            self.payload("ocular_diagnostics"),
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        encounter = ScreeningEncounter.objects.get(pk=response.data["id"])
        self.assertEqual(encounter.encounter_type, "ocular_assessment")
        self.assertIsNone(encounter.hospital_referral)
        self.assertTrue(
            OcularDiagnosticAssessment.objects.filter(
                encounter=encounter
            ).exists()
        )

    def test_combined_encounter_has_diabetic_and_eye_health_flags(self):
        response = self.client.post(
            "/api/encounters/",
            self.payload("combined_assessment"),
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        encounter = ScreeningEncounter.objects.get(pk=response.data["id"])
        self.assertTrue(encounter.includes_diabetic_screening)
        self.assertTrue(encounter.includes_eye_health_screening)
        self.assertFalse(encounter.includes_ocular_diagnostics)
        self.assertEqual(encounter.payment_responsibility, "clinic")
        self.assertFalse(hasattr(encounter, "ocular_assessment"))
        self.assertEqual(encounter.assessment_location_snapshot["site_name"], self.branch.name)
        self.assertEqual(encounter.assessment_location_snapshot["branch_code"], self.branch.branch_code)

    def test_combined_encounter_completes_from_finalized_unified_report_without_legacy_structured_report(self):
        response = self.client.post(
            "/api/encounters/",
            self.payload("combined_assessment"),
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        encounter = ScreeningEncounter.objects.get(pk=response.data["id"])
        report = EyeHealthScreeningReport.objects.create(encounter=encounter, status="finalized")
        version = EyeHealthScreeningReportVersion.objects.create(
            report=report, version_number=1, clinical_snapshot={"synthetic": True},
            checksum_sha256="c" * 64, clinician_snapshot={"name": "Synthetic"}, editor=self.user,
        )
        EyeHealthScreeningReport.objects.filter(pk=report.pk).update(finalized_version=version)

        encounter.update_status_from_related_records()
        encounter.refresh_from_db()

        self.assertEqual(encounter.screening_status, "completed")
        self.assertFalse(hasattr(encounter, "structured_report"))

    def test_mobile_location_is_snapshotted_without_rewriting_branch(self):
        payload = self.payload("eye_health_screening")
        payload.update({
            "assessment_location_type": "mobile",
            "assessment_location_name": "Synthetic community site",
            "assessment_location_address": "Synthetic district",
        })
        response = self.client.post("/api/encounters/", payload, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        encounter = ScreeningEncounter.objects.get(pk=response.data["id"])
        self.assertEqual(encounter.assessment_location_snapshot["location_type"], "mobile")
        self.assertEqual(encounter.assessment_location_snapshot["site_name"], "Synthetic community site")
        self.assertEqual(encounter.assessment_location_snapshot["branch_id"], self.branch.pk)
        self.branch.name = "Renamed after assessment"
        self.branch.save(update_fields=["name"])
        encounter.refresh_from_db()
        self.assertEqual(encounter.assessment_location_snapshot["site_name"], "Synthetic community site")

    def test_report_status_sync_preserves_session_attached_after_encounter_load(self):
        response = self.client.post(
            "/api/encounters/", self.payload("diabetic_screening"), format="json"
        )
        self.assertEqual(response.status_code, 201, response.data)
        stale = ScreeningEncounter.objects.get(pk=response.data["id"])
        session = AssessmentServiceSession.objects.create(
            service_date=stale.encounter_date,
            location_type="clinic",
            participating_organization=stale.originating_organization,
            service_branch=stale.service_branch,
            provider_type="sentinel",
            status="active",
            created_by=self.user,
        )
        attached = attach_encounter_to_service_session(stale, session, self.user)
        self.assertIsNone(stale.service_session_id)
        with self.assertRaises(ValidationError):
            stale.save(update_fields=["screening_status"])

        report = StructuredReport.objects.create(
            encounter=stale, patient=stale.patient, review_date=stale.encounter_date
        )
        stale.refresh_from_db()
        self.assertEqual(stale.screening_status, "under_review")
        report.report_status = "clinic_issued"
        report.save(update_fields=["report_status"])
        stale.refresh_from_db()
        self.assertEqual(stale.screening_status, "completed")
        self.assertEqual(stale.service_session_id, session.pk)
        self.assertEqual(stale.service_delivery_snapshot, attached.service_delivery_snapshot)
        self.assertEqual(stale.assessment_location_snapshot, attached.assessment_location_snapshot)

    def test_disabled_clinic_cannot_create_ocular_encounter(self):
        self.profile.ocular_diagnostics_enabled = False
        self.profile.save(update_fields=["ocular_diagnostics_enabled"])
        response = self.client.post(
            "/api/encounters/",
            self.payload("ocular_diagnostics"),
            format="json",
        )
        self.assertEqual(response.status_code, 403)

    def create_ocular_encounter(self, suffix=""):
        payload = self.payload("ocular_diagnostics")
        if suffix:
            payload["encounter_id"] = f"ENC-OCULAR-{suffix}"[:30]
        response = self.client.post(
            "/api/encounters/",
            payload,
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        return ScreeningEncounter.objects.get(pk=response.data["id"])

    def upload_visual_field(self, encounter):
        visual_field = SimpleUploadedFile(
            "right-field.pdf",
            b"%PDF-1.4 test visual field",
            content_type="application/pdf",
        )
        return self.client.post(
            f"/api/encounters/{encounter.id}/ocular-investigations/",
            {
                "investigation_type": "visual_field",
                "laterality": "right",
                "test_type": "24-2 SITA Fast",
                "device_name": "Humphrey",
                "reliability": "reliable",
                "file": visual_field,
            },
            format="multipart",
        )

    def test_visual_field_pdf_is_linked_to_ocular_encounter(self):
        encounter = self.create_ocular_encounter()
        response = self.upload_visual_field(encounter)
        self.assertEqual(response.status_code, 201, response.data)
        investigation = OcularInvestigation.objects.get(
            pk=response.data["id"]
        )
        self.assertEqual(investigation.encounter, encounter)
        self.assertEqual(investigation.investigation_type, "visual_field")
        self.assertEqual(investigation.original_filename, "right-field.pdf")
        self.assertEqual(investigation.storage_kind, "private_clinical")
        self.assertEqual(investigation.file.name, "")
        self.assertNotIn("right-field", investigation.private_object_key)
        self.assertIn(
            f"/api/encounters/ocular-investigations/{investigation.pk}/content/",
            response.data["file"],
        )
        content = self.client.get(
            f"/api/encounters/ocular-investigations/{investigation.pk}/content/"
        )
        self.assertEqual(content.status_code, 200)
        self.assertNotIn(investigation.private_object_key, str(content.headers))
        b"".join(content.streaming_content)

        unauthorized = User.objects.create_user("ocular-wrong-branch")
        unauthorized.groups.add(Group.objects.get(name="optometrist"))
        UserOrganization.objects.create(user=unauthorized, organization=self.clinic)
        other_branch = OrganizationBranch.objects.create(
            organization=self.clinic,
            branch_code="OTHER",
            name="Other",
        )
        UserBranchAccess.objects.create(user=unauthorized, branch=other_branch)
        self.client.force_authenticate(unauthorized)
        self.assertEqual(
            self.client.get(
                f"/api/encounters/ocular-investigations/{investigation.pk}/content/"
            ).status_code,
            403,
        )
        self.client.force_authenticate(self.user)

    def test_ai_review_requires_locked_clinician_assessment(self):
        encounter = self.create_ocular_encounter()
        self.upload_visual_field(encounter)
        response = self.client.post(
            f"/api/encounters/{encounter.id}/ocular-ai-reviews/",
            {"privacy_confirmed": True},
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(OcularAIReview.objects.count(), 0)

    def test_ai_review_requires_separate_clinical_ai_consent_before_charge(self):
        encounter = self.create_ocular_encounter("NO-CONSENT")
        self.upload_visual_field(encounter)
        assessment = encounter.ocular_assessment
        assessment.impression = "Glaucoma suspect"
        assessment.management_plan = "Refer"
        assessment.completed_at = timezone.now()
        assessment.completed_by = self.user
        assessment.save()
        self.clinical_ai_consent.delete()

        response = self.client.post(
            f"/api/encounters/{encounter.id}/ocular-ai-reviews/",
            {"privacy_confirmed": True},
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(OcularAIReview.objects.count(), 0)
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.available_balance, Decimal("10000.00"))

    def test_ai_review_requires_file_privacy_confirmation_before_charge(self):
        encounter = self.create_ocular_encounter("NO-PRIVACY")
        self.upload_visual_field(encounter)
        assessment = encounter.ocular_assessment
        assessment.impression = "Glaucoma suspect"
        assessment.management_plan = "Refer"
        assessment.completed_at = timezone.now()
        assessment.completed_by = self.user
        assessment.save()

        response = self.client.post(
            f"/api/encounters/{encounter.id}/ocular-ai-reviews/",
            {"privacy_confirmed": False},
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(OcularAIReview.objects.count(), 0)
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.available_balance, Decimal("10000.00"))

    @patch("encounters.views.ocular_ai_price_for")
    @patch("encounters.views.run_ocular_ai_review")
    def test_unauthorised_ocular_ai_creates_no_review_or_financial_entries(self, run, price):
        from finance.models import WalletReservation

        self.profile.ai_enabled = False
        self.profile.save(update_fields=["ai_enabled"])
        encounter = self.create_ocular_encounter()
        self.upload_visual_field(encounter)
        assessment = encounter.ocular_assessment
        assessment.impression = "Glaucoma suspect"
        assessment.management_plan = "Refer"
        assessment.completed_at = timezone.now()
        assessment.completed_by = self.user
        assessment.save()
        before = (WalletLedgerEntry.objects.count(), WalletReservation.objects.count())

        for clinic_id, ai_enabled in (("CLN-03", False), ("CLN-002", True)):
            with self.subTest(clinic_id=clinic_id, ai_enabled=ai_enabled):
                self.clinic.clinic_id = clinic_id
                self.clinic.save(update_fields=["clinic_id"])
                self.profile.ai_enabled = ai_enabled
                self.profile.save(update_fields=["ai_enabled"])
                response = self.client.post(
                    f"/api/encounters/{encounter.id}/ocular-ai-reviews/",
                    {"privacy_confirmed": True}, format="json",
                )
                self.assertEqual(response.status_code, 403)
        self.assertFalse(encounter.ocular_ai_reviews.exists())
        self.assertEqual(before, (WalletLedgerEntry.objects.count(), WalletReservation.objects.count()))
        price.assert_not_called()
        run.assert_not_called()

    @patch("encounters.views.run_ocular_ai_review")
    def test_completed_assessment_can_request_structured_ai_review(self, run):
        encounter = self.create_ocular_encounter()
        self.upload_visual_field(encounter)
        assessment = encounter.ocular_assessment
        assessment.impression = "Suspicious glaucomatous optic neuropathy"
        assessment.management_plan = "Refer for glaucoma assessment"
        assessment.completed_at = timezone.now()
        assessment.completed_by = self.user
        assessment.save()
        run.return_value = (
            {
                "suspected_conditions": [
                    {"label": "Glaucoma suspect", "certainty": "probable", "eye": "right"}
                ],
                "supporting_findings": ["Repeatable arcuate field defect"],
                "differential_diagnoses": ["Neurological field defect"],
                "suggested_urgency": "priority",
                "suggested_management": "Specialist glaucoma assessment",
                "limitations": ["Fundus correlation required"],
                "agreement_status": "partial_agreement",
                "disagreement_reasons": [],
                "expert_review_required": False,
            },
            type("Response", (), {"model": "test-model"})(),
        )
        response = self.client.post(
            f"/api/encounters/{encounter.id}/ocular-ai-reviews/",
            {"privacy_confirmed": True},
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["provider"], "openai")
        self.assertEqual(
            response.data["clinical_ai_consent"],
            self.clinical_ai_consent.pk,
        )
        self.assertFalse(
            response.data["transmitted_data_manifest"]["direct_identifiers_included"]
        )
        self.assertEqual(response.data["agreement_status"], "partial_agreement")
        self.assertEqual(response.data["clinician_decision"], "pending")
        self.assertEqual(response.data["fee_amount"], "0.00")
        self.assertEqual(response.data["payment_status"], "free")
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.available_balance, Decimal("10000.00"))

        second = self.client.post(
            f"/api/encounters/{encounter.id}/ocular-ai-reviews/",
            {"privacy_confirmed": True},
            format="json",
        )
        self.assertEqual(second.status_code, 409)
        self.assertEqual(
            WalletLedgerEntry.objects.filter(
                metadata__service_type="ocular_ai_review"
            ).count(),
            0,
        )

    @patch("encounters.views.run_ocular_ai_review")
    def test_failed_ai_review_is_refunded_and_cannot_be_retried(self, run):
        encounter = self.create_ocular_encounter()
        self.upload_visual_field(encounter)
        assessment = encounter.ocular_assessment
        assessment.impression = "Glaucoma suspect"
        assessment.management_plan = "Refer"
        assessment.completed_at = timezone.now()
        assessment.completed_by = self.user
        assessment.save()
        run.side_effect = RuntimeError("Provider unavailable")

        response = self.client.post(
            f"/api/encounters/{encounter.id}/ocular-ai-reviews/",
            {"privacy_confirmed": True},
            format="json",
        )
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.data["payment_status"], "free_failed")
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.available_balance, Decimal("10000.00"))

        second = self.client.post(
            f"/api/encounters/{encounter.id}/ocular-ai-reviews/",
            {"privacy_confirmed": True},
            format="json",
        )
        self.assertEqual(second.status_code, 409)

    @patch("encounters.views.run_ocular_ai_review")
    def test_contract_price_applies_after_clinic_free_review(self, run):
        OcularAIReview.objects.create(
            review_id="OAI-PRIORFREE",
            encounter=self.create_ocular_encounter("PRIOR"),
            requested_by=self.user,
            status="completed",
            provider="hybrid",
            fee_amount=Decimal("0.00"),
            fee_currency="NGN",
            payment_status="free",
            clinician_impression_snapshot="Prior",
            clinician_management_snapshot="Prior",
        )
        contract = PartnerContract.objects.create(
            organization=self.clinic,
            name="Ocular contract",
            programme="ocular_diagnostics",
            status=PartnerContract.Status.ACTIVE,
            currency="NGN",
            effective_from=date(2026, 1, 1),
        )
        rule = PricingRule.objects.create(
            contract=contract,
            name="AI review price",
            service_type="ocular_ai_review",
            gross_amount=Decimal("2750.00"),
            effective_from=date(2026, 1, 1),
        )
        encounter = self.create_ocular_encounter("PAID")
        self.upload_visual_field(encounter)
        assessment = encounter.ocular_assessment
        assessment.impression = "Glaucoma suspect"
        assessment.management_plan = "Refer"
        assessment.completed_at = timezone.now()
        assessment.completed_by = self.user
        assessment.save()
        run.return_value = (
            {
                "suspected_conditions": [],
                "supporting_findings": [],
                "differential_diagnoses": [],
                "suggested_urgency": "routine",
                "suggested_management": "Review",
                "limitations": [],
                "agreement_status": "agreement",
                "disagreement_reasons": [],
                "expert_review_required": False,
            },
            type("Response", (), {"model": "test-model"})(),
        )

        quote = self.client.get(
            f"/api/encounters/{encounter.id}/ocular-ai-reviews/"
        )
        self.assertEqual(quote.data["pricing"]["amount_due"], "2750.00")
        self.assertFalse(quote.data["pricing"]["free_review_available"])
        self.assertEqual(quote.data["pricing"]["pricing_source"], "contract")

        response = self.client.post(
            f"/api/encounters/{encounter.id}/ocular-ai-reviews/",
            {"privacy_confirmed": True},
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["fee_amount"], "2750.00")
        self.assertEqual(response.data["payment_status"], "charged")
        self.assertEqual(response.data["pricing_rule"], rule.pk)
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.available_balance, Decimal("7250.00"))

    def test_ocular_report_composition_rejects_foreign_investigation(self):
        first = self.create_ocular_encounter("REPORT-A")
        second = self.create_ocular_encounter("REPORT-B")
        investigation_response = self.upload_visual_field(second)
        response = self.client.patch(
            f"/api/encounters/{first.id}/ocular-assessment/",
            {
                "report_layout": "with_investigations",
                "selected_ocular_investigation_ids": [
                    investigation_response.data["id"]
                ],
            },
            format="json",
        )
        self.assertEqual(response.status_code, 400)

    def test_invalid_ocular_signing_rolls_back_draft_and_activity(self):
        encounter = self.create_ocular_encounter("SIGN-ROLLBACK")
        url = f"/api/encounters/{encounter.pk}/ocular-assessment/"
        rejected = self.client.patch(
            url, {"impression": "Synthetic impression", "mark_complete": True}, format="json"
        )
        self.assertEqual(rejected.status_code, 400, rejected.data)
        encounter.ocular_assessment.refresh_from_db()
        self.assertEqual(encounter.ocular_assessment.impression, "")
        self.assertFalse(encounter.ocular_assessment.versions.exists())
        activity = PatientTimelineEvent.objects.filter(
            encounter_id=encounter.encounter_id, event_type="ocular_draft_saved"
        )
        self.assertFalse(activity.exists())
        saved = self.client.patch(
            url, {"impression": "Synthetic impression", "mark_complete": "false"}, format="json"
        )
        self.assertEqual(saved.status_code, 200, saved.data)
        self.assertEqual(saved.data["impression"], "Synthetic impression")
        self.assertIsNone(saved.data["signed_at"])
        self.assertEqual(activity.count(), 1)
        encounter.ocular_assessment.refresh_from_db()
        saved_revision = encounter.ocular_assessment.updated_at
        preview = self.client.get(f"{url}pdf/", {"preview": "1", "report_format": "clinician"})
        self.assertEqual(preview.status_code, 200)
        rejected = self.client.patch(url, {
            "mark_complete": True, "expected_updated_at": saved.data["updated_at"],
        }, format="json")
        self.assertEqual(rejected.status_code, 400, rejected.data)
        encounter.ocular_assessment.refresh_from_db()
        self.assertEqual(encounter.ocular_assessment.updated_at, saved_revision)
        self.assertFalse(encounter.ocular_assessment.versions.exists())
        self.assertEqual(activity.count(), 1)

    def test_ocular_draft_revision_rejects_a_stale_editor(self):
        encounter = self.create_ocular_encounter("STALE-EDITOR")
        url = f"/api/encounters/{encounter.pk}/ocular-assessment/"
        revision = self.client.get(url).data["updated_at"]
        first = self.client.patch(url, {
            "expected_updated_at": revision, "impression": "First saved draft",
        }, format="json")
        self.assertEqual(first.status_code, 200, first.data)
        stale = self.client.patch(url, {
            "expected_updated_at": revision, "impression": "Stale draft",
        }, format="json")
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(self.client.get(url).data["impression"], "First saved draft")

    def test_assisted_ocular_signing_requires_scoped_clinician_preview(self):
        encounter = self.create_ocular_encounter("ASSISTED-OCULAR")
        self.patient.consent_status = "completed"
        self.patient.save(update_fields=["consent_status"])
        ConsentRecord.objects.create(
            consent_id="ASSISTED-OCULAR", patient=self.patient, encounter=encounter,
            consent_type="data_sharing", consent_status="granted", consent_date=timezone.localdate(),
        )
        from organizations.models import AssistedClinicGrant
        from users.models import UserSecurityProfile
        from datetime import timedelta

        clinician = User.objects.create_user("assisted-ocular")
        clinician.groups.add(Group.objects.get(name="optometrist"), Group.objects.create(name="sentinel_ops"))
        UserSecurityProfile.objects.create(user=clinician, is_internal_sentinel_staff=True)
        ClinicalProfessionalProfile.objects.create(
            user=clinician, display_name="Synthetic Assisted Clinician", professional_role="Optometrist",
            registration_number="SYN-ASSIST-OCULAR", is_verified=True,
        )
        grant = AssistedClinicGrant.objects.create(
            branch=self.branch, grantee=clinician, granted_by=self.user, purpose="Synthetic delegated ocular reporting",
            expires_at=timezone.now() + timedelta(hours=1), can_draft_reports=True, can_sign_reports=True,
        )
        assistant = APIClient()
        assistant.force_authenticate(clinician)
        path = f"/api/organizations/assisted-workspace/{grant.pk}/encounters/{encounter.pk}/ocular/"
        loaded = assistant.get(path)
        self.assertEqual(loaded.status_code, 200, loaded.data)
        saved = assistant.patch(path, {
            "expected_updated_at": loaded.data["updated_at"], "impression": "Synthetic delegated exam",
            "management_plan": "Synthetic clinician follow-up", "management_outcome": "monitor",
        }, format="json")
        self.assertEqual(saved.status_code, 200, saved.data)
        sign = {"expected_updated_at": saved.data["updated_at"], "mark_complete": True}
        self.assertEqual(assistant.get(path + "pdf/", {"preview": "1", "report_format": "patient"}).status_code, 200)
        self.assertEqual(assistant.patch(path, sign, format="json").status_code, 400)
        self.assertEqual(assistant.get(path + "pdf/", {"preview": "1", "report_format": "clinician"}).status_code, 200)
        finalized = assistant.patch(path, sign, format="json")
        self.assertEqual(finalized.status_code, 200, finalized.data)
        assessment = OcularDiagnosticAssessment.objects.get(encounter=encounter)
        self.assertEqual(assessment.signed_by_id, clinician.pk)
        self.assertEqual(assessment.current_version.clinician_snapshot["assisted_grant_id"], grant.pk)
        self.assertEqual(assessment.current_version.clinician_snapshot["registration_number"], "SYN-ASSIST-OCULAR")
        self.assertEqual(assistant.get(path + "pdf/").status_code, 409)
        grant.revoked_at = timezone.now()
        grant.save(update_fields=["revoked_at"])
        self.assertEqual(assistant.get(path).status_code, 404)

    def test_signed_ocular_variants_are_bound_and_pass_release_gate(self):
        encounter = self.create_ocular_encounter("SIGNED-PDF")
        ClinicalProfessionalProfile.objects.create(
            user=self.user, display_name="Synthetic Optometrist", professional_role="Optometrist",
            registration_number="SYN-TEST", is_verified=True,
        )
        sign_url = f"/api/encounters/{encounter.pk}/ocular-assessment/"
        findings = {"right": {"optic_disc": "disc_haemorrhage"}, "left": {"visual_field": "unreliable"}}
        invalid = self.client.patch(sign_url, {"structured_findings": {
            **findings, "both": {"optic_disc": "rim_thinning_notching"},
        }}, format="json")
        self.assertEqual(invalid.status_code, 400, invalid.data)
        result = self.client.patch(sign_url, {
            "impression": "Synthetic assessment", "management_plan": "Synthetic review plan",
            "management_outcome": "monitor", "structured_findings": findings,
        }, format="json")
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(self.client.get(sign_url).data["structured_findings"], findings)
        sign_request = {"mark_complete": True, "expected_updated_at": result.data["updated_at"]}
        self.assertEqual(self.client.patch(sign_url, {"mark_complete": True}, format="json").status_code, 400)
        self.assertEqual(self.client.patch(sign_url, sign_request, format="json").status_code, 400)
        preview = self.client.get(f"{sign_url}pdf/", {"preview": "1", "report_format": "clinician"})
        self.assertEqual(preview.status_code, 200)
        other_session = APIClient()
        other_session.force_authenticate(self.user)
        self.assertEqual(other_session.patch(sign_url, sign_request, format="json").status_code, 400)
        encounter.right_unaided_va = "6/24"
        encounter.save(update_fields=["right_unaided_va", "updated_at"])
        self.assertEqual(self.client.patch(sign_url, sign_request, format="json").status_code, 400)
        self.assertEqual(self.client.get(f"{sign_url}pdf/", {"preview": "1"}).status_code, 200)
        signed = self.client.patch(sign_url, sign_request, format="json")
        self.assertEqual(signed.status_code, 200, signed.data)
        assessment = OcularDiagnosticAssessment.objects.get(encounter=encounter)
        artifacts = assessment.current_version.audience_artifacts
        self.assertNotEqual(artifacts["patient"]["sha256"], artifacts["clinician"]["sha256"])
        url = f"/api/encounters/{encounter.pk}/ocular-assessment/pdf/"
        self.assertEqual(self.client.get(url).status_code, 409)
        original = assessment.current_version
        self.assertEqual(original.clinical_snapshot["structured_findings"], findings)
        self.assertEqual(original.clinical_snapshot["findings_catalogue_version"], "ocular-findings-v1")
        self.assertEqual(original.clinical_snapshot["structured_findings_lines"], [
            "RE/OD · Optic disc: Optic disc haemorrhage observed",
            "LE/OS · Visual field: Visual field unreliable",
        ])
        correction_url = f"/api/encounters/{encounter.pk}/ocular-assessment/correction/"
        correction = self.client.post(correction_url, {
            "expected_version": original.pk, "reason": "Synthetic correction",
        }, format="json")
        self.assertEqual(correction.status_code, 200, correction.data)
        self.assertEqual(correction.data["report_status"], "returned_to_clinic")
        self.assertEqual(self.client.get(url, {"report_format": "patient", "preview": "1"}).status_code, 200)
        revised = self.client.patch(sign_url, {
            "management_plan": "Revised synthetic plan",
        }, format="json")
        self.assertEqual(revised.status_code, 200, revised.data)
        reissue_request = {"mark_complete": True, "expected_updated_at": revised.data["updated_at"]}
        self.assertEqual(self.client.patch(sign_url, reissue_request, format="json").status_code, 400)
        self.assertEqual(self.client.get(url, {"report_format": "patient", "preview": "1"}).status_code, 200)
        reissued = self.client.patch(sign_url, reissue_request, format="json")
        self.assertEqual(reissued.status_code, 200, reissued.data)
        assessment.refresh_from_db()
        self.assertNotEqual(original.pk, assessment.current_version_id)
        self.assertEqual(assessment.current_version.clinical_snapshot["source_version_id"], original.pk)
        original.refresh_from_db()
        self.assertEqual(original.audience_artifacts, artifacts)
        artifacts = assessment.current_version.audience_artifacts
        EncounterFinancialRecord.objects.update_or_create(encounter=encounter, defaults={
            "status": EncounterFinancialRecord.Status.CAPTURED,
            "financially_releasable": True, "captured_at": timezone.now(),
        })
        self.patient.first_name = "Later synthetic name"
        self.patient.save(update_fields=["first_name"])
        for audience in ("patient", "clinician"):
            response = self.client.get(url, {"report_format": audience})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(hashlib.sha256(response.content).hexdigest(), artifacts[audience]["sha256"])
        historic = self.client.get(url, {"superseded_version": original.pk, "report_format": "clinician"})
        self.assertEqual(historic.status_code, 200)
        self.assertIn("superseded", historic["Content-Disposition"])
        self.assertEqual(hashlib.sha256(historic.content).hexdigest(), original.audience_artifacts["clinician"]["sha256"])
        current_as_historic = self.client.get(url, {"superseded_version": assessment.current_version_id})
        self.assertEqual(current_as_historic.status_code, 404)
        denied = self.client.post(correction_url, {
            "expected_version": assessment.current_version_id, "reason": "Already accessed",
        }, format="json")
        self.assertEqual(denied.status_code, 409)
        amendment_payload = {
            "expected_version": assessment.current_version_id,
            "reason": "Reviewed correction to the signed assessment",
            "request_amendment": True,
        }
        requested = self.client.post(correction_url, amendment_payload, format="json")
        self.assertEqual(requested.status_code, 202, requested.data)
        retry = self.client.post(correction_url, amendment_payload, format="json")
        self.assertEqual(retry.data, requested.data)
        ops_url = f"/api/ops/clinical-reports/ocular/{encounter.pk}/"
        self.assertEqual(self.client.get(ops_url).status_code, 403)
        ops_user = User.objects.create_user("synthetic-amendment-ops")
        ops_user.groups.add(Group.objects.get_or_create(name="sentinel_ops")[0])
        UserSecurityProfile.objects.create(user=ops_user, is_internal_sentinel_staff=True)
        other_session.force_authenticate(ops_user)
        amendment_detail = other_session.get(ops_url)
        self.assertEqual(amendment_detail.status_code, 200, amendment_detail.data)
        self.assertEqual(amendment_detail.data["amendment_request"]["reason"], amendment_payload["reason"])
        decision_url = f"{ops_url}amendment-decision/"
        decision_data = {
            "amendment_request_id": requested.data["amendment_request_id"],
            "expected_version": assessment.current_version_id,
            "decision": "approved", "reason": "Independent review supports a clinical amendment",
        }
        self.assertFalse(amendment_detail.data["amendment_request"]["can_decide"])
        self.assertEqual(other_session.post(decision_url, decision_data, format="json").status_code, 403)
        reviewer_role = Group.objects.get_or_create(name="reviewer")[0]
        ops_role = Group.objects.get(name="sentinel_ops")
        self.user.groups.add(reviewer_role, ops_role)
        UserSecurityProfile.objects.create(user=self.user, is_internal_sentinel_staff=True)
        self.assertEqual(self.client.post(decision_url, decision_data, format="json").status_code, 403)
        ops_user.groups.add(reviewer_role)
        self.assertEqual(other_session.post(decision_url, decision_data, format="json").status_code, 403)
        ClinicalProfessionalProfile.objects.create(
            user=ops_user, display_name="Synthetic independent reviewer", professional_role="Optometrist",
            registration_number="SYN-REVIEW", is_verified=True,
        )
        stale = other_session.post(decision_url, {**decision_data, "expected_version": original.pk}, format="json")
        self.assertEqual(stale.status_code, 409)
        decided = other_session.post(decision_url, decision_data, format="json")
        self.assertEqual(decided.status_code, 200, decided.data)
        self.assertEqual(other_session.post(decision_url, decision_data, format="json").data, decided.data)
        changed = other_session.post(decision_url, {**decision_data, "decision": "rejected"}, format="json")
        self.assertEqual(changed.status_code, 409)
        detail = other_session.get(ops_url).data["amendment_request"]
        self.assertEqual(detail["decision"], "approved")
        self.assertEqual(detail["decision_reason"], decision_data["reason"])
        assessment.refresh_from_db()
        self.assertEqual(assessment.report_status, "issued")
        self.assertEqual(assessment.current_version.audience_artifacts, artifacts)
        issued_id = assessment.current_version_id
        ledger_count = WalletLedgerEntry.objects.count()
        capture_at = EncounterFinancialRecord.objects.get(encounter=encounter).captured_at
        opened = self.client.post(correction_url, {
            "expected_version": issued_id, "open_approved_amendment": True,
        }, format="json")
        self.assertEqual(opened.status_code, 200, opened.data)
        self.assertEqual(opened.data["current_version"], issued_id)
        revised = self.client.patch(sign_url, {
            "expected_updated_at": opened.data["updated_at"],
            "management_plan": "Management after approved amendment",
        }, format="json")
        self.assertEqual(revised.status_code, 200, revised.data)
        sign_payload = {"expected_updated_at": revised.data["updated_at"], "mark_complete": True}
        self.assertEqual(self.client.patch(sign_url, sign_payload, format="json").status_code, 400)
        self.assertEqual(self.client.get(url, {"preview": "1"}).status_code, 200)
        pending = self.client.patch(sign_url, sign_payload, format="json")
        self.assertEqual(pending.status_code, 200, pending.data)
        candidate_id = pending.data["amendment_candidate"]
        self.assertEqual(pending.data["current_version"], issued_id)
        still_issued = self.client.get(url)
        self.assertEqual(hashlib.sha256(still_issued.content).hexdigest(), artifacts["clinician"]["sha256"])
        review_url = f"{ops_url}amendment-release/"
        review = {"candidate_version": candidate_id, "decision": "issue", "reason": "Reviewed corrected management"}
        self.assertEqual(self.client.post(review_url, review, format="json").status_code, 403)
        self.assertEqual(other_session.post(review_url, review, format="json").status_code, 409)
        reviewed = other_session.get(review_url, {"candidate_version": candidate_id})
        self.assertEqual(reviewed.status_code, 200, getattr(reviewed, "data", None))
        returned_id = candidate_id
        returned = other_session.post(review_url, {
            **review, "decision": "return", "reason": "Clarify the corrected management plan",
        }, format="json")
        self.assertEqual(returned.status_code, 200, returned.data)
        self.assertEqual(returned.data["issued_version"], issued_id)
        self.assertEqual(other_session.post(review_url, review, format="json").status_code, 409)
        draft = self.client.get(sign_url)
        self.assertIsNone(draft.data["amendment_candidate"])
        revised = self.client.patch(sign_url, {
            "expected_updated_at": draft.data["updated_at"],
            "management_plan": "Clarified management after independent review",
        }, format="json")
        self.assertEqual(revised.status_code, 200, revised.data)
        self.assertEqual(self.client.get(url, {"preview": "1"}).status_code, 200)
        signed_again = self.client.patch(sign_url, {
            "expected_updated_at": revised.data["updated_at"], "mark_complete": True,
        }, format="json")
        self.assertEqual(signed_again.status_code, 200, signed_again.data)
        candidate_id = signed_again.data["amendment_candidate"]
        self.assertNotEqual(candidate_id, returned_id)
        review["candidate_version"] = candidate_id
        self.assertEqual(other_session.post(review_url, review, format="json").status_code, 409)
        self.assertEqual(other_session.get(review_url, {"candidate_version": candidate_id}).status_code, 200)
        EncounterFinancialRecord.objects.filter(encounter=encounter).update(financially_releasable=False)
        self.assertEqual(other_session.post(review_url, review, format="json").status_code, 409)
        assessment.refresh_from_db()
        self.assertEqual(assessment.current_version_id, issued_id)
        EncounterFinancialRecord.objects.filter(encounter=encounter).update(financially_releasable=True)
        issued = other_session.post(review_url, review, format="json")
        self.assertEqual(issued.status_code, 200, issued.data)
        self.assertEqual(issued.data["issued_version"], candidate_id)
        assessment.refresh_from_db()
        self.assertEqual(assessment.current_version.clinical_snapshot["source_version_id"], issued_id)
        replacement = self.client.get(url)
        self.assertEqual(hashlib.sha256(replacement.content).hexdigest(), assessment.current_version.audience_artifacts["clinician"]["sha256"])
        superseded = self.client.get(url, {"superseded_version": issued_id})
        self.assertEqual(hashlib.sha256(superseded.content).hexdigest(), artifacts["clinician"]["sha256"])
        self.assertEqual(self.client.get(url, {"superseded_version": returned_id}).status_code, 404)
        self.assertEqual(WalletLedgerEntry.objects.count(), ledger_count)
        self.assertEqual(EncounterFinancialRecord.objects.get(encounter=encounter).captured_at, capture_at)
        next_request = self.client.post(correction_url, {
            "expected_version": candidate_id, "reason": "Review a second amendment", "request_amendment": True,
        }, format="json")
        self.assertEqual(next_request.status_code, 202, next_request.data)
        next_request_id = next_request.data["amendment_request_id"]
        decision = other_session.post(decision_url, {
            **decision_data, "expected_version": candidate_id, "amendment_request_id": next_request_id,
        }, format="json")
        self.assertEqual(decision.status_code, 200, decision.data)
        opened_again = self.client.post(correction_url, {
            "expected_version": candidate_id, "open_approved_amendment": True,
        }, format="json")
        self.assertEqual(opened_again.status_code, 200, opened_again.data)
        edited = self.client.patch(sign_url, {
            "expected_updated_at": opened_again.data["updated_at"],
            "management_plan": "Abandoned amendment edit",
        }, format="json")
        self.assertEqual(edited.status_code, 200, edited.data)
        withdrawal = {
            "expected_version": candidate_id, "withdraw_amendment": True,
            "amendment_request_id": next_request_id, "reason": "The proposed amendment is no longer needed",
        }
        withdrawn = self.client.post(correction_url, withdrawal, format="json")
        self.assertEqual(withdrawn.status_code, 200, withdrawn.data)
        self.assertIsNone(withdrawn.data["amendment_request"])
        self.assertEqual(withdrawn.data["management_plan"], assessment.current_version.clinical_snapshot["management_plan"])
        self.assertEqual(self.client.post(correction_url, withdrawal, format="json").status_code, 200)
        self.assertEqual(self.client.post(correction_url, {
            "expected_version": candidate_id, "open_approved_amendment": True,
        }, format="json").status_code, 409)
        self.assertEqual(hashlib.sha256(self.client.get(url).content).hexdigest(), assessment.current_version.audience_artifacts["clinician"]["sha256"])

    def test_ocular_pdf_is_clinic_branded_and_excludes_ai_output(self):
        self.clinic.report_footer_note = "Independent clinical eye report."
        self.clinic.save(update_fields=["report_footer_note"])
        encounter = self.create_ocular_encounter("REPORT")
        assessment = encounter.ocular_assessment
        assessment.impression = "Glaucoma suspect"
        assessment.management_plan = "Refer for specialist assessment"
        assessment.completed_at = timezone.now()
        assessment.completed_by = self.user
        assessment.save()
        OcularAIReview.objects.create(
            review_id="OAI-REPORT",
            encounter=encounter,
            requested_by=self.user,
            status="completed",
            provider="hybrid",
            fee_amount=Decimal("0.00"),
            payment_status="free",
            clinician_impression_snapshot=assessment.impression,
            clinician_management_snapshot=assessment.management_plan,
            suggested_management="RAW AI TEXT MUST NOT APPEAR",
        )

        response = self.client.get(
            f"/api/encounters/{encounter.id}/ocular-assessment/pdf/"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertNotIn(b"RAW AI TEXT MUST NOT APPEAR", response.content)
        self.assertNotIn(b"Sentinel", response.content)

    def test_other_clinic_cannot_download_ocular_pdf(self):
        encounter = self.create_ocular_encounter("SCOPED")
        other = Organization.objects.create(
            clinic_id="CLINIC-OTHER",
            name="Other Clinic",
            organization_type="clinic",
        )
        other_user = User.objects.create_user("other-clinician", password="test")
        UserOrganization.objects.create(user=other_user, organization=other)
        self.client.force_authenticate(other_user)
        response = self.client.get(
            f"/api/encounters/{encounter.id}/ocular-assessment/pdf/"
        )
        self.assertEqual(response.status_code, 403)
