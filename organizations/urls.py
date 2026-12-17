from django.urls import path

from .views import (
    ClinicProvisionView,
    HospitalProvisionView,
    OrganizationDetailView,
    OrganizationListView,
    MyOrganizationCapabilityProfileView,
    OrganizationBranchListCreateView,
    OrganizationBranchDetailView,
    MyPartnerNotificationListView,
    MyPartnerNotificationMarkReadView,
    MyPartnerNotificationMarkAllReadView,
    OrganizationLogoContentView,
)
from .staff import OrganizationStaffListCreateView, OrganizationStaffDetailView
from .assisted_access import AssistedClinicWorkspaceView, AssistedEvidenceContentView, ClinicAssistanceGrantView
from reports.views import (
    AssistedTargetedPDFView, EyeHealthScreeningFinalizeView, EyeHealthScreeningPreviewView,
    EyeHealthScreeningReportView, StructuredReportDetailView, StructuredReportListCreateView,
    StructuredReportPDFView, CombinedScreeningBundleView, clinic_issue_report, submit_report_to_ops,
)
from encounters.views import OcularDiagnosticAssessmentDetailView, OcularDiagnosticAssessmentPDFView
from reports.secure_patient_access import SecurePatientAccessView

urlpatterns = [
    path("me/assistance-grants/", ClinicAssistanceGrantView.as_view(), name="clinic-assistance-grants"),
    path("assisted-workspace/", AssistedClinicWorkspaceView.as_view(), name="assisted-clinic-workspaces"),
    path("assisted-workspace/<int:pk>/", AssistedClinicWorkspaceView.as_view(), name="assisted-clinic-workspace"),
    path("assisted-workspace/<int:pk>/encounters/<int:encounter_id>/", AssistedClinicWorkspaceView.as_view(), name="assisted-encounter"),
    path("assisted-workspace/<int:grant_id>/encounters/<int:encounter_id>/evidence/<str:kind>/<int:asset_id>/", AssistedEvidenceContentView.as_view(), name="assisted-evidence"),
    path("assisted-workspace/<int:grant_id>/encounters/<int:encounter_id>/patient-access/", SecurePatientAccessView.as_view(), name="assisted-patient-access"),
    path("assisted-workspace/<int:grant_id>/encounters/<int:encounter_id>/targeted/", EyeHealthScreeningReportView.as_view(), name="assisted-targeted-report"),
    path("assisted-workspace/<int:grant_id>/encounters/<int:encounter_id>/targeted/<int:pk>/preview/", EyeHealthScreeningPreviewView.as_view(), name="assisted-targeted-preview"),
    path("assisted-workspace/<int:grant_id>/encounters/<int:encounter_id>/targeted/<int:pk>/finalize/", EyeHealthScreeningFinalizeView.as_view(), name="assisted-targeted-finalize"),
    path("assisted-workspace/<int:grant_id>/encounters/<int:encounter_id>/targeted/<int:pk>/pdf/", AssistedTargetedPDFView.as_view(), name="assisted-targeted-pdf"),
    path("assisted-workspace/<int:grant_id>/encounters/<int:encounter_id>/ocular/", OcularDiagnosticAssessmentDetailView.as_view(), name="assisted-ocular-report"),
    path("assisted-workspace/<int:grant_id>/encounters/<int:encounter_id>/ocular/pdf/", OcularDiagnosticAssessmentPDFView.as_view(), name="assisted-ocular-pdf"),
    path("assisted-workspace/<int:grant_id>/encounters/<int:encounter_id>/diabetic/", StructuredReportListCreateView.as_view(), name="assisted-diabetic-list"),
    path("assisted-workspace/<int:grant_id>/encounters/<int:encounter_id>/diabetic/<int:pk>/", StructuredReportDetailView.as_view(), name="assisted-diabetic-detail"),
    path("assisted-workspace/<int:grant_id>/encounters/<int:encounter_id>/diabetic/<int:pk>/pdf/", StructuredReportPDFView.as_view(), name="assisted-diabetic-pdf"),
    path("assisted-workspace/<int:grant_id>/encounters/<int:encounter_id>/diabetic/<int:pk>/clinic-issue/", clinic_issue_report, name="assisted-diabetic-issue"),
    path("assisted-workspace/<int:grant_id>/encounters/<int:encounter_id>/diabetic/<int:pk>/submit-to-ops/", submit_report_to_ops, name="assisted-diabetic-submit"),
    path("assisted-workspace/<int:grant_id>/encounters/<int:encounter_id>/combined/pdf/", CombinedScreeningBundleView.as_view(), name="assisted-combined-pdf"),
    path("", OrganizationListView.as_view(), name="organization-list"),
    path("me/capabilities/", MyOrganizationCapabilityProfileView.as_view(), name="my-organization-capabilities"),
    path("me/notifications/", MyPartnerNotificationListView.as_view(), name="my-partner-notifications"),
    path("me/notifications/<int:pk>/read/", MyPartnerNotificationMarkReadView.as_view(), name="my-partner-notification-read"),
    path("me/notifications/mark-all-read/", MyPartnerNotificationMarkAllReadView.as_view(), name="my-partner-notifications-read-all"),
    path("provision/", ClinicProvisionView.as_view(), name="clinic-provision"),
    path("hospital/provision/", HospitalProvisionView.as_view(), name="hospital-provision"),
    path("<int:pk>/", OrganizationDetailView.as_view(), name="organization-detail"),
    path("<int:pk>/logo/", OrganizationLogoContentView.as_view(), name="organization-logo-content"),
    path("<int:organization_id>/branches/", OrganizationBranchListCreateView.as_view(), name="organization-branches"),
    path("<int:organization_id>/staff/", OrganizationStaffListCreateView.as_view(), name="organization-staff"),
    path("<int:organization_id>/staff/<int:user_id>/", OrganizationStaffDetailView.as_view(), name="organization-staff-detail"),
    path("<int:organization_id>/branches/<int:pk>/", OrganizationBranchDetailView.as_view(), name="organization-branch-detail"),
]
