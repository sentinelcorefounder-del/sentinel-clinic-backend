def age_at_assessment(birth_date, assessment_date):
    if birth_date > assessment_date:
        return None
    return assessment_date.year - birth_date.year - (
        (assessment_date.month, assessment_date.day) < (birth_date.month, birth_date.day)
    )


def primary_visual_acuity(encounter, eye):
    corrected = getattr(encounter, f"{eye}_corrected_pinhole_va")
    if corrected:
        method = getattr(encounter, f"{eye}_va_method")
        return corrected, {
            "corrected": "corrected",
            "pinhole": "pinhole",
        }.get(method, "corrected/pinhole method unspecified")
    unaided = getattr(encounter, f"{eye}_unaided_va")
    if unaided:
        return unaided, "unaided"
    legacy = getattr(encounter, f"visual_acuity_{eye}")
    return (legacy, "method not recorded") if legacy else ("", "")
