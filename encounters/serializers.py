from rest_framework import serializers
from audit.services import record_encounter_draft_save
from reports.findings_library import (
    DIABETIC_FINDINGS, DIABETIC_FINDINGS_VERSION, OCULAR_FINDINGS, OCULAR_FINDINGS_VERSION,
    findings_catalogue, normalise_eye_findings,
)
from .laterality import eye_display_order
from .measurements import age_at_assessment
from .models import (
    EncounterWorkingNote,
    OcularAIReview,
    OcularDiagnosticAssessment,
    OcularInvestigation,
    ScreeningEncounter,
)


class OcularInvestigationSerializer(serializers.ModelSerializer):
    uploaded_by_display = serializers.SerializerMethodField()

    class Meta:
        model = OcularInvestigation
        fields = [
            "id", "investigation_id", "encounter", "investigation_type",
            "laterality", "test_type", "device_name", "performed_at",
            "reliability", "reliability_notes", "interpretation", "file",
            "original_filename", "uploaded_by_display", "uploaded_at",
        ]
        read_only_fields = [
            "investigation_id", "encounter", "original_filename",
            "uploaded_by_display", "uploaded_at",
        ]

    def get_uploaded_by_display(self, obj):
        user = obj.uploaded_by
        return (user.get_full_name() or user.username) if user else ""

    def to_representation(self, instance):
        data = super().to_representation(instance)
        path = f"/api/encounters/ocular-investigations/{instance.pk}/content/"
        request = self.context.get("request")
        data["file"] = request.build_absolute_uri(path) if request else path
        return data

    def validate_file(self, value):
        if value.size > 25 * 1024 * 1024:
            raise serializers.ValidationError("Maximum file size is 25 MB.")
        allowed = {"application/pdf", "image/jpeg", "image/png"}
        if getattr(value, "content_type", "") not in allowed:
            raise serializers.ValidationError("Upload a PDF, JPEG, or PNG file.")
        return value


class OcularAIReviewSerializer(serializers.ModelSerializer):
    requested_by_display = serializers.SerializerMethodField()
    decided_by_display = serializers.SerializerMethodField()
    encounter_changed_since_review = serializers.SerializerMethodField()

    class Meta:
        model = OcularAIReview
        fields = [
            "id", "review_id", "encounter", "status", "provider",
            "fee_amount", "fee_currency", "payment_status", "pricing_rule",
            "model_version", "clinician_impression_snapshot",
            "clinician_management_snapshot", "suspected_conditions",
            "supporting_findings", "differential_diagnoses",
            "suggested_urgency", "suggested_management", "limitations",
            "agreement_status", "disagreement_reasons",
            "expert_review_required", "error_message", "clinician_decision",
            "clinician_decision_notes", "requested_by_display",
            "decided_by_display", "decided_at", "requested_at", "completed_at",
            "encounter_changed_since_review",
            "clinical_ai_consent", "training_consent", "consent_checked_at",
            "privacy_verified_at", "deidentified_review_reference",
            "transmitted_data_manifest",
        ]
        read_only_fields = fields

    def get_requested_by_display(self, obj):
        user = obj.requested_by
        return (user.get_full_name() or user.username) if user else ""

    def get_decided_by_display(self, obj):
        user = obj.decided_by
        return (user.get_full_name() or user.username) if user else ""

    def get_encounter_changed_since_review(self, obj):
        try:
            assessment = obj.encounter.ocular_assessment
        except OcularDiagnosticAssessment.DoesNotExist:
            return True
        return (
            assessment.impression != obj.clinician_impression_snapshot
            or assessment.management_plan != obj.clinician_management_snapshot
        )


