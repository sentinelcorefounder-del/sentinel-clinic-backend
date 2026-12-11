from django.core.paginator import Paginator
from django.db.models import CharField, Exists, OuterRef, Q, Subquery, Value
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast, Concat
from django.utils import timezone
from rest_framework import serializers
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
        appointment_date=Subquery(
            steps.filter(metadata__stage="booked").annotate(
                booked_date=KeyTextTransform("appointment_date", "metadata"),
            ).order_by("-pk").values("booked_date")[:1],
        ),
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
        filters = serializers.Serializer(data=request.query_params)
        filters.fields["from_date"] = serializers.DateField(required=False)
        filters.fields["to_date"] = serializers.DateField(required=False)
        filters.fields["appointment_before"] = serializers.DateField(required=False)
        filters.fields["search"] = serializers.CharField(max_length=120, required=False, allow_blank=True)
        filters.fields["referral_page"] = serializers.IntegerField(min_value=1, default=1)
        filters.fields["delivery_page"] = serializers.IntegerField(min_value=1, default=1)
        filters.is_valid(raise_exception=True)
        data = filters.validated_data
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
        if data.get("from_date") and data.get("to_date") and data["to_date"] < data["from_date"]:
            raise serializers.ValidationError({"to_date": "The end date cannot precede the start date."})
        if data.get("from_date"):
            urgent = urgent.filter(encounter__encounter_date__gte=data["from_date"])
            delivery = delivery.filter(encounter__encounter_date__gte=data["from_date"])
        if data.get("to_date"):
            urgent = urgent.filter(encounter__encounter_date__lte=data["to_date"])
            delivery = delivery.filter(encounter__encounter_date__lte=data["to_date"])
        if appointment_before := data.get("appointment_before"):
            urgent = urgent.filter(follow_up="booked", appointment_date__lt=appointment_before.isoformat())
        if search := data.get("search"):
            encounter = Q(encounter__encounter_id__icontains=search)
            urgent = urgent.filter(encounter | Q(referral_reference__icontains=search) | Q(originating_clinic__name__icontains=search))
            delivery = delivery.filter(encounter | Q(clinic__name__icontains=search))
        referral_page = Paginator(urgent.values(
            "referral_uuid", "referral_reference", "encounter__encounter_id", "originating_clinic__name",
            "encounter__encounter_date", "current_version__urgency", "lifecycle", "follow_up", "appointment_date",
        ), 25).get_page(data["referral_page"])
        delivery_page = Paginator(delivery.values(
            "id", "encounter__encounter_id", "clinic__name", "pathway", "created_at", "expires_at",
            "encounter__encounter_date", "email_failed",
        ), 25).get_page(data["delivery_page"])

        def pagination(page):
            return {"page": page.number, "pages": page.paginator.num_pages, "count": page.paginator.count}

        response = Response({
            "urgent_onward": list(referral_page.object_list), "referral_pagination": pagination(referral_page),
            "secure_delivery": list(delivery_page.object_list), "delivery_pagination": pagination(delivery_page),
        })
        response["Cache-Control"] = "private, no-store"
        return response
