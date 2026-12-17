"""Read one clinician-approved encounter and stage an exact copy for review.

No methods in this module are public RPCs. Prescription values come from the
locked source document. The voice worker never supplies medication fields.
"""
import json
import math
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation

import frappe

from .policy import fingerprint

ENCOUNTER = "Patient Encounter"
SECTIONS = (
    ("Ayurvedic", "drug_prescription", "sr_ayurvedic_practitioner"),
    ("Homeopathic", "sr_homeopathy_drug_prescription", "sr_homeopathy_practitioner"),
    ("Allopathic", "sr_allopathy_drug_prescription", "sr_allopathy_practitioner"),
)
TABLES = {table for _, table, _ in SECTIONS}
PARENT_FIELDS = ("practitioner", "sr_pe_instruction", *(key for _, _, key in SECTIONS))
ROW_FIELDS = (
    "medication", "sr_medication_name_print", "drug_code", "drug_name", "strength",
    "strength_uom", "dosage_form", "dosage_by_interval", "dosage", "interval",
    "interval_uom", "period", "sr_drug_instruction", "number_of_repeats_allowed",
    "intent", "priority", "comment", "update_schedule",
)
NUMERIC = {"strength", "dosage_by_interval", "interval", "number_of_repeats_allowed", "update_schedule"}
STAGES = {"PRX Ready", "PRX Print", "Ready to Dispatch", "Dispatch", "Dispatched", "Completed"}
PROTECTED = set(PARENT_FIELDS) | TABLES | {"patient", "company", "encounter_date", "encounter_time"}
REVIEW = "Staff review required"


def _history_approved(encounter):
    # A later logistics status alone is insufficient, even after submission.
    history = frappe.get_all("Version", filters={"ref_doctype": ENCOUNTER, "docname": encounter.name},
                             fields=["owner", "data"], order_by="creation desc", limit_page_length=100)
    stage = encounter.get("sr_encounter_status")
    for entry in history:
        diff = json.loads(entry.data)
        changes = {field: (before, after) for field, before, after in diff.get("changed", [])}
        transition = changes.get("sr_encounter_status")
        if transition:
            previous, current = transition
            if current != stage or current not in STAGES:
                return False
            if (entry.owner not in ("Administrator", "Guest", None)
                    and not any(diff.get(k) for k in ("data_import", "impersonated_by", "audit_user"))
                    and {"Doctor PRX", "Physician"}.intersection(frappe.get_roles(entry.owner))):
                return True
            stage = previous
        # Never apply an old approval to later changes, even a single row.
        if (PROTECTED.intersection(changes) or any(row[0] in TABLES
                for key in ("added", "removed") for row in diff.get(key, []))):
            return False
        for row in diff.get("row_changed", []):
            # Formal submission can add the generated medication request
            # reference to each row without altering the approved regimen.
            if row[0] in TABLES and (not row[3] or any(item[0] != "medication_request" for item in row[3])):
                return False
    return False


def approved(encounter):
    if (encounter.get("docstatus") not in (0, 1) or encounter.get("status") == "Cancelled"
            or encounter.get("sr_encounter_status") not in STAGES):
        return False
    try:
        return _history_approved(encounter)
    except (IndexError, ValueError, TypeError, AttributeError):
        return False


def latest(patient, company):
    """Do not silently step over a newer cancelled, pending or conflicting record."""
    rows = frappe.db.sql("""
        SELECT name, encounter_date, encounter_time
        FROM `tabPatient Encounter`
        WHERE patient=%s AND company=%s
        ORDER BY encounter_date DESC, encounter_time DESC, creation DESC
        LIMIT 2 FOR UPDATE
    """, (patient, company), as_dict=True)
    if (not rows or not rows[0].encounter_date or rows[0].encounter_time is None
            or (len(rows) > 1 and rows[0].encounter_date == rows[1].encounter_date
                and rows[0].encounter_time == rows[1].encounter_time)):
        raise ValueError(REVIEW)
    source = frappe.get_doc(ENCOUNTER, rows[0].name, for_update=True)
    if (source.patient != patient or source.company != company
            or not frappe.has_permission(ENCOUNTER, "read", doc=source)
            or datetime.combine(frappe.utils.getdate(source.encounter_date),
                                frappe.utils.get_time(source.encounter_time)) > frappe.utils.now_datetime()
            or not approved(source)):
        raise ValueError(REVIEW)
    return source


