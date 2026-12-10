from django.db.models import CharField, Exists, OuterRef, Subquery, Value
from django.db.models.functions import Cast, Concat
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from audit.models import PatientTimelineEvent
from onward_referrals.models import OnwardReferral, OnwardReferralEvent
from reports.models import PatientReportAccess
from reports.permissions import has_internal_ops_authority


def urgent_onward_work():
    steps = OnwardReferralEvent.objects.filter(version_id=OuterRef("current_version_id"), event_type="follow_up")
    return OnwardReferral.objects.filter(
        lifecycle__in=("draft", "finalized"), current_version__urgency__in=("urgent", "emergency"),
    ).annotate(
        is_closed=Exists(steps.filter(metadata__stage="closed")),
        follow_up=Subquery(steps.order_by("-pk").values("metadata__stage")[:1]),
    ).filter(is_closed=False)


def pending_secure_delivery():
    return PatientReportAccess.objects.filter(
        revoked_at__isnull=True, submitted_at__isnull=True, expires_at__gt=timezone.now(),
    )


class OpsClinicalExceptionsView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        if not has_internal_ops_authority(request.user):
            raise PermissionDenied("Internal Sentinel Ops authority is required.")
        urgent = urgent_onward_work().order_by("current_version__urgency", "created_at", "pk")
        failures = PatientTimelineEvent.objects.filter(
            patient_id=OuterRef("patient_id"),
            event_type="patient_access_notification_failed",
            event_key__startswith=Concat(
                Value("patient-access:"), Cast(OuterRef("pk"), CharField()),
                Value(":notification_failed:"),
            ),
        )
        delivery = pending_secure_delivery().annotate(email_failed=Exists(failures)).order_by(
            "-email_failed", "created_at", "pk",
        )
        response = Response({
            "urgent_onward": list(urgent.values(
                "referral_uuid", "referral_reference", "encounter__encounter_id", "originating_clinic__name",
                "current_version__urgency", "lifecycle", "follow_up",
            )[:100]),
            "secure_delivery": list(delivery.values(
                "id", "encounter__encounter_id", "clinic__name", "pathway", "created_at", "expires_at",
                "email_failed",
            )[:100]),
        })
        response["Cache-Control"] = "private, no-store"
        return response
