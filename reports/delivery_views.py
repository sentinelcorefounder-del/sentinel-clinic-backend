from django.conf import settings
from django.core.mail import send_mail
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import serializers
from rest_framework import status
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response
from rest_framework.views import APIView

from common.tenant import get_user_organization
from organizations.services.branches import accessible_branch_ids

from .models import PatientReportDelivery, StructuredReport
from .serializers import PatientReportDeliverySerializer
from .distribution import structured_clean_pdf_ready
from .permissions import has_internal_ops_authority


def _user_is_ops(user):
    return has_internal_ops_authority(user)


def _clinic_scope(user, *, report_prefix=""):
    org = get_user_organization(user)
    if not org or org.organization_type != "clinic":
        raise PermissionDenied("You are not linked to a clinic.")
    scope = Q(**{f"{report_prefix}patient__assigned_clinic": org})
    branches = accessible_branch_ids(user, org)
    if branches is not None:
        scope &= Q(**{f"{report_prefix}encounter__service_branch_id__in": branches}) | Q(**{
            f"{report_prefix}encounter__service_branch__isnull": True,
            f"{report_prefix}patient__assigned_branch_id__in": branches,
        })
    return scope


class PatientDeliveryListCreateView(APIView):
    def get(self, request):
        queryset = PatientReportDelivery.objects.select_related(
            "report",
            "patient",
            "requested_by",
            "sent_by",
        )

        if not _user_is_ops(request.user):
            queryset = queryset.filter(_clinic_scope(request.user, report_prefix="report__"))

        status_filter = (request.query_params.get("status") or "").strip()
        if status_filter:
            queryset = queryset.filter(status=status_filter)

        return Response(
            PatientReportDeliverySerializer(
                queryset,
                many=True,
                context={"request": request},
            ).data
        )

    def post(self, request):
        report_id = request.data.get("report")
        reports = StructuredReport.objects.select_related(
            "patient",
            "patient__assigned_clinic",
        )
        if not _user_is_ops(request.user):
            reports = reports.filter(_clinic_scope(request.user))
        report = reports.filter(pk=report_id).first()

        if not report:
            return Response(
                {"detail": "Report not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        if report.report_status != "issued":
            return Response(
                {"detail": "Only issued reports can be delivered."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not structured_clean_pdf_ready(report):
            return Response(
                {"detail": "Clean report delivery is unavailable until completion and the applicable financial gate pass."},
                status=status.HTTP_402_PAYMENT_REQUIRED,
            )
        if report.issued_version and report.issued_version.clinical_snapshot.get("amendment_request_id"):
            return Response({"detail": "Record confirmed version-linked redistribution from the clinical report workspace."}, status=409)

        recipient = serializers.EmailField().run_validation(request.data.get("recipient") or report.patient.email or "")
        if recipient.casefold() != (report.patient.email or "").strip().casefold():
            return Response(
                {"detail": "Use the email address on the patient record."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if request.data.get("consent_confirmed") is not True or report.patient.consent_status != "completed":
            return Response(
                {
                    "detail": (
                        "Patient consent confirmation is required "
                        "before delivery."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        delivery = PatientReportDelivery.objects.create(
            report=report,
            patient=report.patient,
            recipient=recipient,
            include_images=bool(
                request.data.get("include_images", False)
            ),
            consent_confirmed=True,
            requested_by=request.user,
        )

        return Response(
            PatientReportDeliverySerializer(delivery).data,
            status=status.HTTP_201_CREATED,
        )


class PatientDeliverySendView(APIView):
    @transaction.atomic
    def post(self, request, pk):
        deliveries = PatientReportDelivery.objects.select_for_update(of=("self",)).select_related(
            "report",
            "patient",
            "report__patient__assigned_clinic",
        )
        if not _user_is_ops(request.user):
            deliveries = deliveries.filter(_clinic_scope(request.user, report_prefix="report__"))
        delivery = deliveries.filter(pk=pk).first()

        if not delivery:
            return Response(
                {"detail": "Delivery record not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        if delivery.status == "sent":
            return Response(PatientReportDeliverySerializer(delivery).data)
        if delivery.status not in {"pending", "failed"}:
            return Response({"detail": "This notification cannot be sent."}, status=409)
        if (not delivery.consent_confirmed or delivery.patient.consent_status != "completed"
                or delivery.recipient.casefold() != (delivery.patient.email or "").strip().casefold()):
            return Response({"detail": "Current patient contact and delivery consent must be confirmed."}, status=409)

        if not structured_clean_pdf_ready(delivery.report):
            return Response(
                {"detail": "Clean report delivery is unavailable until completion and the applicable financial gate pass."},
                status=status.HTTP_402_PAYMENT_REQUIRED,
            )
        if delivery.report.issued_version and delivery.report.issued_version.clinical_snapshot.get("amendment_request_id"):
            return Response({"detail": "Record confirmed version-linked redistribution from the clinical report workspace."}, status=409)

        try:
            sent = send_mail(
                subject="A message from Sentinel Health",
                message="Please contact your clinic for a secure copy of your report.",
                from_email=getattr(
                    settings,
                    "DEFAULT_FROM_EMAIL",
                    None,
                ),
                recipient_list=[delivery.patient.email.strip()],
                fail_silently=False,
            )
            if sent != 1:
                raise RuntimeError("The mail backend did not accept the notification.")
        except Exception:
            delivery.status = "failed"
            delivery.failure_reason = "The notification service could not send the message."
            delivery.save(
                update_fields=[
                    "status",
                    "failure_reason",
                    "updated_at",
                ]
            )
            return Response(
                {
                    "detail": "Patient report delivery failed.",
                },
                status=status.HTTP_502_BAD_GATEWAY,
            )

        delivery.status = "sent"
        delivery.sent_by = request.user
        delivery.sent_at = timezone.now()
        delivery.failure_reason = ""
        delivery.save(update_fields=["status", "sent_by", "sent_at", "failure_reason", "updated_at"])
        return Response(
            PatientReportDeliverySerializer(delivery).data
        )
