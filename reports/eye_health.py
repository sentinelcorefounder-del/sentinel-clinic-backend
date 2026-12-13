import hashlib
import json
from html import escape
from io import BytesIO

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from pypdf import PdfReader, PdfWriter
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas
from reportlab.platypus import Image, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from encounters.clinical_assets import open_ocular_investigation
from encounters.laterality import eye_display_label, eye_display_order
from encounters.measurements import age_at_assessment, primary_visual_acuity
from organizations.report_branding import resolve_report_branding
from uploads.clinical_assets import open_image_upload
from users.clinical_authority import exact_clinical_authority
from rest_framework.exceptions import PermissionDenied

from .audience_artifacts import read_pdf_artifact, store_pdf_artifacts
from .findings_library import TARGETED_FINDINGS, TARGETED_FINDINGS_VERSION
from .models import EyeHealthScreeningReport, EyeHealthScreeningReportVersion


LIMITATION = (
    "This was a retinal and glaucoma-risk assessment using visual acuity, eye pressure, visual fields and retinal/optic-nerve assessment. "
    "It was not a comprehensive eye examination and did not include refraction, slit-lamp examination or a "
    "complete assessment of the cornea, lens and front of the eye. Cataract, corneal conditions and other eye "
    "disorders may therefore not be detected. These assessment findings do not by themselves confirm or exclude glaucoma. A routine "
    "comprehensive eye examination remains advisable."
)


def limitation_for_tests(tests):
    if all(tests.get(key) for key in ("visual_acuity", "iop", "visual_fields", "fundus")):
        return LIMITATION
    labels = [
        label for key, label in (
            ("visual_acuity", "visual acuity"), ("iop", "eye pressure"),
            ("visual_fields", "visual fields"), ("fundus", "the retina/optic nerve"),
        ) if tests.get(key)
    ]
    performed = ", ".join(labels[:-1]) + (" and " + labels[-1] if len(labels) > 1 else (labels[0] if labels else "limited recorded elements"))
    return (
        f"This was a retinal and glaucoma-risk assessment using {performed}. It was not a complete sight test or comprehensive ophthalmic examination and did not "
        "include refraction, slit-lamp examination or a complete assessment of the cornea, lens and front of the eye. "
        "Cataract, corneal conditions and other eye disorders may therefore not be detected. These assessment findings do "
        "not by themselves confirm or exclude glaucoma. A routine comprehensive eye examination remains advisable."
    )
EDITABLE_FIELDS = (
    "outcome", "selected_advice", "advice", "right_visual_field_result",
    "left_visual_field_result", "right_fundus_result", "left_fundus_result",
    "structured_findings", "clinical_summary",
    "selected_fundus_upload_ids", "selected_visual_field_investigation_ids",
    "selected_ocular_investigation_ids",
)

def normalise_structured_findings(value):
    if value in (None, ""):
        return {}
    if not isinstance(value, dict):
        raise ValidationError("Structured findings must be an object.")
    result = {}
    for key in ("fundus_quality", "iop_interpretation", "visual_acuity_interpretation", "clinical_interpretation"):
        selected = str(value.get(key) or "").strip()
        if selected not in TARGETED_FINDINGS[key]:
            raise ValidationError(f"Invalid structured finding: {key}.")
        result[key] = selected
    for key in ("optic_disc", "retinal_vessels", "retina_macula"):
        selected = value.get(key) or []
        if not isinstance(selected, list) or any(item not in TARGETED_FINDINGS[key] for item in selected):
            raise ValidationError(f"Invalid structured finding: {key}.")
        result[key] = list(dict.fromkeys(selected))
    exclusive_normal = {
        "optic_disc": "no_concerning_feature",
        "retinal_vessels": "no_concerning_feature",
        "retina_macula": "no_visible_abnormality",
    }
    for key, normal_value in exclusive_normal.items():
        if normal_value in result[key] and len(result[key]) > 1:
            raise ValidationError(
                f"The reassuring {key.replace('_', ' ')} selection cannot be combined with another finding."
            )
    for eye in ("right", "left"):
        source = value.get(eye) or {}
        if not isinstance(source, dict):
            raise ValidationError(f"Invalid structured findings for the {eye} eye.")
        eye_result = {}
        for key in ("visual_field_reliability", "visual_field_result", "ght"):
            selected = str(source.get(key) or "").strip()
            if selected not in TARGETED_FINDINGS[key]:
                raise ValidationError(f"Invalid {eye}-eye structured finding: {key}.")
            eye_result[key] = selected
        for key in ("cup_to_disc_ratio", "vfi", "other_machine_values"):
            eye_result[key] = str(source.get(key) or "").strip()[:120]
        result[eye] = eye_result
    for key in ("optic_disc_other", "retinal_vessels_other", "retina_macula_other", "iop_other", "visual_acuity_other", "clinical_other"):
        result[key] = str(value.get(key) or "").strip()[:1000]
    return result


def validate_screening_safety(report, findings):
    if report.outcome != report.Outcome.NO_IMMEDIATE_CONCERN:
        return
    if findings.get("fundus_quality") in {"significantly_limited", "ungradable"}:
        raise ValidationError(
            "A significantly limited or ungradable photograph cannot support the reassuring outcome."
        )
    for eye in ("right", "left"):
        field = findings.get(eye, {})
        if field.get("visual_field_reliability") in {"unreliable", "unable_to_assess"} or field.get("visual_field_result") in {
            "significant_abnormality", "inconclusive",
        }:
            raise ValidationError(
                "An unreliable, unassessable, significantly abnormal or inconclusive visual field cannot support the reassuring outcome."
            )


