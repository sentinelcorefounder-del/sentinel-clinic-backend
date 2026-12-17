from datetime import date, timedelta
from io import BytesIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.utils import timezone
from rest_framework.test import APITestCase

from consents.models import ConsentRecord
from encounters.models import OcularInvestigation, ScreeningEncounter
from ops.models import OpsAuditLog
from patients.models import Patient
from reports.models import PatientReportAccess
from uploads.models import AIAnalysis, ImageUpload
from users.models import UserBranchAccess, UserOrganization, UserSecurityProfile
from .models import AssistedClinicGrant, Organization, OrganizationBranch


class AssistedClinicGrantTests(APITestCase):
    grants_path = "/api/organizations/me/assistance-grants/"
    workspace_path = "/api/organizations/assisted-workspace/"

    def setUp(self):
        self.clinic = Organization.objects.create(clinic_id="ASSIST", name="Synthetic Clinic", organization_type="clinic")
        self.branch = OrganizationBranch.objects.create(organization=self.clinic, branch_code="MAIN", name="Main")
        self.other_branch = OrganizationBranch.objects.create(organization=self.clinic, branch_code="OTHER", name="Other")
        self.admin = self.make_user("assist-clinic-admin", "clinic_admin")
        self.ops = self.make_user("assist-sentinel", "sentinel_ops", internal=True)
        self.alternate = self.make_user("assist-other-staff", "sentinel_ops", internal=True)
        self.impostor = self.make_user("assist-unverified", "sentinel_ops")
        UserOrganization.objects.create(user=self.admin, organization=self.clinic)
        UserBranchAccess.objects.create(user=self.admin, branch=self.branch)
        self.patient = Patient.objects.create(
            patient_id="SYN-ASSIST", first_name="Synthetic", last_name="Patient", date_of_birth=date(1980, 1, 1),
            assigned_clinic=self.clinic, assigned_branch=self.branch, consent_status="completed",
        )

    @staticmethod
    def make_user(name, role, internal=False):
        user = get_user_model().objects.create_user(username=name)
        user.groups.add(Group.objects.get_or_create(name=role)[0])
        if internal:
            UserSecurityProfile.objects.create(user=user, is_internal_sentinel_staff=True)
        return user

    def encounter(self, reference, branch, sharing=True):
        encounter = ScreeningEncounter.objects.create(
            encounter_id=reference, patient=self.patient, service_branch=branch, encounter_date=timezone.localdate(),
        )
        if sharing:
            ConsentRecord.objects.create(
                consent_id=f"C-{reference}", patient=self.patient, encounter=encounter,
                consent_type="data_sharing", consent_status="granted", consent_date=timezone.localdate(),
            )
        return encounter

    def test_named_branch_consent_grant_and_immediate_revocation(self):
        accepted = self.encounter("ASSIST-YES", self.branch)
        accepted.right_corrected_pinhole_va = "6/12"
        accepted.left_corrected_pinhole_va = "6/24"
        accepted.save(update_fields=["right_corrected_pinhole_va", "left_corrected_pinhole_va"])
        self.encounter("ASSIST-NO-CONSENT", self.branch, sharing=False)
        outside = self.encounter("ASSIST-OTHER", self.other_branch)
        self.client.force_authenticate(self.admin)
        data = {"branch": self.branch.pk, "grantee": self.ops.username, "purpose": "Synthetic reporting assistance",
                "expires_at": (timezone.now() + timedelta(hours=1)).isoformat()}
        self.assertEqual(self.client.post(self.grants_path, {**data, "branch": self.other_branch.pk}, format="json").status_code, 404)
        self.assertEqual(self.client.post(self.grants_path, {**data, "grantee": self.impostor.username}, format="json").status_code, 400)
        created = self.client.post(self.grants_path, data, format="json")
        self.assertEqual(created.status_code, 201, created.data)
        identifier = created.data["id"]
        detail_url = f"{self.workspace_path}{identifier}/"
        self.client.force_authenticate(self.alternate)
        self.assertEqual(self.client.get(detail_url).status_code, 404)
        self.client.force_authenticate(self.ops)
        opened = self.client.get(detail_url)
        self.assertEqual(opened.status_code, 200, opened.data)
        self.assertEqual([row["encounter_id"] for row in opened.data["encounters"]], [accepted.encounter_id])
        assessment_url = f"{detail_url}encounters/{accepted.pk}/"
        assessment = self.client.get(assessment_url)
        self.assertEqual(assessment.status_code, 200, assessment.data)
        self.assertEqual(assessment.data["encounter"]["measurements"]["right"]["corrected"], "6/12")
        self.assertEqual(assessment.data["encounter"]["measurements"]["left"]["corrected"], "6/24")
        self.assertEqual(self.client.get(f"{detail_url}encounters/{outside.pk}/").status_code, 404)
        self.assertEqual(self.client.post(detail_url, {}, format="json").status_code, 405)
        ConsentRecord.objects.create(
            consent_id="WITHDRAW-ASSIST", patient=self.patient, encounter=accepted, consent_date=timezone.localdate(),
            consent_type="data_sharing", consent_status="withdrawn",
        )
        self.assertEqual(self.client.get(detail_url).data["encounters"], [])
        self.assertEqual(self.client.get(assessment_url).status_code, 404)
        AssistedClinicGrant.objects.filter(pk=identifier).update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.client.get(detail_url).status_code, 404)
        AssistedClinicGrant.objects.filter(pk=identifier).update(expires_at=timezone.now() + timedelta(hours=1))
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.delete(f"{self.grants_path}?id={identifier}").status_code, 204)
        self.client.force_authenticate(self.ops)
        self.assertEqual(self.client.get(detail_url).status_code, 404)
        self.assertEqual(OpsAuditLog.objects.filter(action="assisted_clinic_revoked", actor=self.admin).count(), 1)
        self.assertEqual(OpsAuditLog.objects.filter(action="assisted_clinic_encounter_viewed", actor=self.ops).count(), 1)

    def test_protected_evidence_requires_the_active_grant_and_matching_encounter(self):
        encounter = self.encounter("ASSIST-EVIDENCE", self.branch)
        elsewhere = self.encounter("ASSIST-OUTSIDE", self.other_branch)
        grant = AssistedClinicGrant.objects.create(
            branch=self.branch, grantee=self.ops, granted_by=self.admin,
            purpose="Synthetic evidence review", expires_at=timezone.now() + timedelta(hours=1),
        )
        image = ImageUpload.objects.create(
            encounter=encounter, patient=self.patient, eye_laterality="right", image_type="fundus",
            image_file="synthetic.png", asset_branch=self.branch, asset_organization=self.clinic,
        )
        outside = ImageUpload.objects.create(
            encounter=elsewhere, patient=self.patient, eye_laterality="left", image_type="fundus",
            image_file="outside.png", asset_branch=self.other_branch, asset_organization=self.clinic,
        )
        other_clinic = Organization.objects.create(clinic_id="OTHER-ASSIST", name="Other Clinic", organization_type="clinic")
        foreign_asset = ImageUpload.objects.create(
            encounter=encounter, patient=self.patient, eye_laterality="left", image_type="fundus",
            image_file="foreign.png", asset_organization=other_clinic,
        )
        field = OcularInvestigation.objects.create(
            encounter=encounter, investigation_type="visual_field", laterality="left", file="synthetic.pdf",
            asset_branch=self.branch, asset_organization=self.clinic,
        )
        AIAnalysis.objects.create(image_upload=image, encounter=encounter, patient=self.patient, provider="sentinel")
        path = f"{self.workspace_path}{grant.pk}/encounters/{encounter.pk}/"
        image_path = f"{path}evidence/fundus/{image.pk}/"
        self.assertIn(self.client.get(image_path).status_code, (401, 403))
        self.client.force_authenticate(self.alternate)
        self.assertEqual(self.client.get(image_path).status_code, 404)
        self.client.force_authenticate(self.ops)
        self.assertEqual(self.client.get(f"{path}evidence/fundus/{outside.pk}/").status_code, 404)
        self.assertEqual(self.client.get(f"{path}evidence/fundus/{foreign_asset.pk}/").status_code, 404)
        with patch("uploads.asset_views.open_image_upload", return_value=BytesIO(b"synthetic png")), patch(
            "encounters.clinical_assets.open_ocular_investigation", return_value=BytesIO(b"synthetic pdf"),
        ):
            photo = self.client.get(image_path)
            pdf = self.client.get(f"{path}evidence/investigations/{field.pk}/")
            self.assertEqual(b"".join(photo.streaming_content), b"synthetic png")
            self.assertEqual(photo["Content-Type"], "image/png")
            self.assertIn("no-store", photo["Cache-Control"])
            self.assertEqual(b"".join(pdf.streaming_content), b"synthetic pdf")
            self.assertEqual(pdf["Content-Type"], "application/pdf")
        workspace = self.client.get(path).data["encounter"]
        self.assertEqual(workspace["uploads"][0]["ai_analysis"]["provider"], "sentinel")
        AIAnalysis.objects.filter(image_upload=image).update(provider="openai")
        self.assertNotIn("ai_analysis", self.client.get(path).data["encounter"]["uploads"][0])
        self.assertEqual(OpsAuditLog.objects.filter(action="assisted_clinic_evidence_viewed", actor=self.ops).count(), 2)
        AssistedClinicGrant.objects.filter(pk=grant.pk).update(revoked_at=timezone.now())
        self.assertEqual(self.client.get(image_path).status_code, 404)

    def test_secure_delivery_requires_separate_active_grant_and_records_the_actor(self):
        from django.test import override_settings

        self.ops.groups.add(Group.objects.get_or_create(name="optometrist")[0])
        accepted = self.encounter("ASSIST-DELIVERY", self.branch)
        outside = self.encounter("ASSIST-DELIVERY-OUTSIDE", self.other_branch)
        self.patient.email = "synthetic-delivery@example.invalid"
        self.patient.save(update_fields=["email"])
        grant = AssistedClinicGrant.objects.create(
            branch=self.branch, grantee=self.ops, granted_by=self.admin,
            purpose="Synthetic delegated delivery", expires_at=timezone.now() + timedelta(hours=1),
        )
        root = f"{self.workspace_path}{grant.pk}/encounters/"
        url = f"{root}{accepted.pk}/patient-access/"
        self.client.force_authenticate(self.ops)
        self.assertEqual(self.client.get(url).status_code, 403)
        grant.can_deliver_reports = True
        grant.save(update_fields=["can_deliver_reports"])
        self.assertEqual(self.client.get(f"{root}{outside.pk}/patient-access/").status_code, 404)
        payload = {
            "pathway": "diabetic", "versions": {"diabetic": 1}, "recipient": self.patient.email,
            "recipient_confirmed": True, "consent_confirmed": True,
        }
        with override_settings(FRONTEND_URL="https://synthetic.example.invalid"), patch(
            "reports.secure_patient_access.patient_report_artifacts",
        ) as artifacts:
            wrong = self.client.post(url, {**payload, "recipient": "unknown@example.invalid"}, format="json")
            self.assertEqual(wrong.status_code, 403)
            response = self.client.post(url, payload, format="json")
            self.assertEqual(response.status_code, 201, response.data)
            self.assertEqual(artifacts.call_args.args[0].pk, accepted.pk)
            self.assertEqual(artifacts.call_args.args[2], payload["versions"])
        self.assertEqual(PatientReportAccess.objects.get(pk=response.data["id"]).issued_by_id, self.ops.pk)
        self.assertTrue(OpsAuditLog.objects.filter(action="assisted_clinic_delivery_post", actor=self.ops, entity_id=str(grant.pk)).exists())
        grant.revoked_at = timezone.now()
        grant.save(update_fields=["revoked_at"])
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_previous_app_can_insert_a_grant_with_delivery_disabled(self):
        from django.db import connection

        now = timezone.now()
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO organizations_assistedclinicgrant "
                "(branch_id, grantee_id, granted_by_id, purpose, can_draft_reports, can_sign_reports, expires_at, created_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                [self.branch.pk, self.ops.pk, self.admin.pk, "Previous backend insert", False, False,
                 now + timedelta(hours=1), now],
            )
        self.assertFalse(AssistedClinicGrant.objects.get(purpose="Previous backend insert").can_deliver_reports)