class OcularDiagnosticAssessmentSerializer(serializers.ModelSerializer):
    completed_by_display = serializers.SerializerMethodField()
    findings_catalogue = serializers.SerializerMethodField()

    def get_findings_catalogue(self, obj):
        return findings_catalogue(OCULAR_FINDINGS_VERSION, OCULAR_FINDINGS)

    def validate_structured_findings(self, value):
        try:
            return normalise_eye_findings(value, OCULAR_FINDINGS)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc)) from exc

    def update(self, instance, validated_data):
        changed = any(getattr(instance, field) != value for field, value in validated_data.items())
        draft = super().update(instance, validated_data)
        request = self.context.get("request")
        if changed and request and request.user.is_authenticated:
            record_encounter_draft_save(draft, actor=request.user, kind="ocular")
        return draft

    class Meta:
        model = OcularDiagnosticAssessment
        fields = [
            "id", "encounter", "fundus_photography_performed",
            "visual_field_performed", "tonometry_performed",
            "visual_acuity_performed", "anterior_eye_assessment_performed",
            "presenting_complaint", "ocular_history", "anterior_eye_findings",
            "fundus_findings", "visual_field_summary", "tonometry_summary",
            "structured_findings", "findings_catalogue",
            "impression", "management_plan", "management_outcome",
            "report_layout", "selected_fundus_upload_ids",
            "selected_ocular_investigation_ids", "attachment_captions",
            "completed_at", "completed_by", "completed_by_display",
            "report_status", "signed_at", "signed_by", "signer_snapshot",
            "submitted_to_ops_at", "submitted_to_ops_by",
            "ops_reviewed_at", "ops_reviewed_by", "ops_review_note",
            "issued_at", "issued_by", "current_version",
            "amendment_request", "amendment_candidate",
            "created_at", "updated_at",
        ]
        read_only_fields = [
            "encounter", "completed_at", "completed_by",
            "completed_by_display", "report_status", "signed_at", "signed_by",
            "signer_snapshot", "submitted_to_ops_at", "submitted_to_ops_by",
            "ops_reviewed_at", "ops_reviewed_by", "ops_review_note",
            "issued_at", "issued_by", "current_version",
            "amendment_request", "amendment_candidate",
            "created_at", "updated_at",
        ]

    def get_completed_by_display(self, obj):
        user = obj.completed_by
        return user.get_full_name() or user.username if user else ""

    def validate(self, attrs):
        assessment = self.instance
        if not assessment:
            return attrs
        layout = attrs.get("report_layout", assessment.report_layout)
        fundus_ids = attrs.get(
            "selected_fundus_upload_ids",
            assessment.selected_fundus_upload_ids,
        )
        investigation_ids = attrs.get(
            "selected_ocular_investigation_ids",
            assessment.selected_ocular_investigation_ids,
        )
        if layout == "text_only" and (fundus_ids or investigation_ids):
            raise serializers.ValidationError({
                "report_layout": "Text-only reports cannot include attachments."
            })
        fundus_eyes = dict(
            assessment.encounter.image_uploads.filter(
                id__in=fundus_ids, image_type="fundus"
            ).values_list("id", "eye_laterality")
        )
        if set(fundus_eyes) != set(fundus_ids):
            raise serializers.ValidationError({
                "selected_fundus_upload_ids": (
                    "Every selected fundus image must belong to this encounter."
                )
            })
        if len(fundus_ids) != len(set(fundus_eyes.values())):
            raise serializers.ValidationError({
                "selected_fundus_upload_ids": "Select no more than one fundus image per eye.",
            })
        investigation_eyes = dict(
            assessment.encounter.ocular_investigations.filter(
                id__in=investigation_ids
            ).values_list("id", "laterality")
        )
        if set(investigation_eyes) != set(investigation_ids):
            raise serializers.ValidationError({
                "selected_ocular_investigation_ids": (
                    "Every selected investigation must belong to this encounter."
                )
            })
        if len(investigation_ids) != len(investigation_eyes):
            raise serializers.ValidationError({
                "selected_ocular_investigation_ids": "Each investigation can be selected once.",
            })
        if fundus_ids or "selected_fundus_upload_ids" in attrs:
            attrs["selected_fundus_upload_ids"] = sorted(
                fundus_ids, key=lambda item_id: eye_display_order(fundus_eyes[item_id])
            )
        if investigation_ids or "selected_ocular_investigation_ids" in attrs:
            attrs["selected_ocular_investigation_ids"] = sorted(
                investigation_ids, key=lambda item_id: eye_display_order(investigation_eyes[item_id])
            )
        return attrs


class EncounterWorkingNoteSerializer(serializers.ModelSerializer):
    body = serializers.CharField(allow_blank=True, max_length=4000)
    previous_id = serializers.IntegerField(min_value=1, allow_null=True, write_only=True)
    modified_by = serializers.SerializerMethodField()

    def get_modified_by(self, note):
        return note.actor.get_full_name() or note.actor.get_username()

    class Meta:
        model = EncounterWorkingNote
        fields = ["id", "body", "previous_id", "modified_by", "created_at"]
        read_only_fields = ["id", "created_at"]

    def create(self, validated_data):
        validated_data.pop("previous_id")
        return super().create(validated_data)