def generate_suggested_wording(value):
    findings = normalise_structured_findings(value)
    lines = []
    quality = {
        "good": "The retinal photographs were of sufficient quality for the documented assessment.",
        "mildly_limited": "The retinal photographs were mildly limited in quality. No immediate concern was identified within the visible areas, but subtle changes may not be detectable.",
        "significantly_limited": "The retinal photographs were significantly limited in quality, reducing confidence in the assessment. Further examination is advised.",
        "ungradable": "The retinal photographs could not be assessed reliably. Repeat imaging or direct clinical examination is required.",
    }.get(findings.get("fundus_quality"))
    if quality:
        lines.append(quality)
    disc = findings.get("optic_disc", [])
    if "symmetrical_cupping" in disc:
        lines.append("The optic nerves show broadly symmetrical cupping on the available photographs.")
    if "asymmetrical_cupping" in disc:
        lines.append("Optic-disc cupping is asymmetrical between the eyes. Further glaucoma assessment is recommended.")
    if "possible_physiological_cupping" in disc:
        lines.append("The disc appearance may represent physiological cupping; correlation with eye pressure, visual fields and a comprehensive clinical examination is advised.")
    if "rim_thinning_notching" in disc:
        lines.append("Rim thinning or notching was observed on the available optic-disc photograph. Further assessment is recommended.")
    if "disc_haemorrhage" in disc:
        lines.append("An optic-disc haemorrhage was observed. Further clinical assessment is recommended.")
    if "no_concerning_feature" in disc:
        lines.append("No concerning optic-disc feature was identified on the available photographs.")
    if "other" in disc and findings.get("optic_disc_other"):
        lines.append(findings["optic_disc_other"])
    vessel_labels = {"av_nicking": "Arteriovenous nicking was observed.", "vascular_attenuation": "Generalized retinal vascular attenuation was observed.", "no_concerning_feature": "No concerning retinal vascular feature was identified in the photographed areas."}
    lines.extend(vessel_labels[item] for item in findings.get("retinal_vessels", []) if item in vessel_labels)
    if "other" in findings.get("retinal_vessels", []) and findings.get("retinal_vessels_other"):
        lines.append(findings["retinal_vessels_other"])
    retina_labels = {"no_visible_abnormality": "No visible retinal or macular abnormality was identified within the photographed area.", "retinal_haemorrhage": "A retinal haemorrhage was observed.", "retinal_exudate": "Retinal exudate was observed.", "cotton_wool_spot": "A cotton-wool spot was observed.", "macular_concern": "A macular concern was observed and further assessment is recommended."}
    lines.extend(retina_labels[item] for item in findings.get("retina_macula", []) if item in retina_labels)
    if "other" in findings.get("retina_macula", []) and findings.get("retina_macula_other"):
        lines.append(findings["retina_macula_other"])
    for eye, label in (("right", "right"), ("left", "left")):
        vf = findings.get(eye, {})
        reliability, result, ght = vf.get("visual_field_reliability"), vf.get("visual_field_result"), vf.get("ght")
        if reliability in {"unreliable", "reduced_reliability"}:
            lines.append(f"The {label} visual-field result had {reliability.replace('_', ' ')} and should not be used alone to draw a clinical conclusion. Repeat testing is recommended.")
        elif result == "localized_reduction":
            lines.append(f"A localized reduction was recorded in the {label} visual field. Further assessment is recommended to determine its significance.")
        elif result in {"generalized_reduction", "significant_abnormality"}:
            lines.append(f"The {label} visual-field result showed {result.replace('_', ' ')}. Further assessment is recommended.")
        elif result == "inconclusive":
            lines.append(f"The {label} visual-field result was inconclusive. Repeat testing is recommended.")
        elif result in {"within_expected_limits", "essentially_full"}:
            suffix = " Repeat testing is advised to confirm reproducibility." if ght == "borderline" else ""
            lines.append(f"The {label} visual field was {result.replace('_', ' ')} on this assessment.{suffix}")
    iop = {
        "within_expected_range": "The recorded eye pressures were within the expected range at the time of assessment. A single pressure measurement does not exclude glaucoma.",
        "raised": "The recorded eye pressure was raised in one or both eyes. Further clinical assessment is recommended.",
        "asymmetrical": "A difference in pressure was recorded between the eyes. This should be interpreted alongside optic-disc appearance, visual fields and a comprehensive examination.",
        "unavailable": "Eye-pressure measurements were unavailable for this assessment.",
    }.get(findings.get("iop_interpretation"))
    if iop:
        lines.append(iop)
    elif findings.get("iop_interpretation") == "other" and findings.get("iop_other"):
        lines.append(findings["iop_other"])
    va = {
        "within_expected_range": "Visual acuity was within the expected range for the recorded correction.",
        "reduced_right": "Reduced visual acuity was recorded in the right eye.", "reduced_left": "Reduced visual acuity was recorded in the left eye.",
        "reduced_both": "Reduced visual acuity was recorded in both eyes.", "asymmetrical": "Visual acuity was asymmetrical between the eyes.",
        "unable_to_assess": "Visual acuity could not be assessed reliably.",
    }.get(findings.get("visual_acuity_interpretation"))
    if va:
        lines.append(va)
    elif findings.get("visual_acuity_interpretation") == "other" and findings.get("visual_acuity_other"):
        lines.append(findings["visual_acuity_other"])
    interpretation = {
        "no_immediate_concern": "No immediate concern was identified within the areas assessed.",
        "possible_physiological_cupping": "Possible physiological optic-disc cupping was identified; correlation with a comprehensive examination is advised.",
        "glaucoma_risk_features": "Glaucoma-risk features were identified. This assessment does not by itself confirm glaucoma, and further assessment is recommended.",
        "further_assessment": "Further assessment is recommended.", "urgent_ophthalmology": "Urgent ophthalmology assessment is recommended.",
        "inconclusive_repeat": "The assessment result was inconclusive and repeat testing is required.",
    }.get(findings.get("clinical_interpretation"))
    if interpretation:
        lines.append(interpretation)
    elif findings.get("clinical_interpretation") == "other" and findings.get("clinical_other"):
        lines.append(findings["clinical_other"])
    return "\n\n".join(lines)


