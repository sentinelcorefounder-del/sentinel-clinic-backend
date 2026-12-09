from html import escape
from io import BytesIO

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import (
    Image, PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
)
from organizations.report_branding import resolve_report_branding
from reports.findings_library import ocular_findings_lines
from .measurements import age_at_assessment, primary_visual_acuity


def _text(value, fallback="-"):
    value = str(value or "").strip()
    return escape(value) if value else fallback




def _signed_version(assessment):
    return getattr(assessment, "current_version", None) if getattr(assessment, "current_version_id", None) else None


def _clinical_value(assessment, key, fallback=""):
    version = _signed_version(assessment)
    if version and version.clinical_snapshot:
        return version.clinical_snapshot.get(key, fallback)
    return getattr(assessment, key, fallback)


def _signer_snapshot_details(assessment):
    """Return immutable clinician sign-off details for finalized ocular reports.

    The signed snapshot is authoritative once present. Falling back to completed_by
    keeps legacy/draft records readable without making live profile data authoritative
    for newly signed reports.
    """
    version = _signed_version(assessment)
    snapshot = dict((version.clinician_snapshot if version else None) or getattr(assessment, "signer_snapshot", None) or {})
    if snapshot:
        name = (snapshot.get("signature_name") or snapshot.get("display_name") or "").strip()
        role = (snapshot.get("professional_role") or "").strip()
        registration_number = (snapshot.get("registration_number") or "").strip()
        registration_body = (snapshot.get("registration_body") or "").strip()
        qualifications = (snapshot.get("qualifications") or "").strip()
        return {
            "name": name or "Signed clinician",
            "role": role,
            "registration_number": registration_number,
            "registration_body": registration_body,
            "qualifications": qualifications,
        }

    clinician = getattr(assessment, "completed_by", None)
    name = (clinician.get_full_name() or clinician.username) if clinician else "Not yet signed"
    return {
        "name": name,
        "role": "",
        "registration_number": "",
        "registration_body": "",
        "qualifications": "",
    }

