"""
fms_menu_names.py - side-menu names of the FMS as listed in the System Team's
"SYSTEM TEAM FMS REPORT" (sheet FINAL FMS REPORT), and the FMS that report lists
as several FMS while Intrasite runs them as one (owner, 20-Nov-2026).

  MENU_LABELS  fms_key -> the report's name, where the FMS's own title differs.
               Menu label only: fms_definition.title (EM / MIS / history labels)
               is left as it is.
  FMS_VIEWS    fms_key -> [(view, report name, steps)]: one menu entry per part;
               /fms/<key>?view=<view> shows only the tasks at (or finished from)
               those steps, under that name.
"""
MENU_LABELS = {
    "ba_duets": "FMS - CONSOLIDATED BUDGET VS ACTUAL - ALCOVE DUETS",
    "ba_curve": "FMS - CONSOLIDATED BUDGET VS ACTUAL - THE CURVE",
    "ba_sangam": "FMS - CONSOLIDATED BUDGET VS ACTUAL - SANGAM",
    "ba_triveni_mall": "FMS - CONSOLIDATED BUDGET VS ACTUAL - TRIVENI MALL",
    "ba_triveni": "FMS - CONSOLIDATED BUDGET VS ACTUAL - TRIVENI (UPTO PREVIOUS MONTH)",
    "fms_boq_it": "FMS - PREPARATION OF BOQ FOR IT",
    "fms_boq_triveni_cam": "FMS - PREPARATION OF BOQ - NEW KOLKATA TRIVENI CAM",
}

FMS_VIEWS = {
    "fms_purchase_full_process": [
        # "FMS FOR PURCHASE" was a second name of this part - removed as a
        # duplicate (owner, 24-Nov-2026)
        ("purchase", "FMS - PURCHASE", ("P2", "P3", "A1", "P4A", "P4B", "P5", "P6", "P7", "P8", "P9")),
        ("rate", "FMS - MATERIAL RATE APPROVAL", ("RA1", "RA2")),
        ("delivery", "FMS - PO TO DELIVERY", ("PD1", "PD2", "PD3", "PD4", "PD5", "PD6")),
        ("rectification", "FMS - PO RECTIFICATION", ("PR1", "PR2", "PR3", "PR4", "PR5")),
        ("cancellation", "FMS - PO CANCELLATION", ("PC1", "PC2")),
    ],
    # FMS - PREPARATION OF BOQ: one entry under its own title; the second name
    # "- ALL PROJECT" was a duplicate (owner, 24-Nov-2026)
}


def menu_label(fms_key, title):
    return MENU_LABELS.get(fms_key) or title


def view_of(fms_key, view):
    """(label, steps) of a part of an FMS, or None."""
    for key, label, steps in FMS_VIEWS.get(fms_key, ()):
        if key == view:
            return label, steps
    return None