def require_eye_health_authority(user, encounter):
    authority = exact_clinical_authority(user)
    if not authority:
        raise PermissionDenied("Exact optometrist or qualified reviewer authority is required.")
    clinic = encounter.patient.assigned_clinic
    user_clinic = getattr(getattr(user, "organization_link", None), "organization", None)
    if not clinic or not user_clinic or user_clinic.pk != clinic.pk:
        raise PermissionDenied("The clinician is outside the performing clinic.")
    branch = encounter.service_branch or encounter.patient.assigned_branch
    if not branch or not user.branch_access.filter(branch__organization=clinic).filter(
        Q(branch=branch) | Q(has_all_branch_access=True)
    ).exists():
        raise PermissionDenied("The clinician does not have access to the encounter branch.")
    return authority, clinic, branch


def professional_snapshot(user, authority):
    profile = getattr(user, "clinical_professional_profile", None)
    if not profile or not profile.is_verified:
        raise ValidationError("A verified clinical professional profile is required for sign-off.")
    values = {
        "user_id": user.pk,
        "display_name": profile.display_name.strip(),
        "professional_role": profile.professional_role.strip(),
        "registration_number": profile.registration_number.strip(),
        "registration_body": profile.registration_body.strip(),
        "qualifications": profile.qualifications.strip(),
        "signature_name": (profile.signature_name or profile.display_name).strip(),
        "authority_used": authority,
    }
    if not all(values[key] for key in ("display_name", "professional_role", "registration_number")):
        raise ValidationError("The verified professional profile is incomplete.")
    return values


def _attachment_manifest(report):
    encounter = report.encounter
    fundus_ids = list(report.selected_fundus_upload_ids or [])
    legacy_visual_field_ids = list(report.selected_visual_field_investigation_ids or [])
    selected_investigation_ids = list(report.selected_ocular_investigation_ids or [])
    investigation_ids = list(dict.fromkeys(legacy_visual_field_ids + selected_investigation_ids))
    if len(fundus_ids) > 2:
        raise ValidationError("Select no more than one fundus image per eye.")
    if len(investigation_ids) > 12:
        raise ValidationError("Select no more than twelve supporting investigation attachments.")
    fundus = {item.pk: item for item in encounter.image_uploads.filter(pk__in=fundus_ids)}
    if len(fundus) != len(set(fundus_ids)):
        raise ValidationError("Every selected fundus image must belong to this encounter.")
    selected_lateralities = [fundus[item_id].eye_laterality for item_id in fundus_ids]
    if len(selected_lateralities) != len(set(selected_lateralities)):
        raise ValidationError("Select no more than one fundus image for each eye.")
    investigations = {
        item.pk: item for item in encounter.ocular_investigations.filter(
            pk__in=investigation_ids, investigation_type__in=["visual_field", "oct", "other"]
        )
    }
    if len(investigations) != len(set(investigation_ids)):
        raise ValidationError("Every selected investigation must belong to this encounter and be eligible for this assessment report.")
    manifest = []
    for item_id in sorted(fundus_ids, key=lambda item_id: eye_display_order(fundus[item_id].eye_laterality)):
        item = fundus[item_id]
        with open_image_upload(item, "rb") as source:
            fundus_checksum = hashlib.sha256(source.read()).hexdigest()
        if item.content_sha256 and item.content_sha256 != fundus_checksum:
            raise ValidationError("A selected fundus image failed its integrity check.")
        manifest.append({
            "kind": "fundus", "id": item.pk, "laterality": item.eye_laterality,
            "checksum_sha256": fundus_checksum,
        })
    total_pdf_pages = 0
    for item_id in sorted(investigation_ids, key=lambda item_id: eye_display_order(investigations[item_id].laterality)):
        item = investigations[item_id]
        with open_ocular_investigation(item, "rb") as source:
            content = source.read()
        if not content:
            raise ValidationError(f"Selected investigation {item.investigation_id} is empty.")
        page_count = 0
        is_pdf = content.startswith(b"%PDF-")
        if is_pdf:
            try:
                reader = PdfReader(BytesIO(content), strict=True)
                page_count = len(reader.pages)
                if page_count < 1:
                    raise ValueError("empty PDF")
            except Exception as exc:
                raise ValidationError(
                    f"Selected investigation {item.investigation_id} is unreadable."
                ) from exc
            total_pdf_pages += page_count
            if total_pdf_pages > 100:
                raise ValidationError("Selected investigation attachments exceed the 100-page report limit.")
        content_checksum = hashlib.sha256(content).hexdigest()
        if item.content_sha256 and item.content_sha256 != content_checksum:
            raise ValidationError(
                f"Selected investigation {item.investigation_id} failed its integrity check."
            )
        # Preserve the legacy visual-field manifest kind for reports that still use
        # selected_visual_field_investigation_ids. New portfolio-aware selections
        # use the generic investigation kind. This keeps existing immutable-version
        # and compatibility expectations intact while supporting OCT/other assets.
        manifest_kind = (
            "visual_field_pdf"
            if item_id in legacy_visual_field_ids and item.investigation_type == "visual_field"
            else "investigation"
        )
        manifest.append({
            "kind": manifest_kind, "id": item.pk, "laterality": item.laterality,
            "investigation_type": item.investigation_type,
            "checksum_sha256": content_checksum,
            "page_count": page_count,
            "is_pdf": is_pdf,
        })
    return manifest, fundus, investigations