def build_ocular_report_pdf(assessment, *, audience="clinician", draft=False, enhanced=False):
    encounter = assessment.encounter
    patient = encounter.patient
    clinic = patient.assigned_clinic
    branding = resolve_report_branding(encounter, clinic=clinic)
    output = BytesIO()
    buffers = []
    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle(
        name="ReportSection", parent=styles["Heading2"], fontSize=12,
        leading=15, textColor=colors.HexColor("#1F4E79"), spaceAfter=5,
    ))
    doc = SimpleDocTemplate(
        output, pagesize=A4, leftMargin=18 * mm, rightMargin=18 * mm,
        topMargin=16 * mm, bottomMargin=16 * mm,
        title=f"Ocular clinical report - {encounter.encounter_id}",
        author=getattr(branding.primary_organization, "name", "") or "Clinical service",
    )
    story = []

    def brand_cell(brand):
        logo = getattr(brand.organization, "logo", None)
        logo_source = logo or brand.logo_path
        try:
            if logo:
                logo.open("rb")
                logo_buffer = BytesIO(logo.read())
                logo.close()
                buffers.append(logo_buffer)
                logo_source = logo_buffer
            if logo_source:
                return Image(logo_source, width=32 * mm, height=16 * mm, kind="proportional")
        except Exception:
            pass
        return Paragraph(f"<b>{_text(brand.name, 'Clinical report')}</b>", styles["Heading2"])

    primary = branding.primary_organization
    contact = " · ".join(filter(None, [
        str(getattr(primary, "address", "") or "").strip(),
        str(getattr(primary, "phone", "") or "").strip(),
        str(getattr(primary, "contact_email", "") or "").strip(),
    ]))
    brand_cells = [brand_cell(brand) for brand in branding.brands]
    brand_width = 85 * mm / max(len(brand_cells), 1)
    header = Table([[
        *brand_cells,
        Paragraph(
            f"<b>{_text(getattr(primary, 'name', ''), 'Clinical service')}</b>"
            + (f"<br/><font size='8'>{_text(contact)}</font>" if contact else ""),
            styles["BodyText"],
        ),
    ]], colWidths=[brand_width] * len(brand_cells) + [87 * mm])
    header.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN", (1, 0), (1, 0), "RIGHT"),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
    ]))
    title = "Your Eye Assessment" if audience == "patient" else "Comprehensive Ocular Assessment Report"
    story.extend([header, Paragraph(title, styles["Title"]), Spacer(1, 5)])
    if draft:
        story.append(Paragraph("DRAFT — NOT FOR DISTRIBUTION", styles["ReportSection"]))

    master = patient.master_patient
    age = age_at_assessment(patient.date_of_birth, encounter.encounter_date)
    details = [
        ["Patient", f"{patient.first_name} {patient.last_name}",
         "Age at assessment" if enhanced else "Date of birth",
         (age if age is not None else "Not recorded") if enhanced else patient.date_of_birth],
        ["Patient ID", master.sentinel_patient_id if enhanced and master else patient.patient_id, "Assessment date", encounter.encounter_date],
        ["Report reference", encounter.encounter_id, "Status", "Final" if assessment.completed_at and not draft else "Draft"],
    ]
    details_table = Table(details, colWidths=[30 * mm, 56 * mm, 30 * mm, 56 * mm])
    details_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#F4F6F8")),
        ("GRID", (0, 0), (-1, -1), .4, colors.HexColor("#CAD2DC")),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("FONTSIZE", (0, 0), (-1, -1), 9),
        ("PADDING", (0, 0), (-1, -1), 5),
    ]))
    story.extend([details_table, Spacer(1, 9)])

    management_outcome = _clinical_value(assessment, "management_outcome")
    management_labels = dict(getattr(assessment, "MANAGEMENT_CHOICES", []))
    sections = [
        ("Presenting complaint", _clinical_value(assessment, "presenting_complaint")),
        ("Ocular and relevant history", _clinical_value(assessment, "ocular_history")),
        ("Anterior eye findings", _clinical_value(assessment, "anterior_eye_findings")),
        ("Fundus findings", _clinical_value(assessment, "fundus_findings")),
        ("Visual-field interpretation", _clinical_value(assessment, "visual_field_summary")),
        ("Tonometry interpretation", _clinical_value(assessment, "tonometry_summary")),
        ("Clinical impression / diagnosis", _clinical_value(assessment, "impression")),
        ("Management and referral plan", _clinical_value(assessment, "management_plan")),
        ("Outcome", management_labels.get(management_outcome, management_outcome)),
    ]
    if audience == "patient":
        sections = [
            ("What your clinician found", _clinical_value(assessment, "impression")),
            ("Your next steps", _clinical_value(assessment, "management_plan")),
            ("Follow-up", management_labels.get(management_outcome, management_outcome)),
        ]
    elif enhanced:
        version = _signed_version(assessment)
        lines = (version.clinical_snapshot.get("structured_findings_lines", []) if version
                 else ocular_findings_lines(assessment.structured_findings))
        sections.extend(("Recorded finding", line) for line in lines)
    acuity = []
    for eye, label in (("right", "RE/OD"), ("left", "LE/OS")):
        value, method = primary_visual_acuity(encounter, eye)
        acuity.append(f"{label}: {value} ({method})" if value else f"{label}: Not recorded")
    if enhanced:
        sections.insert(0, ("Visual acuity", " · ".join(acuity)))
    for heading, value in sections:
        if value:
            story.extend([
                Paragraph(heading, styles["ReportSection"]),
                Paragraph(_text(value), styles["BodyText"]),
                Spacer(1, 6),
            ])

    signer = _signer_snapshot_details(assessment)
    signoff_lines = [f"<b>{_text(signer['name'])}</b>"]
    if signer["role"]:
        signoff_lines.append(_text(signer["role"]))
    if signer["registration_body"]:
        signoff_lines.append(_text(signer["registration_body"]))
    if signer["registration_number"]:
        signoff_lines.append(_text(f"Registration number: {signer['registration_number']}"))
    if signer["qualifications"]:
        signoff_lines.append(_text(f"Qualifications: {signer['qualifications']}"))
    signoff_lines.append(
        "Electronically signed: " + _text((_signed_version(assessment).signed_at if _signed_version(assessment) else None) or assessment.signed_at or assessment.completed_at)
        if ((_signed_version(assessment).signed_at if _signed_version(assessment) else None) or assessment.signed_at or assessment.completed_at)
        else "Draft report"
    )
    story.extend([
        Spacer(1, 6),
        Paragraph("Clinical sign-off", styles["ReportSection"]),
        Paragraph("<br/>".join(signoff_lines), styles["BodyText"]),
    ])
    footer = str(getattr(primary, "report_footer_note", "") or "").strip()
    if footer:
        story.extend([Spacer(1, 10), Paragraph(_text(footer), styles["BodyText"])])

    report_layout = _clinical_value(assessment, "report_layout", "text_only")
    pdf_attachments = []
    if report_layout == "with_investigations" and audience == "clinician":
        fundus_ids = list(_clinical_value(assessment, "selected_fundus_upload_ids", []) or [])
        investigation_ids = list(_clinical_value(assessment, "selected_ocular_investigation_ids", []) or [])
        fundus = {
            item.id: item for item in encounter.image_uploads.filter(id__in=fundus_ids)
        }
        investigations = {
            item.id: item for item in encounter.ocular_investigations.filter(id__in=investigation_ids)
        }
        items = (
            [("fundus", fundus[item_id]) for item_id in fundus_ids if item_id in fundus]
            + [("investigation", investigations[item_id]) for item_id in investigation_ids if item_id in investigations]
        )
        if items:
            story.extend([PageBreak(), Paragraph("Selected Clinical Investigations", styles["Title"])])
        captions = _clinical_value(assessment, "attachment_captions", {}) or {}
        for kind, item in items:
            if kind == "fundus":
                from uploads.clinical_assets import open_image_upload
                file_obj = open_image_upload(item)
            else:
                from encounters.clinical_assets import open_ocular_investigation
                file_obj = open_ocular_investigation(item)
            if kind == "fundus":
                title = f"Fundus photograph — {item.get_eye_laterality_display()}"
                caption_key = f"fundus:{item.id}"
            else:
                title = f"{item.get_investigation_type_display()} — {item.get_laterality_display()}"
                caption_key = f"investigation:{item.id}"
            story.extend([Spacer(1, 8), Paragraph(_text(title), styles["ReportSection"])])
            if file_obj and not str(file_obj.name).lower().endswith(".pdf"):
                try:
                    file_obj.open("rb")
                    image_buffer = BytesIO(file_obj.read())
                    file_obj.close()
                    buffers.append(image_buffer)
                    story.append(Image(image_buffer, width=154 * mm, height=85 * mm, kind="proportional"))
                except Exception:
                    story.append(Paragraph("Selected image could not be embedded.", styles["BodyText"]))
            else:
                try:
                    file_obj.open("rb")
                    pdf_attachments.append(file_obj.read())
                    file_obj.close()
                    story.append(Paragraph("Selected PDF investigation is appended to this report.", styles["BodyText"]))
                except Exception:
                    story.append(Paragraph("Selected PDF investigation could not be appended.", styles["BodyText"]))
            caption = captions.get(caption_key)
            if caption:
                story.append(Paragraph(f"<b>Caption:</b> {_text(caption)}", styles["BodyText"]))

    def draw_page(canvas, document):
        canvas.saveState()
        width, height = A4
        canvas.setStrokeColor(colors.HexColor("#CAD2DC"))
        canvas.line(18 * mm, 13 * mm, width - 18 * mm, 13 * mm)
        canvas.setFont("Helvetica", 7)
        canvas.setFillColor(colors.HexColor("#5B6573"))
        canvas.drawString(
            18 * mm,
            8 * mm,
            f"Confidential clinical document · {encounter.encounter_id}",
        )
        canvas.drawRightString(
            width - 18 * mm,
            8 * mm,
            f"Page {document.page}",
        )
        if branding.powered_by_sentinel:
            canvas.drawCentredString(width / 2, 8 * mm, "Powered by Sentinel")
        if not assessment.completed_at:
            try:
                canvas.setFillAlpha(0.16)
            except Exception:
                pass
            canvas.setFillColor(colors.HexColor("#7A8594"))
            canvas.setFont("Helvetica-Bold", 64)
            canvas.translate(width / 2, height / 2)
            canvas.rotate(35)
            canvas.drawCentredString(0, 0, "DRAFT")
        canvas.restoreState()

    doc.build(story, onFirstPage=draw_page, onLaterPages=draw_page)
    base_pdf = output.getvalue()
    if not pdf_attachments:
        return base_pdf
    from pypdf import PdfReader, PdfWriter
    writer = PdfWriter()
    for page in PdfReader(BytesIO(base_pdf)).pages:
        writer.add_page(page)
    for attachment in pdf_attachments:
        try:
            for page in PdfReader(BytesIO(attachment), strict=True).pages:
                writer.add_page(page)
        except Exception:
            continue
    merged = BytesIO()
    writer.write(merged)
    return merged.getvalue()
