from types import MappingProxyType


# Existing clinician-entered values. A new release must receive a new version.
TARGETED_FINDINGS_VERSION = "targeted-findings-v1"

_TARGETED_FIELDS_V1 = {
    "fundus_quality": {"good", "mildly_limited", "significantly_limited", "ungradable", ""},
    "optic_disc": {"no_concerning_feature", "symmetrical_cupping", "asymmetrical_cupping", "possible_physiological_cupping", "rim_thinning_notching", "disc_haemorrhage", "other"},
    "retinal_vessels": {"no_concerning_feature", "av_nicking", "vascular_attenuation", "other"},
    "retina_macula": {"no_visible_abnormality", "retinal_haemorrhage", "retinal_exudate", "cotton_wool_spot", "macular_concern", "other"},
    "visual_field_reliability": {"reliable", "reduced_reliability", "unreliable", "unable_to_assess", "not_performed", ""},
    "visual_field_result": {"within_expected_limits", "essentially_full", "localized_reduction", "generalized_reduction", "significant_abnormality", "inconclusive", "not_performed", ""},
    "ght": {"within_normal_limits", "borderline", "outside_normal_limits", "unavailable", ""},
    "iop_interpretation": {"within_expected_range", "raised", "asymmetrical", "unavailable", "other", ""},
    "visual_acuity_interpretation": {"within_expected_range", "reduced_right", "reduced_left", "reduced_both", "asymmetrical", "unable_to_assess", "other", ""},
    "clinical_interpretation": {"no_immediate_concern", "possible_physiological_cupping", "glaucoma_risk_features", "further_assessment", "urgent_ophthalmology", "inconclusive_repeat", "other", ""},
}


TARGETED_FINDINGS = MappingProxyType({
    field: frozenset(values) for field, values in _TARGETED_FIELDS_V1.items()
})


OCULAR_FINDINGS_VERSION = "ocular-findings-v1"
OCULAR_EYE_SCOPES = (("right", "RE/OD"), ("left", "LE/OS"), ("both", "Both eyes"))
OCULAR_FINDINGS = (
    ("anterior_segment", "Anterior segment", (("not_examined", "Anterior segment not examined"),)),
    ("optic_disc", "Optic disc", (("disc_haemorrhage", "Optic disc haemorrhage observed"), ("rim_thinning_notching", "Rim thinning or notching observed"))),
    ("retinal_vessels", "Retinal vessels", (("av_nicking", "Arteriovenous nicking observed"), ("vascular_attenuation", "Vascular attenuation observed"))),
    ("retina_macula", "Retina and macula", (("retinal_haemorrhage", "Retinal haemorrhage observed"), ("retinal_exudate", "Retinal exudate observed"), ("cotton_wool_spot", "Cotton-wool spot observed"), ("ungradable", "Retinal image ungradable"))),
    ("visual_field", "Visual field", (("unreliable", "Visual field unreliable"), ("inconclusive", "Visual field inconclusive"), ("not_performed", "Visual field not performed"))),
    ("oct", "OCT", (("not_performed", "OCT not performed"),)),
    ("tonometry", "Tonometry", (("not_recorded", "Intraocular pressure not recorded"),)),
    ("visual_acuity", "Visual acuity", (("not_recorded", "Visual acuity not recorded"),)),
)
OCULAR_COMMON_CHOICES = (("unable_to_assess", "Unable to assess"), ("other", "Other — see clinical notes"))
DIABETIC_FINDINGS_VERSION = "diabetic-findings-v1"
DIABETIC_FINDINGS = tuple(
    entry for entry in OCULAR_FINDINGS
    if entry[0] in {"optic_disc", "retinal_vessels", "retina_macula", "oct", "visual_acuity"}
) + (("peripheral_retina", "Peripheral retina", (("not_examined", "Peripheral retina not examined"),)),)


def findings_catalogue(version, categories):
    return {
        "version": version,
        "scopes": OCULAR_EYE_SCOPES,
        "categories": [(code, label, choices + OCULAR_COMMON_CHOICES) for code, label, choices in categories],
    }


def normalise_eye_findings(value, categories):
    scopes = dict(OCULAR_EYE_SCOPES)
    allowed = {code: dict(choices + OCULAR_COMMON_CHOICES) for code, _, choices in categories}
    if not isinstance(value, dict) or set(value) - scopes.keys():
        raise ValueError("Choose a supported eye for each finding.")
    for selections in value.values():
        if not isinstance(selections, dict) or set(selections) - allowed.keys():
            raise ValueError("Choose a supported findings category.")
        if any(not isinstance(code, str) or code not in allowed[category] for category, code in selections.items()):
            raise ValueError("Choose a supported finding for the category.")
    if set(value.get("both", {})) & (set(value.get("right", {})) | set(value.get("left", {}))):
        raise ValueError("Use bilateral or separate eye findings for a category.")
    return {eye: value[eye] for eye in scopes if value.get(eye)}


def eye_findings_lines(findings, categories):
    for eye, eye_label in OCULAR_EYE_SCOPES:
        selections = (findings or {}).get(eye, {})
        for category, category_label, choices in categories:
            label = dict(choices + OCULAR_COMMON_CHOICES).get(selections.get(category))
            if label:
                yield f"{eye_label} · {category_label}: {label}"


def ocular_findings_lines(findings):
    return eye_findings_lines(findings, OCULAR_FINDINGS)