def screening_snapshot(report, clinician):
    encounter = report.encounter
    patient = encounter.patient
    master_patient = patient.master_patient
    right_va, right_va_method = primary_visual_acuity(encounter, "right")
    left_va, left_va_method = primary_visual_acuity(encounter, "left")
    manifest, _fundus, _investigations = _attachment_manifest(report)
    location = encounter.assessment_location_snapshot or {}
    structured_findings = normalise_structured_findings(report.structured_findings)
    validate_screening_safety(report, structured_findings)
    tests = {
        "visual_acuity": bool(
            encounter.right_corrected_pinhole_va or encounter.right_unaided_va or encounter.visual_acuity_right
            or encounter.left_corrected_pinhole_va or encounter.left_unaided_va or encounter.visual_acuity_left
        ),
        "iop": bool(encounter.iop_before_dilation_left or encounter.iop_before_dilation_right or encounter.iop_after_dilation_left or encounter.iop_after_dilation_right),
        "visual_fields": bool(report.right_visual_field_result or report.left_visual_field_result or report.selected_visual_field_investigation_ids or any(
            item.investigation_type == "visual_field" for item in report.encounter.ocular_investigations.filter(pk__in=(report.selected_ocular_investigation_ids or []))
        )),
        "fundus": bool(report.right_fundus_result or report.left_fundus_result or report.selected_fundus_upload_ids),
    }
    snapshot = {
        "schema_version": 3,
        "findings_library_version": TARGETED_FINDINGS_VERSION,
        "service_package": encounter.service_package,
        "encounter_reference": encounter.encounter_id,
        "assessment_date": encounter.encounter_date.isoformat(),
        "patient_identity": {
            "name": f"{patient.first_name} {patient.last_name}".strip(),
            "reference": master_patient.sentinel_patient_id if master_patient else patient.patient_id,
            "age_at_assessment": age_at_assessment(patient.date_of_birth, encounter.encounter_date),
        },
        "assessment_location": location,
        "tests": tests,
        "right": {
            "visual_acuity": right_va,
            "visual_acuity_method": right_va_method,
            "iop": encounter.iop_before_dilation_right or encounter.iop_after_dilation_right,
            "visual_field": report.right_visual_field_result,
            "fundus": report.right_fundus_result,
        },
        "left": {
            "visual_acuity": left_va,
            "visual_acuity_method": left_va_method,
            "iop": encounter.iop_before_dilation_left or encounter.iop_after_dilation_left,
            "visual_field": report.left_visual_field_result,
            "fundus": report.left_fundus_result,
        },
        "outcome": report.outcome,
        "outcome_display": report.get_outcome_display() if report.outcome else "",
        "selected_advice": list(report.selected_advice or []),
        "advice": report.advice,
        "structured_findings": structured_findings,
        "generated_suggestion": report.generated_suggestion,
        "clinical_summary": report.clinical_summary,
        "limitation": limitation_for_tests(tests),
        "clinician": clinician,
        "signed_at": report.signed_at.isoformat() if report.signed_at else "",
        "attachments": manifest,
    }
    encoded = json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode()
    return snapshot, hashlib.sha256(encoded).hexdigest(), manifest


def _display(value):
    return escape(str(value or "Not recorded")).replace("\n", "<br/>")


def _branding(encounter):
    clinic = encounter.patient.assigned_clinic
    branding = resolve_report_branding(encounter, clinic=clinic)
    primary = branding.primary_organization
    footer = str(getattr(primary, "report_footer_note", "") or "").strip()
    return branding, primary, footer