class ScreeningEncounterSerializer(serializers.ModelSerializer):
    diabetic_findings_catalogue = serializers.SerializerMethodField()
    patient_name = serializers.SerializerMethodField()
    sentinel_patient_id = serializers.SerializerMethodField()
    age_at_assessment = serializers.SerializerMethodField()
    working_note = serializers.SerializerMethodField()
    can_edit_working_note = serializers.SerializerMethodField()
    report_progress = serializers.SerializerMethodField()
    clinical_activity = serializers.SerializerMethodField()
    combined_progress = serializers.SerializerMethodField()

    def get_diabetic_findings_catalogue(self, encounter):
        if encounter.includes_diabetic_screening:
            return findings_catalogue(DIABETIC_FINDINGS_VERSION, DIABETIC_FINDINGS)

    def get_combined_progress(self, encounter):
        if encounter.programme != "combined_assessment":
            return None
        diabetic = getattr(encounter, "structured_report", None)
        targeted = getattr(encounter, "eye_health_report", None)
        if targeted and targeted.status == "finalized":
            targeted_status = targeted.review_status if targeted.review_status == "awaiting_ops" else "finalized"
        elif targeted and targeted.correction_source_version_id:
            targeted_status = "correction_in_progress"
        else:
            targeted_status = targeted.status if targeted else "not_started"
        targeted_amendment = None
        if targeted and targeted.amendment_request_id:
            targeted_amendment = "awaiting_independent_review" if targeted.amendment_candidate_id else "amendment_draft"
        elif targeted and targeted.hospital_released_version_id and targeted.hospital_released_version_id != targeted.finalized_version_id:
            targeted_amendment = "awaiting_hospital_redistribution"
        diabetic_amendment = None
        if diabetic and diabetic.amendment_request_id:
            diabetic_amendment = "awaiting_independent_review" if diabetic.amendment_candidate_id else "amendment_draft"
        elif diabetic and diabetic.hospital_released_version_id and diabetic.hospital_released_version_id != diabetic.issued_version_id:
            diabetic_amendment = "awaiting_hospital_redistribution"
        return {
            "overall": encounter.screening_status,
            "diabetic": diabetic.report_status if diabetic else "no_separate_report",
            "targeted": targeted_status,
            "targeted_amendment": targeted_amendment,
            "diabetic_amendment": diabetic_amendment,
        }

    def get_clinical_activity(self, encounter):
        if not hasattr(encounter, "worklist_intake_at"):
            return None
        candidates = [
            (encounter.created_at, None),
            (encounter.worklist_intake_at, encounter.worklist_intake_actor),
            (encounter.worklist_report_at, encounter.worklist_report_actor),
        ]
        latest = getattr(encounter, "latest_working_notes", ())
        candidates.extend(
            (getattr(encounter, f"worklist_{name}_at", None), getattr(encounter, f"worklist_{name}_actor", None))
            for name in ("image", "investigation", "diabetic_version", "targeted_version")
        )
        if latest:
            note = latest[0]
            candidates.append((note.created_at, note.actor.get_full_name() or note.actor.get_username()))
        date, actor = max(
            ((time, actor) for time, actor in candidates if time),
            key=lambda item: (item[0], bool(item[1])),
        )
        clinic = encounter.patient.assigned_clinic
        return {
            "modified_at": date.isoformat(),
            "modified_by": actor,
            "timezone": clinic.timezone_name if clinic else "UTC",
        }

    def get_report_progress(self, encounter):
        if not hasattr(encounter, "worklist_delivery_status"):
            return None

        reports = {}
        diabetic = getattr(encounter, "structured_report", None)
        targeted = getattr(encounter, "eye_health_report", None)
        ocular = getattr(encounter, "ocular_assessment", None)
        if encounter.includes_diabetic_screening:
            reports["diabetic"] = {
                "status": diabetic.report_status if diabetic else (
                    "no_separate_report" if targeted else "not_started"
                ),
                "outcome": diabetic.urgency_outcome if diabetic else "",
                "delivery": (
                    encounter.worklist_delivery_status or (
                        "recorded_sent" if diabetic.patient_delivered_at else "no_delivery_record"
                    )
                ) if diabetic else "",
            }
        if encounter.includes_eye_health_screening or encounter.programme == "eye_health_screening":
            status = targeted.status if targeted else "not_started"
            if targeted and targeted.review_status in {"awaiting_ops", "returned_to_clinic"}:
                status = targeted.review_status
            elif targeted and targeted.status == "draft" and targeted.correction_source_version_id:
                status = "correction_in_progress"
            reports["targeted"] = {
                "status": status, "outcome": targeted.outcome if targeted else "", "delivery": "",
            }
        if encounter.includes_ocular_diagnostics:
            reports["ocular"] = {
                "status": ocular.report_status if ocular else "not_started",
                "outcome": ocular.management_outcome if ocular and ocular.completed_at else "",
                "delivery": "",
            }
        return reports

    def get_can_edit_working_note(self, encounter):
        return hasattr(encounter, "latest_working_notes")

    def get_working_note(self, encounter):
        if not hasattr(encounter, "latest_working_notes"):
            return None
        latest = encounter.latest_working_notes
        return EncounterWorkingNoteSerializer(latest[0]).data if latest else None

    def get_patient_name(self, encounter):
        patient = encounter.patient
        return f"{patient.first_name} {patient.last_name}".strip()

    def get_sentinel_patient_id(self, encounter):
        master = encounter.patient.master_patient
        return master.sentinel_patient_id if master else None

    def get_age_at_assessment(self, encounter):
        return age_at_assessment(encounter.patient.date_of_birth, encounter.encounter_date)

    assessment_location_type = serializers.ChoiceField(
        choices=[("clinic", "Clinic"), ("hospital", "Hospital"), ("mobile", "Mobile / client site")],
        write_only=True, required=False,
    )
    assessment_location_name = serializers.CharField(write_only=True, required=False, allow_blank=True, max_length=255)
    assessment_location_address = serializers.CharField(write_only=True, required=False, allow_blank=True, max_length=500)
    poor_va_flag = serializers.SerializerMethodField()
    poor_va_reason = serializers.SerializerMethodField()
    source_hospital_name = serializers.SerializerMethodField()
    originating_organization_name = serializers.SerializerMethodField()
    ocular_assessment = OcularDiagnosticAssessmentSerializer(read_only=True)
    service_package_locked = serializers.SerializerMethodField()
    targeted_screening_report_status = serializers.SerializerMethodField()

    class Meta:
        model = ScreeningEncounter

        fields = [
            "id",
            "encounter_id",
            "patient",
            "patient_name",
            "sentinel_patient_id",
            "age_at_assessment",
            "working_note",
            "can_edit_working_note",
            "report_progress",
            "combined_progress",
            "diabetic_findings_catalogue",
            "clinical_activity",
            "encounter_date",
            "encounter_type",
            "programme",
            "service_package",
            "service_package_locked",
            "targeted_screening_report_status",
            "assessment_location_snapshot",
            "assessment_location_type",
            "assessment_location_name",
            "assessment_location_address",
            "ocular_assessment",
            "source_type",
            "workflow_route",
            "payment_responsibility",
            "originating_organization",
            "originating_organization_name",
            "service_branch",
            "hospital_referral",
            "source_hospital_name",
            "source_override_reason",
            "source_overridden_by",
            "source_overridden_at",
            "screening_status",

            # Legacy fields
            "visual_acuity_left",
            "visual_acuity_right",

            # Technician VA capture
            "left_unaided_va",
            "right_unaided_va",
            "left_corrected_pinhole_va",
            "right_corrected_pinhole_va",
            "left_va_method",
            "right_va_method",

            # technician/clinical intake
            "is_diabetic",
            "diabetes_status",
            "diabetes_duration",
            "symptoms_notes",
            "clinical_notes",

            # IOP
            "iop_before_dilation_left",
            "iop_before_dilation_right",
            "iop_after_dilation_left",
            "iop_after_dilation_right",

            "dilation_drops_used",
            "dilation_notes",

            # system flag
            "poor_va_flag",
            "poor_va_reason",

            "created_at",
            "updated_at",
        ]

        read_only_fields = [
            "screening_status",
            "originating_organization",
            "originating_organization_name",
            "service_branch",
            "assessment_location_snapshot",
            "source_hospital_name",
            "source_overridden_by",
            "source_overridden_at",
            "poor_va_flag",
            "poor_va_reason",
            "created_at",
            "updated_at",
        ]

    def validate(self, attrs):
        instance = getattr(self, "instance", None)

        diabetes_status = attrs.get("diabetes_status")
        if diabetes_status in {ScreeningEncounter.DiabetesStatus.YES, ScreeningEncounter.DiabetesStatus.NO}:
            is_diabetic = diabetes_status == ScreeningEncounter.DiabetesStatus.YES
            if "is_diabetic" in attrs and attrs["is_diabetic"] != is_diabetic:
                raise serializers.ValidationError({"diabetes_status": "Diabetes fields disagree."})
            attrs["is_diabetic"] = is_diabetic
        elif diabetes_status == ScreeningEncounter.DiabetesStatus.UNKNOWN:
            if "is_diabetic" in attrs:
                raise serializers.ValidationError({"diabetes_status": "Send only the recorded status."})
            if instance and instance.diabetes_status != ScreeningEncounter.DiabetesStatus.UNKNOWN:
                attrs["is_diabetic"] = False
        elif "is_diabetic" in attrs:
            if attrs["is_diabetic"]:
                attrs["diabetes_status"] = ScreeningEncounter.DiabetesStatus.YES
            elif instance is None or instance.is_diabetic:
                attrs["diabetes_status"] = ScreeningEncounter.DiabetesStatus.UNKNOWN

        if instance is not None:
            immutable_fields = {
                "patient",
                "source_type",
                "hospital_referral",
                "originating_organization",
                "workflow_route",
                "payment_responsibility",
                "programme",
                "service_package",
            }
            changed = []

            for field in immutable_fields:
                if field not in attrs:
                    continue

                old_value = getattr(instance, field)
                new_value = attrs[field]
                old_pk = getattr(old_value, "pk", old_value)
                new_pk = getattr(new_value, "pk", new_value)

                if old_pk != new_pk:
                    changed.append(field)

            if changed:
                raise serializers.ValidationError({
                    "detail": (
                        "Encounter source and routing are fixed when the "
                        "assessment is created. Create a new assessment "
                        "episode instead of changing: "
                        + ", ".join(sorted(changed))
                        + "."
                    )
                })

        return attrs

    def create(self, validated_data):
        location_type = validated_data.pop("assessment_location_type", "")
        location_name = (validated_data.pop("assessment_location_name", "") or "").strip()
        location_address = (validated_data.pop("assessment_location_address", "") or "").strip()
        branch = validated_data.get("service_branch")
        if not location_type and branch:
            location_type = "clinic"
        if not location_name and branch:
            location_name = branch.name
            location_address = location_address or branch.address
        if not location_type or not location_name:
            raise serializers.ValidationError({
                "assessment_location_name": "Location type and site/location name are required."
            })
        validated_data["assessment_location_snapshot"] = {
            "location_type": location_type,
            "site_name": location_name,
            "address": location_address,
            "branch_id": branch.pk if branch else None,
            "branch_code": branch.branch_code if branch else "",
            "branch_name": branch.name if branch else "",
        }
        return super().create(validated_data)

    def _normalise_va(self, value):
        return (value or "").strip().lower().replace(" ", "")

    def _is_poor_va(self, value):
        poor_values = {
            "6/12",
            "6/15",
            "6/18",
            "6/24",
            "6/36",
            "6/60",
            "cf",
            "countingfingers",
            "hm",
            "handmovements",
            "pl",
            "npl",
            "nlp",
        }

        return self._normalise_va(value) in poor_values

    def get_poor_va_flag(self, obj):
        return (
            self._is_poor_va(obj.left_corrected_pinhole_va)
            or self._is_poor_va(obj.right_corrected_pinhole_va)
        )

    def get_poor_va_reason(self, obj):
        reasons = []

        if self._is_poor_va(obj.left_corrected_pinhole_va):
            method = obj.left_va_method or "corrected/pinhole"
            reasons.append(f"Left eye {method} VA is {obj.left_corrected_pinhole_va}")

        if self._is_poor_va(obj.right_corrected_pinhole_va):
            method = obj.right_va_method or "corrected/pinhole"
            reasons.append(f"Right eye {method} VA is {obj.right_corrected_pinhole_va}")

        return "; ".join(reasons)

    def get_source_hospital_name(self, obj):
        referral = getattr(obj, "hospital_referral", None)
        hospital = getattr(referral, "source_hospital", None) if referral else None
        return hospital.name if hospital else ""

    def get_originating_organization_name(self, obj):
        organization = getattr(obj, "originating_organization", None)
        return organization.name if organization else ""

    def get_service_package_locked(self, obj):
        try:
            if obj.structured_report.report_status not in {
                "draft", "under_review", "returned_to_clinic", "ops_rejected"
            }:
                return True
        except Exception:
            pass
        try:
            eye_report = obj.eye_health_report
            eye_correction_open = bool(
                eye_report.status == "draft" and eye_report.correction_source_version_id
            )
            if eye_report.versions.exists() and not eye_correction_open:
                return True
        except Exception:
            pass
        try:
            return bool(obj.ocular_assessment.completed_at)
        except Exception:
            return False

    def get_targeted_screening_report_status(self, obj):
        try:
            report = obj.eye_health_report
        except Exception:
            return "not_started"
        if report.status == "finalized":
            return "finalized"
        if report.previewed_at:
            return "previewed"
        return "draft"
