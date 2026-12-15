import io
import tempfile
from datetime import date
from pathlib import Path
from unittest.mock import patch

from PIL import Image
from django.contrib.auth.models import Group, User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIClient

from encounters.models import ScreeningEncounter
from organizations.models import Organization, OrganizationBranch, OrganizationProfile
from patients.models import Patient
from users.models import UserBranchAccess, UserOrganization

from .models import ImageUpload


def valid_image():
    output = io.BytesIO()
    Image.new("RGB", (32, 32), "red").save(output, format="JPEG")
    return output.getvalue()


class PrivateNormalUploadTests(TestCase):
    def setUp(self):
        self.private_temp = tempfile.TemporaryDirectory()
        self.media_temp = tempfile.TemporaryDirectory()
        self.storage_override = override_settings(
            CLINICAL_ASSETS_USE_PRIVATE_OBJECT_STORAGE=False,
            PRIVATE_CLINICAL_ASSETS_ROOT=self.private_temp.name,
            MEDIA_ROOT=self.media_temp.name,
        )
        self.storage_override.enable()
        self.clinic = Organization.objects.create(
            clinic_id="UPLOAD-CLINIC", name="Upload Clinic", organization_type="clinic"
        )
        self.branch = OrganizationBranch.objects.create(
            organization=self.clinic, branch_code="MAIN", name="Main"
        )
        self.patient = Patient.objects.create(
            patient_id="UPLOAD-PAT", first_name="Synthetic", last_name="Patient",
            date_of_birth=date(1980, 1, 1), sex="female",
            assigned_clinic=self.clinic, assigned_branch=self.branch,
        )
        self.encounter = ScreeningEncounter.objects.create(
            encounter_id="UPLOAD-ENC", patient=self.patient,
            encounter_date=date(2026, 8, 15), originating_organization=self.clinic,
            service_branch=self.branch,
        )
        self.user = User.objects.create_user("upload-user")
        self.user.groups.add(
            Group.objects.create(name="clinic_screener"),
            Group.objects.create(name="optometrist"),
        )
        UserOrganization.objects.create(user=self.user, organization=self.clinic)
        UserBranchAccess.objects.create(user=self.user, branch=self.branch)
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def tearDown(self):
        self.storage_override.disable()
        self.private_temp.cleanup()
        self.media_temp.cleanup()

    def test_new_normal_upload_is_private_and_returns_only_application_url(self):
        response = self.client.post(
            reverse("image-upload-list-create"),
            {
                "encounter": self.encounter.pk,
                "patient": self.patient.pk,
                "eye_laterality": "left",
                "image_type": "fundus",
                "image_file": SimpleUploadedFile(
                    "patient-supplied-name.jpg", valid_image(), content_type="image/jpeg"
                ),
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, 201, response.data)
        upload = ImageUpload.objects.get(pk=response.data["id"])
        self.assertEqual(upload.storage_kind, "private_clinical")
        self.assertEqual(upload.image_file.name, "")
        self.assertNotIn("patient-supplied-name", upload.private_object_key)
        self.assertIn(f"/api/uploads/{upload.pk}/content/", response.data["image_file"])
        self.assertNotIn(upload.private_object_key, str(response.data))
        from uploads.ai_services import image_file_to_data_url
        self.assertTrue(image_file_to_data_url(upload).startswith("data:image/jpeg;base64,"))
        content = self.client.get(reverse("image-upload-content", args=[upload.pk]))
        self.assertEqual(content.status_code, 200)
        if getattr(content, "streaming", False):
            b"".join(content.streaming_content)
    def test_identifier_is_generated_server_side(self):
        response = self.client.post(
            reverse("image-upload-list-create"),
            {"encounter": self.encounter.pk, "patient": self.patient.pk, "eye_laterality":"left", "image_type":"fundus",
             "image_file": SimpleUploadedFile("generated.jpg", valid_image(), content_type="image/jpeg")},
            format="multipart",
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertTrue(response.data["image_upload_id"].startswith("IMG-"))

    def test_duplicate_bytes_return_sanitized_409_and_do_not_autoattach(self):
        first = self.client.post(
            reverse("image-upload-list-create"),
            {"encounter": self.encounter.pk, "patient": self.patient.pk, "eye_laterality":"left", "image_type":"fundus",
             "image_file": SimpleUploadedFile("first-name.jpg", valid_image(), content_type="image/jpeg")},
            format="multipart",
        )
        self.assertEqual(first.status_code, 201, first.data)
        second_encounter = ScreeningEncounter.objects.create(
            encounter_id="UPLOAD-ENC-2", patient=self.patient, encounter_date=date(2026,8,16),
            originating_organization=self.clinic, service_branch=self.branch,
        )
        duplicate = self.client.post(
            reverse("image-upload-list-create"),
            {"encounter": second_encounter.pk, "patient": self.patient.pk, "eye_laterality":"right", "image_type":"fundus",
             "image_file": SimpleUploadedFile("renamed-copy.jpg", valid_image(), content_type="image/jpeg")},
            format="multipart",
        )
        self.assertEqual(duplicate.status_code, 409, duplicate.data)
        text = str(duplicate.data).lower()
        self.assertIn("already been uploaded", text)
        for forbidden in ("private_image_unique_org_checksum", "integrityerror", "sha256", "private_object_key", "constraint", "sql"):
            self.assertNotIn(forbidden, text)
        self.assertEqual(ImageUpload.objects.count(), 1)
        self.assertFalse(ImageUpload.objects.filter(encounter=second_encounter).exists())

    def test_legacy_default_image_uses_same_protected_endpoint(self):
        upload = ImageUpload.objects.create(
            image_upload_id="LEGACY-UPLOAD", encounter=self.encounter,
            patient=self.patient, eye_laterality="right",
            image_file=SimpleUploadedFile("legacy.jpg", valid_image(), content_type="image/jpeg"),
        )
        response = self.client.get(reverse("image-upload-content", args=[upload.pk]))
        self.assertEqual(response.status_code, 200)
        if getattr(response, "streaming", False):
            b"".join(response.streaming_content)
    @patch("uploads.models.ImageUpload.save", side_effect=RuntimeError("database failure"))
    def test_database_failure_removes_prepared_private_object(self, mocked_save):
        self.client.raise_request_exception = False
        response = self.client.post(
            reverse("image-upload-list-create"),
            {
                "encounter": self.encounter.pk,
                "patient": self.patient.pk,
                "eye_laterality": "left",
                "image_type": "fundus",
                "image_file": SimpleUploadedFile(
                    "failed.jpg", valid_image(), content_type="image/jpeg"
                ),
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, 500)
        self.assertFalse(ImageUpload.objects.exists())
        self.assertEqual(
            [path for path in Path(self.private_temp.name).rglob("*") if path.is_file()],
            [],
        )

# Create your tests here.


class SplitClinicAssetAccessRegressionTests(TestCase):
    def test_clinic_user_can_access_asset_with_stale_treasury_asset_organization(self):
        from uploads.access import can_access_clinical_asset
        treasury = Organization.objects.create(clinic_id="SNT-TREASURY-T", name="Treasury", organization_type="sentinel")
        clinic = Organization.objects.create(clinic_id="SNT-CLINIC-T", name="Clinic", organization_type="clinic")
        branch = OrganizationBranch.objects.create(organization=clinic, branch_code="MAIN", name="Main")
        patient = Patient.objects.create(patient_id="ASSET-SPLIT-P", first_name="A", last_name="Patient", date_of_birth=date(1980,1,1), sex="female", assigned_clinic=clinic, assigned_branch=branch)
        encounter = ScreeningEncounter.objects.create(encounter_id="ASSET-SPLIT-E", patient=patient, encounter_date=date(2026,8,28), originating_organization=treasury, service_branch=branch, programme="ocular_diagnostics", service_package="comprehensive_ocular_assessment")
        user = User.objects.create_user("asset-split-admin")
        user.groups.add(Group.objects.get_or_create(name="clinic_admin")[0])
        UserOrganization.objects.create(user=user, organization=clinic)
        UserBranchAccess.objects.create(user=user, branch=branch, has_all_branch_access=True)
        self.assertTrue(can_access_clinical_asset(user, encounter=encounter, organization=treasury, branch=branch))


class ExternalFundusAIProviderTests(TestCase):
    def setUp(self):
        clinic = Organization.objects.create(clinic_id="CLN-002", name="AI Clinic")
        self.profile = OrganizationProfile.objects.create(organization=clinic, ai_enabled=False)
        patient = Patient(assigned_clinic=clinic)
        self.upload = ImageUpload(encounter=ScreeningEncounter(patient=patient), patient=patient)

    @override_settings(OPENAI_API_KEY="mock-only")
    def test_unapproved_and_missing_profiles_keep_native_inference(self):
        from .ai_services import run_ai_analysis

        with patch("uploads.ai_services.analyze_with_sentinel_ai") as native, patch(
            "uploads.ai_services.call_openai_for_observation"
        ) as external:
            for provider in ("sentinel", "openai", "hybrid"):
                with self.subTest(provider=provider), self.settings(AI_PROVIDER=provider):
                    self.assertIs(run_ai_analysis(self.upload), native.return_value)
            self.profile.delete()
            with self.settings(AI_PROVIDER="openai"):
                self.assertIs(run_ai_analysis(self.upload), native.return_value)
            self.assertEqual(native.call_count, 4)
            external.assert_not_called()

    @override_settings(AI_PROVIDER="openai", OPENAI_API_KEY="mock-only")
    def test_authorised_openai_and_native_fallback_on_provider_failure(self):
        from .ai_services import run_ai_analysis

        self.profile.ai_enabled = True
        self.profile.save(update_fields=["ai_enabled"])
        with patch("uploads.ai_services.analyze_with_openai") as external, patch(
            "uploads.ai_services.analyze_with_sentinel_ai"
        ) as native:
            external.return_value.ai_status = "completed"
            self.assertIs(run_ai_analysis(self.upload), external.return_value)
            external.assert_called_once_with(self.upload)
            native.assert_not_called()

            external.return_value.ai_status = "failed"
            self.assertIs(run_ai_analysis(self.upload), native.return_value)
            with self.settings(OPENAI_API_KEY=""):
                self.assertIs(run_ai_analysis(self.upload), native.return_value)
            self.assertEqual(external.call_count, 2)

    @override_settings(AI_PROVIDER="hybrid", OPENAI_API_KEY="mock-only")
    def test_authorised_hybrid_is_routed_and_external_boundary_fails_closed(self):
        from .ai_services import call_openai_for_observation, run_ai_analysis

        with patch("openai.OpenAI") as provider:
            with self.assertRaises(PermissionError):
                call_openai_for_observation(self.upload)
            provider.assert_not_called()
        self.profile.ai_enabled = True
        self.profile.save(update_fields=["ai_enabled"])
        with patch("uploads.ai_services.analyze_with_hybrid_ai") as hybrid:
            self.assertIs(run_ai_analysis(self.upload), hybrid.return_value)
            hybrid.assert_called_once_with(self.upload)


    @override_settings(AI_PROVIDER="hybrid", OPENAI_API_KEY="mock-only")
    def test_enabled_clinic_outside_fundus_allowlist_keeps_native_inference(self):
        from .ai_services import run_ai_analysis

        clinic = self.profile.organization
        clinic.clinic_id = "AI-NOT-APPROVED"
        clinic.save(update_fields=["clinic_id"])
        self.profile.ai_enabled = True
        self.profile.save(update_fields=["ai_enabled"])
        with patch("uploads.ai_services.analyze_with_sentinel_ai") as native, patch(
            "uploads.ai_services.analyze_with_hybrid_ai"
        ) as hybrid:
            self.assertIs(run_ai_analysis(self.upload), native.return_value)
            native.assert_called_once_with(self.upload)
            hybrid.assert_not_called()