def build_screening_pdf(report, snapshot, audience="patient"):
    if audience not in {"patient", "clinician"}:
        raise ValidationError("Report audience must be patient or clinician.")
    output = BytesIO()
    doc = SimpleDocTemplate(output, pagesize=A4, rightMargin=18*mm, leftMargin=18*mm, topMargin=15*mm, bottomMargin=15*mm)
    styles = getSampleStyleSheet()
    title = ParagraphStyle("EyeTitle", parent=styles["Title"], alignment=TA_CENTER, textColor=colors.HexColor("#12395b"), fontSize=16.5, leading=20)
    small = ParagraphStyle("Small", parent=styles["BodyText"], fontSize=8.5, leading=11)
    branding, primary, footer = _branding(report.encounter)
    patient = report.encounter.patient
    location = snapshot.get("assessment_location") or {}
    location_text = " · ".join(value for value in (location.get("site_name"), location.get("address")) if value) or "Not recorded"
    tests = [name.replace("_", " ").title() for name, included in snapshot["tests"].items() if included]
    buffers = []

    def brand_cell(brand):
        logo = getattr(brand.organization, "logo", None)
        source = logo or brand.logo_path
        try:
            if logo:
                logo.open("rb")
                buffer = BytesIO(logo.read())
                logo.close()
                buffers.append(buffer)
                source = buffer
            if source:
                return Image(source, width=32 * mm, height=16 * mm, kind="proportional")
        except Exception:
            pass
        return Paragraph(f"<b>{_display(brand.name)}</b>", styles["Heading2"])

    brand_cells = [brand_cell(brand) for brand in branding.brands]
    address = str(getattr(primary, "address", "") or "").strip()
    phone = str(getattr(primary, "phone", "") or "").strip()
    email = str(getattr(primary, "contact_email", "") or "").strip()
    contact_lines = [value for value in (address, phone, email) if value]
    contact_html = "".join(f"<br/><font size='7.5'>{_display(value)}</font>" for value in contact_lines)
    header = Table([[
        *brand_cells,
        Paragraph(
            f"<b>{_display(getattr(primary, 'name', ''))}</b>{contact_html}",
            small,
        ),
    ]], colWidths=[88 * mm / max(len(brand_cells), 1)] * len(brand_cells) + [84 * mm])
    header.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ("LEFTPADDING", (-1, 0), (-1, 0), 5),
        ("RIGHTPADDING", (-1, 0), (-1, 0), 0),
    ]))
    # Use Paragraph flowables for result cells so long findings wrap inside their
    # own column instead of overflowing into the neighbouring eye column.
    result_cell = ParagraphStyle(
        "ResultCell",
        parent=small,
        fontSize=8.2,
        leading=10.2,
        spaceAfter=0,
        spaceBefore=0,
    )
    patient_identity = snapshot.get("patient_identity")
    result_rows = [["Test", eye_display_label("right"), eye_display_label("left")]]
    for key, label in (
        ("visual_acuity", "Visual acuity"),
        ("iop", "Eye pressure (intraocular pressure)"),
        ("visual_fields", "Visual fields"),
        ("fundus", "Fundus assessment"),
    ):
        if snapshot["tests"].get(key):
            value_key = "visual_field" if key == "visual_fields" else key
            eye_values = []
            for eye in ("right", "left"):
                value = snapshot[eye].get(value_key)
                method = snapshot[eye].get("visual_acuity_method") if value_key == "visual_acuity" else None
                eye_values.append(f"{value} ({method})" if value and method else value)
            result_rows.append([
                Paragraph(_display(label), result_cell),
                *(Paragraph(_display(value), result_cell) for value in eye_values),
            ])
    patient_name = patient_identity["name"] if patient_identity else f"{patient.first_name} {patient.last_name}".strip()
    patient_reference = patient_identity["reference"] if patient_identity else patient.patient_id
    if patient_identity and patient_identity["age_at_assessment"] is not None:
        patient_name = f"{patient_name} (age at assessment: {patient_identity['age_at_assessment']})"
    includes_diabetic = report.encounter.includes_diabetic_screening
    report_title = (
        "Diabetic Retinal and Glaucoma-Risk Assessment Report"
        if includes_diabetic
        else "Retinal and Glaucoma-Risk Assessment Report"
    )
    retinal_heading = "Diabetic Retinal Assessment" if includes_diabetic else "Retinal Assessment"
    story = [
        header,
        Paragraph(
            report_title + (" — Clinician Report" if audience == "clinician" else ""),
            title,
        ), Spacer(1, 5*mm),
        Table([
            ["Patient", Paragraph(_display(patient_name), small), "Reference", Paragraph(_display(patient_reference), small)],
            ["Assessment", Paragraph(_display(report.encounter.encounter_id), small), "Date", Paragraph(_display(snapshot["assessment_date"]), small)],
            ["Assessment location", Paragraph(_display(location_text), small), "Tests included", Paragraph(_display(", ".join(tests)), small)],
        ], colWidths=[30*mm, 62*mm, 28*mm, 54*mm], style=TableStyle([
            ("GRID", (0,0), (-1,-1), .4, colors.HexColor("#b8c6d1")),
            ("BACKGROUND", (0,0), (0,-1), colors.HexColor("#eef4f8")),
            ("BACKGROUND", (2,0), (2,-1), colors.HexColor("#eef4f8")),
            ("VALIGN", (0,0), (-1,-1), "TOP"), ("FONTSIZE", (0,0), (-1,-1), 8),
        ])), Spacer(1, 5*mm),
        Paragraph("Tests performed and measured results", styles["Heading2"]),
        Table(result_rows, colWidths=[42*mm, 64*mm, 64*mm], style=TableStyle([
            ("GRID", (0,0), (-1,-1), .4, colors.HexColor("#b8c6d1")),
            ("BACKGROUND", (0,0), (-1,0), colors.HexColor("#12395b")),
            ("TEXTCOLOR", (0,0), (-1,0), colors.white),
            ("VALIGN", (0,0), (-1,-1), "TOP"),
            ("FONTSIZE", (0,0), (-1,0), 8.5),
            ("LEFTPADDING", (0,0), (-1,-1), 4),
            ("RIGHTPADDING", (0,0), (-1,-1), 4),
            ("TOPPADDING", (0,1), (-1,-1), 4),
            ("BOTTOMPADDING", (0,1), (-1,-1), 4),
        ])), Spacer(1, 4*mm),
        Paragraph("Assessment summary", styles["Heading2"]),
        Paragraph(_display(snapshot["clinical_summary"]), styles["BodyText"]),
    ]
    findings = snapshot.get("structured_findings") or {}
    retinal_parts = []
    quality_text = {
        "good": "Retinal photographs were of sufficient quality for assessment.",
        "mildly_limited": "Retinal photographs were mildly limited in quality.",
        "significantly_limited": "Retinal photographs were significantly limited in quality.",
        "ungradable": "Retinal photographs were not reliably gradable.",
    }.get(findings.get("fundus_quality"))
    if quality_text:
        retinal_parts.append(quality_text)
    retinal_labels = {
        "no_concerning_feature": "No concerning retinal vascular feature was identified.",
        "av_nicking": "Arteriovenous nicking was observed.",
        "vascular_attenuation": "Generalized retinal vascular attenuation was observed.",
        "no_visible_abnormality": "No visible retinal or macular abnormality was identified within the photographed area.",
        "retinal_haemorrhage": "A retinal haemorrhage was observed.",
        "retinal_exudate": "Retinal exudate was observed.",
        "cotton_wool_spot": "A cotton-wool spot was observed.",
        "macular_concern": "A macular concern was observed and further assessment is recommended.",
    }
    for key in findings.get("retinal_vessels", []) + findings.get("retina_macula", []):
        if key in retinal_labels:
            retinal_parts.append(retinal_labels[key])
    for key in ("retinal_vessels_other", "retina_macula_other"):
        if findings.get(key):
            retinal_parts.append(str(findings[key]))

    glaucoma_parts = []
    disc_labels = {
        "no_concerning_feature": "No concerning optic-disc feature was identified on the available photographs.",
        "symmetrical_cupping": "The optic nerves show broadly symmetrical cupping.",
        "asymmetrical_cupping": "Optic-disc cupping is asymmetrical between the eyes.",
        "possible_physiological_cupping": "The disc appearance may represent physiological cupping.",
        "rim_thinning_notching": "Rim thinning or notching was observed.",
        "disc_haemorrhage": "An optic-disc haemorrhage was observed.",
    }
    for key in findings.get("optic_disc", []):
        if key in disc_labels:
            glaucoma_parts.append(disc_labels[key])
    if findings.get("optic_disc_other"):
        glaucoma_parts.append(str(findings["optic_disc_other"]))
    for eye, eye_label in (("right", "Right"), ("left", "Left")):
        field = findings.get(eye) or {}
        result = str(field.get("visual_field_result") or "").replace("_", " ")
        reliability = str(field.get("visual_field_reliability") or "").replace("_", " ")
        if result and result != "not performed":
            glaucoma_parts.append(f"{eye_label} visual field: {result}" + (f" ({reliability})" if reliability else "") + ".")
    iop_text = {
        "within_expected_range": "Recorded intraocular pressures were within the expected range.",
        "raised": "Raised intraocular pressure was recorded in one or both eyes.",
        "asymmetrical": "An asymmetry in intraocular pressure was recorded.",
        "unavailable": "Intraocular-pressure measurements were unavailable.",
    }.get(findings.get("iop_interpretation"))
    if iop_text:
        glaucoma_parts.append(iop_text)
    elif findings.get("iop_other"):
        glaucoma_parts.append(str(findings["iop_other"]))

    if audience == "patient":
        story.extend([
            Paragraph(retinal_heading, styles["Heading2"]),
            Paragraph(_display(" ".join(retinal_parts) or "No separate retinal finding was recorded beyond the assessment summary."), styles["BodyText"]),
            Paragraph("Glaucoma-Risk Assessment", styles["Heading2"]),
            Paragraph(_display(" ".join(glaucoma_parts) or "No separate glaucoma-risk finding was recorded beyond the assessment summary."), styles["BodyText"]),
            Paragraph("What this means", styles["Heading2"]),
            Paragraph(_display(snapshot["outcome_display"]), styles["BodyText"]),
            Paragraph("What happens next", styles["Heading2"]),
            Paragraph(_display(snapshot["advice"]), styles["BodyText"]),
        ])
    else:
        story.extend([
            Paragraph(retinal_heading, styles["Heading2"]),
            Paragraph(_display(" ".join(retinal_parts) or "No separate retinal finding was recorded beyond the assessment summary."), styles["BodyText"]),
            Paragraph("Glaucoma-Risk Assessment", styles["Heading2"]),
            Paragraph(_display(" ".join(glaucoma_parts) or "No separate glaucoma-risk finding was recorded beyond the assessment summary."), styles["BodyText"]),
            Paragraph("Overall Clinical Impression", styles["Heading2"]),
            Paragraph(_display(snapshot["outcome_display"]), styles["BodyText"]),
            Paragraph("Recommended Next Steps", styles["Heading2"]),
            Paragraph(_display(snapshot["advice"]), styles["BodyText"]),
        ])
    if audience == "clinician":
        detail_rows = [["Clinical detail", eye_display_label("right"), eye_display_label("left")]]
        right, left = findings.get("right") or {}, findings.get("left") or {}
        for key, label in (
            ("visual_field_reliability", "Visual-field reliability"),
            ("visual_field_result", "Observed visual-field result"),
            ("ght", "Glaucoma hemifield test"),
            ("vfi", "Visual field index"),
            ("cup_to_disc_ratio", "Cup-to-disc ratio"),
            ("other_machine_values", "Other field measurements"),
        ):
            detail_rows.append([label, _display(right.get(key)), _display(left.get(key))])
        shared = [
            ("Fundus image quality", findings.get("fundus_quality")),
            ("Optic-disc findings", ", ".join(findings.get("optic_disc") or [])),
            ("Retinal vessels", ", ".join(findings.get("retinal_vessels") or [])),
            ("Retina and macula", ", ".join(findings.get("retina_macula") or [])),
            ("IOP interpretation", findings.get("iop_interpretation")),
            ("Visual-acuity interpretation", findings.get("visual_acuity_interpretation")),
        ]
        story.extend([
            Paragraph("Detailed clinical findings", styles["Heading2"]),
            Table(detail_rows, colWidths=[58*mm, 56*mm, 56*mm], style=TableStyle([
                ("GRID", (0,0), (-1,-1), .4, colors.HexColor("#b8c6d1")),
                ("BACKGROUND", (0,0), (-1,0), colors.HexColor("#12395b")),
                ("TEXTCOLOR", (0,0), (-1,0), colors.white),
                ("VALIGN", (0,0), (-1,-1), "TOP"), ("FONTSIZE", (0,0), (-1,-1), 8),
            ])), Spacer(1, 3*mm),
            Table([[label, _display(value)] for label, value in shared], colWidths=[58*mm, 112*mm], style=TableStyle([
                ("GRID", (0,0), (-1,-1), .4, colors.HexColor("#b8c6d1")),
                ("BACKGROUND", (0,0), (0,-1), colors.HexColor("#eef4f8")),
                ("VALIGN", (0,0), (-1,-1), "TOP"), ("FONTSIZE", (0,0), (-1,-1), 8),
            ])), Spacer(1, 3*mm),
        ])
    clinician = snapshot.get("clinician") or {}
    clinician_name = clinician.get("signature_name") or clinician.get("display_name") or "Not recorded"
    qualifications = str(clinician.get("qualifications") or "").strip()
    professional_role = str(clinician.get("professional_role") or "").strip()
    registration_body = str(clinician.get("registration_body") or "").strip()
    registration_number = str(clinician.get("registration_number") or "").strip()
    if registration_body and registration_number:
        if registration_number.lower().startswith(registration_body.lower()):
            registration_display = registration_number
        else:
            registration_display = f"{registration_body} / {registration_number}"
    else:
        registration_display = registration_number or registration_body or "Not recorded"
    signed_at = snapshot.get("signed_at") or (report.signed_at.isoformat() if report.signed_at else "")
    signature_lines = [
        Paragraph(f"<b>{_display(clinician_name)}</b>", styles["BodyText"]),
    ]
    if qualifications:
        signature_lines.append(Paragraph(_display(qualifications), small))
    if professional_role:
        signature_lines.append(Paragraph(_display(professional_role), small))
    signature_lines.append(Paragraph(_display(f"Registration: {registration_display}"), small))
    if signed_at:
        signature_lines.append(Paragraph(_display(f"Electronically signed: {signed_at}"), small))
    else:
        signature_lines.append(Paragraph("Electronic signature: Pending finalization", small))

    signoff_box = Table([[signature_lines]], colWidths=[170*mm])
    signoff_box.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#eef4f8")),
        ("BOX", (0, 0), (-1, -1), 0.6, colors.HexColor("#b8c6d1")),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
        ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ("TOPPADDING", (0, 0), (-1, -1), 7),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
    ]))

    story.extend([
        Paragraph("Assessment scope and limitations", styles["Heading2"]),
        Paragraph(_display(snapshot["limitation"]), small), Spacer(1, 4*mm),
        Paragraph("Clinical sign-off", styles["Heading2"]),
        signoff_box,
    ])
    if footer:
        story.extend([Spacer(1, 4*mm), Paragraph(_display(footer), small)])
    doc.build(story)
    return output.getvalue()