def _text(value, length=140):
    value = value or ""
    if (not isinstance(value, str) or len(value) > length
            or re.search(r"[<>\x00-\x08\x0b\x0c\x0e-\x1f]", value)):
        raise ValueError(REVIEW)
    return value.strip()


def _number(value):
    try:
        number = Decimal(str(value or 0))
        if number.is_finite() and number >= 0 and math.isfinite(float(number)):
            return format(number.normalize(), "f")
    except (InvalidOperation, ValueError, OverflowError):
        pass
    raise ValueError(REVIEW)


def _medicine(row, section):
    # Prescription Dosage, Prescription Duration and SR Instruction are named
    # by the saved dosage, duration and instruction title on this installation.
    # Never replace historical directions with a current medication default.
    name = _text(row.get("sr_medication_name_print") or row.get("drug_name") or row.get("medication"))
    form = _text(row.get("dosage_form"))
    strength = _number(row.get("strength"))
    unit = _text(row.get("strength_uom"))
    dosage = _text(row.get("dosage"))
    interval = _number(row.get("interval"))
    interval_uom = _text(row.get("interval_uom"))
    period = _text(row.get("period"))
    by_interval = _number(row.get("dosage_by_interval"))
    if (not name or not form or not period or (strength != "0") != bool(unit)
            or by_interval not in ("0", "1")
            or (by_interval == "1" and (dosage or interval == "0" or interval_uom not in ("Hour", "Day")))
            or (by_interval == "0" and (not dosage or interval != "0"))):
        raise ValueError(REVIEW)
    return dict(section=section, name=name, form=form, strength="" if strength == "0" else strength,
                unit=unit, dosage=dosage, interval="" if interval == "0" else interval,
                interval_uom=interval_uom if interval != "0" else "", period=period,
                instruction=_text(row.get("sr_drug_instruction")), comment=_text(row.get("comment"), 500))


def projection(encounter):
    medicines = [_medicine(row, section) for section, field, _ in SECTIONS for row in encounter.get(field) or []]
    if not medicines:
        raise ValueError(REVIEW)
    return dict(medicines=medicines, instructions=_text(encounter.get("sr_pe_instruction"), 1000))


def regimen(encounter):
    values = {key: encounter.get(key) for key in PARENT_FIELDS}
    for _, table, _ in SECTIONS:
        values[table] = [{key: row.get(key) for key in ROW_FIELDS} for row in encounter.get(table) or []]
    return values


def digest(encounter):
    """Compare all copied values, including order, strength and practitioner links."""
    values = regimen(encounter)
    for key in PARENT_FIELDS:
        values[key] = values[key] or ""
    for field in TABLES:
        for row in values[field]:
            for key, value in row.items():
                row[key] = _number(value) if key in NUMERIC else value or ""
    return fingerprint(json.dumps(values, sort_keys=True))


def revision(source):
    return fingerprint(source.patient, source.company, source.name, source.modified, source.docstatus,
                       source.sr_encounter_status, source.encounter_date, source.encounter_time, digest(source))


def draft(source):
    """Perform ordinary create validation. Any mismatch must roll back the transaction."""
    values = dict(doctype=ENCOUNTER, company=source.company, patient=source.patient,
                  docstatus=0, sr_encounter_type="Followup", sr_encounter_place="Online",
                  sr_encounter_source="Vobiz", sr_encounter_status="Draft",
                  status="Open", submit_orders_on_save=0, invoiced=0, **regimen(source))
    new = frappe.get_doc(values).insert()
    saved = frappe.get_doc(ENCOUNTER, new.name, for_update=True)
    unsafe = ("appointment", "encounter_reference", "sr_source_crm_lead", "submit_orders_on_save",
              "invoiced", "sr_pe_order_items", "enc_multi_payments", "sr_pe_payment_reference_no",
              "sr_pe_payment_proof", "sr_pe_paid_amount", "sr_medication_template", "amended_from")
    if (saved.name == source.name or any(saved.get(k) for k in unsafe)
            or any(saved.get(k) != values[k] for k in (
                "patient", "company", "docstatus", "sr_encounter_type", "sr_encounter_place",
                "sr_encounter_source", "sr_encounter_status"))
            or any(row.get("medication_request") for field in TABLES for row in saved.get(field) or [])
            or digest(saved) != digest(source)):
        raise ValueError(REVIEW)
    return saved
