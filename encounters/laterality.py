def eye_display_order(laterality):
    return {"right": 0, "left": 1}.get(laterality, 2)


def eye_display_label(laterality, fallback="Laterality not recorded"):
    return {"right": "Right eye (RE/OD)", "left": "Left eye (LE/OS)"}.get(laterality, fallback)