def _fundus_page(report, fundus, ids=None):
    ids = list(report.selected_fundus_upload_ids or []) if ids is None else list(ids)
    if not ids:
        return b""
    output = BytesIO()
    doc = SimpleDocTemplate(output, pagesize=A4, rightMargin=18*mm, leftMargin=18*mm, topMargin=15*mm, bottomMargin=15*mm)
    styles = getSampleStyleSheet()
    story = [Paragraph("Clinician-selected fundus images", styles["Heading1"]), Spacer(1, 3*mm)]
    buffers = []
    for item_id in ids:
        item = fundus[item_id]
        with open_image_upload(item, "rb") as source:
            buffer = BytesIO(source.read())
        buffers.append(buffer)
        story.extend([
            Paragraph(eye_display_label(item.eye_laterality, item.get_eye_laterality_display()), styles["Heading2"]),
            Image(buffer, width=165*mm, height=82*mm, kind="proportional"), Spacer(1, 3*mm),
        ])
    doc.build(story)
    return output.getvalue()


def _draft_overlay(page):
    packet = BytesIO()
    overlay = canvas.Canvas(packet, pagesize=(float(page.mediabox.width), float(page.mediabox.height)))
    overlay.saveState()
    try:
        overlay.setFillAlpha(0.17)
    except Exception:
        pass
    overlay.setFillColor(colors.HexColor("#6b7280"))
    overlay.setFont("Helvetica-Bold", 32)
    overlay.translate(float(page.mediabox.width) / 2, float(page.mediabox.height) / 2)
    overlay.rotate(35)
    overlay.drawCentredString(0, 0, "DRAFT — NOT FOR DISTRIBUTION")
    overlay.restoreState()
    overlay.save()
    packet.seek(0)
    page.merge_page(PdfReader(packet).pages[0])


