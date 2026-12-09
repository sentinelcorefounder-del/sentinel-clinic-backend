def eye_display_order(laterality):
    return {"right": 0, "left": 1}.get(laterality, 2)
