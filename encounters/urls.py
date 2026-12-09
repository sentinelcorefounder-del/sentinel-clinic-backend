from django.urls import path
from .views import (
    ScreeningEncounterListCreateView,
    ScreeningEncounterDetailView,
    PatientEncounterListView,
    PatientActiveReferralListView,
    OcularDiagnosticAssessmentDetailView,
    OcularDiagnosticAssessmentOpsReviewView,
    OcularDiagnosticAssessmentPDFView,
    OcularDiagnosticAssessmentCorrectionView,
    OcularInvestigationListCreateView,
    OcularInvestigationDetailView,
    OcularInvestigationContentView,
    OcularAIReviewListCreateView,
    OcularAIReviewDecisionView,
    EncounterServicePackageCorrectionView,
    EncounterAssessmentLocationCorrectionView,
    EncounterWorkingNoteView,
    EncounterWorklistView,
)

urlpatterns = [
    path("<int:encounter_id>/ocular-assessment/correction/", OcularDiagnosticAssessmentCorrectionView.as_view(), name="ocular-report-correction"),
    path("", ScreeningEncounterListCreateView.as_view(), name="encounter-list-create"),
    path("worklist/", EncounterWorklistView.as_view(), name="encounter-worklist"),
    path("<int:pk>/", ScreeningEncounterDetailView.as_view(), name="encounter-detail"),
    path("<int:pk>/working-note/", EncounterWorkingNoteView.as_view(), name="encounter-working-note"),
    path(
        "<int:pk>/assessment-location/",
        EncounterAssessmentLocationCorrectionView.as_view(),
        name="encounter-assessment-location-correction",
    ),
    path(
        "<int:pk>/service-package/",
        EncounterServicePackageCorrectionView.as_view(),
        name="encounter-service-package-correction",
    ),
    path(
        "<int:encounter_id>/ocular-assessment/",
        OcularDiagnosticAssessmentDetailView.as_view(),
        name="ocular-assessment-detail",
    ),
    path(
        "<int:encounter_id>/ocular-assessment/ops-review/",
        OcularDiagnosticAssessmentOpsReviewView.as_view(),
        name="ocular-assessment-ops-review",
    ),
    path(
        "<int:encounter_id>/ocular-assessment/pdf/",
        OcularDiagnosticAssessmentPDFView.as_view(),
        name="ocular-assessment-pdf",
    ),
    path(
        "<int:encounter_id>/ocular-investigations/",
        OcularInvestigationListCreateView.as_view(),
        name="ocular-investigation-list-create",
    ),
    path(
        "ocular-investigations/<int:pk>/",
        OcularInvestigationDetailView.as_view(),
        name="ocular-investigation-detail",
    ),
    path(
        "ocular-investigations/<int:pk>/content/",
        OcularInvestigationContentView.as_view(),
        name="ocular-investigation-content",
    ),
    path(
        "<int:encounter_id>/ocular-ai-reviews/",
        OcularAIReviewListCreateView.as_view(),
        name="ocular-ai-review-list-create",
    ),
    path(
        "ocular-ai-reviews/<int:pk>/decision/",
        OcularAIReviewDecisionView.as_view(),
        name="ocular-ai-review-decision",
    ),
    path(
        "patient/<int:patient_id>/active-referrals/",
        PatientActiveReferralListView.as_view(),
        name="patient-active-referrals",
    ),
    path(
        "patient/<int:patient_id>/",
        PatientEncounterListView.as_view(),
        name="patient-encounters",
    ),
]