def _version_assets(report, manifest):
    fundus_ids = [item["id"] for item in manifest if item.get("kind") == "fundus"]
    investigation_ids = [item["id"] for item in manifest if item.get("kind") in {"visual_field_pdf", "investigation"}]
    fundus = {item.pk: item for item in report.encounter.image_uploads.filter(pk__in=fundus_ids)}
    investigations = {
        item.pk: item for item in report.encounter.ocular_investigations.filter(pk__in=investigation_ids)
    }
    if len(fundus) != len(fundus_ids) or len(investigations) != len(investigation_ids):
        raise ValidationError("A versioned report attachment is no longer available.")
    for entry in manifest:
        item = fundus.get(entry.get("id")) if entry.get("kind") == "fundus" else investigations.get(entry.get("id"))
        opener = open_image_upload if entry.get("kind") == "fundus" else open_ocular_investigation
        with opener(item, "rb") as source:
            if hashlib.sha256(source.read()).hexdigest() != entry.get("checksum_sha256"):
                raise ValidationError("A versioned report attachment failed its integrity check.")
    return fundus_ids, investigation_ids, fundus, investigations


def _investigation_image_page(item, content):
    try:
        output = BytesIO()
        doc = SimpleDocTemplate(
            output,
            pagesize=A4,
            rightMargin=18*mm,
            leftMargin=18*mm,
            topMargin=15*mm,
            bottomMargin=15*mm,
        )
        styles = getSampleStyleSheet()
        image_buffer = BytesIO(content)
        story = [
            Paragraph(
                f"{item.get_investigation_type_display()} — {eye_display_label(item.laterality, item.get_laterality_display())}",
                styles["Heading1"],
            ),
            Spacer(1, 4*mm),
            Image(image_buffer, width=165*mm, height=220*mm, kind="proportional"),
        ]
        doc.build(story)
        return output.getvalue()
    except Exception as exc:
        raise ValidationError(
            "A selected ocular investigation is not a valid PDF or supported image."
        ) from exc


def _investigation_attachment_pdf(item, attachment):
    if attachment.startswith(b"%PDF-"):
        try:
            # Parse strictly here so malformed PDFs are rejected as a controlled
            # validation error before they reach the report merge path.
            PdfReader(BytesIO(attachment), strict=True)
        except Exception as exc:
            raise ValidationError("A selected ocular investigation PDF is invalid.") from exc
        return attachment
    return _investigation_image_page(item, attachment)


def build_complete_pdf(report, snapshot, audience="patient", draft=False, manifest=None):
    if manifest is None:
        manifest, fundus, investigations = _attachment_manifest(report)
        fundus_ids = [item["id"] for item in manifest if item["kind"] == "fundus"]
        investigation_ids = [
            item["id"] for item in manifest
            if item.get("kind") in {"visual_field_pdf", "investigation"}
        ]
    else:
        manifest = list(manifest)
        fundus_ids, investigation_ids, fundus, investigations = _version_assets(report, manifest)
    writer = PdfWriter()
    for page in PdfReader(BytesIO(build_screening_pdf(report, snapshot, audience=audience))).pages:
        if draft:
            _draft_overlay(page)
        writer.add_page(page)
    fundus_pdf = _fundus_page(report, fundus, fundus_ids)
    if fundus_pdf:
        for page in PdfReader(BytesIO(fundus_pdf)).pages:
            if draft:
                _draft_overlay(page)
            writer.add_page(page)
    for item_id in investigation_ids:
        item = investigations[item_id]
        with open_ocular_investigation(item, "rb") as source:
            attachment = source.read()
        attachment_pdf = _investigation_attachment_pdf(item, attachment)
        for page in PdfReader(BytesIO(attachment_pdf), strict=True).pages:
            if draft:
                _draft_overlay(page)
            writer.add_page(page)
    output = BytesIO()
    writer.write(output)
    return output.getvalue(), manifest


def issued_screening_pdf(version, audience):
    artifact = version.audience_artifacts.get(audience)
    if artifact:
        return read_pdf_artifact(artifact)
    if audience == "patient" and version.pdf_object_key and version.pdf_checksum_sha256:
        return read_pdf_artifact({"key": version.pdf_object_key, "sha256": version.pdf_checksum_sha256})
    raise ValidationError("This signed version has no stored PDF for the selected audience.")


@transaction.atomic
def finalize_screening_report(report, *, user, expected_version, signoff_confirmed, assistance=None):
    report = EyeHealthScreeningReport.objects.select_for_update(of=("self",)).select_related(
        "encounter__patient__assigned_clinic", "encounter__service_branch"
    ).get(pk=report.pk)
    if assistance:
        grant, authority = assistance
        clinic, branch = grant.branch.organization, grant.branch
    else:
        authority, clinic, branch = require_eye_health_authority(user, report.encounter)
    amendment_draft = bool(report.amendment_request_id and not report.amendment_candidate_id)
    if report.status == report.Status.FINALIZED and not amendment_draft:
        if report.amendment_candidate_id:
            return report.amendment_candidate
        return report.finalized_version
    if report.lock_version != expected_version:
        raise ValidationError("This assessment report changed after it was loaded.")
    if not signoff_confirmed:
        raise ValidationError("Explicit clinician sign-off confirmation is required.")
    if not report.outcome or not report.advice.strip() or not report.clinical_summary.strip():
        raise ValidationError("A clinician-confirmed summary, outcome and final advice are required.")
    clinician = professional_snapshot(user, authority)
    clinician.update({"clinic_id": clinic.pk, "clinic_name": clinic.name, "branch_id": branch.pk, "branch_name": branch.name})
    if assistance:
        clinician["assisted_grant_id"] = grant.pk
    snapshot, checksum, manifest = screening_snapshot(report, clinician)
    if not report.preview_checksum or report.preview_checksum != checksum:
        raise ValidationError("Preview the current assessment report before finalization.")
    # Freeze the electronic-signature timestamp into the immutable clinical snapshot.
    # Preview validation still checks the clinician-reviewed draft content; the final
    # immutable version adds only the signing timestamp.
    now = timezone.now()
    snapshot = dict(snapshot)
    snapshot["signed_at"] = now.isoformat()
    if amendment_draft:
        issued = report.finalized_version.clinical_snapshot
        if all(issued.get(field) == value for field, value in snapshot.items() if field not in {"signed_at", "clinician"}):
            raise ValidationError("Save a clinical correction before signing an amendment.")
        snapshot.update(source_version_id=report.finalized_version_id, amendment_request_id=report.amendment_request_id)
    checksum = hashlib.sha256(
        json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    version_number = report.versions.count() + 1
    documents = {
        audience: build_complete_pdf(report, snapshot, audience=audience, manifest=manifest)[0]
        for audience in ("patient", "clinician")
    }
    path = f"clinical-documents/eye-health-reports/encounter-{report.encounter_id}/v{version_number}"
    artifacts = store_pdf_artifacts(path, documents)
    patient_pdf = artifacts["patient"]
    version = EyeHealthScreeningReportVersion.objects.create(
        report=report, version_number=version_number,
        clinical_snapshot=snapshot, checksum_sha256=checksum,
        clinician_snapshot=clinician, attachment_manifest=manifest, editor=user,
        purpose="correction" if amendment_draft or report.correction_source_version_id else "initial",
        correction_note=report.amendment_request.metadata["reason"] if amendment_draft else report.correction_reason,
        source_version=report.finalized_version if amendment_draft else report.correction_source_version,
        audience_artifacts=artifacts, pdf_object_key=patient_pdf["key"],
        pdf_checksum_sha256=patient_pdf["sha256"], pdf_size=patient_pdf["size"],
    )
    if amendment_draft:
        report.amendment_candidate = version
        report.lock_version += 1
        report.preview_checksum = ""
        report.previewed_at = None
        report.save(update_fields=["amendment_candidate", "lock_version", "preview_checksum", "previewed_at", "updated_at"])
        return version
    requires_ops = bool(report.encounter.hospital_referral_id)
    report.status = report.Status.FINALIZED
    report.finalized_version = version
    report.signed_by = user
    report.signed_at = now
    report.correction_reason = ""
    report.correction_source_version = None
    if requires_ops:
        report.review_status = report.ReviewStatus.AWAITING_OPS
        report.submitted_to_ops_at = now
        report.submitted_to_ops_by = user
        report.ops_reviewed_at = None
        report.ops_reviewed_by = None
        report.ops_review_note = ""
        report.issued_at = None
        report.issued_by = None
    else:
        report.review_status = report.ReviewStatus.NOT_REQUIRED
        report.submitted_to_ops_at = None
        report.submitted_to_ops_by = None
        report.ops_reviewed_at = None
        report.ops_reviewed_by = None
        report.ops_review_note = ""
        report.issued_at = now
        report.issued_by = user
    report.lock_version += 1
    report.save(update_fields=[
        "status", "finalized_version", "signed_by", "signed_at",
        "review_status", "submitted_to_ops_at", "submitted_to_ops_by",
        "ops_reviewed_at", "ops_reviewed_by", "ops_review_note",
        "issued_at", "issued_by", "correction_reason",
        "correction_source_version", "lock_version", "updated_at",
    ])
    report.encounter.update_status_from_related_records()
    return EyeHealthScreeningReportVersion.objects.get(pk=version.pk)
