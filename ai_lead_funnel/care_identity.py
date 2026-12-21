"""Classify an authenticated caller without disclosing records to sales."""
import frappe

from . import phone_routes, policy

INDEXES = {"vobiz_mobile_last10", "vobiz_phone_last10", "vobiz_whatsapp_last10", "vobiz_normalized_phone"}


def indexed():
    fields = frappe.db.sql("""
        SELECT DISTINCT COLUMN_NAME FROM information_schema.STATISTICS
        WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='tabPatient' AND SEQ_IN_INDEX=1
    """, pluck=True)
    return INDEXES.issubset(fields)


def match(number):
    """Look across all patients before applying visibility or company filters.

    Filtering by service-user permissions first would turn a shared or hidden
    patient number into a false new lead. A last-ten match is a candidate only.
    """
    from vobiz_click_to_call.services.numbers import normalize_phone_number

    if not policy.is_number(number) or not indexed():
        return "neutral", None
    keys = set()
    for field in sorted(INDEXES):
        values = [number[-10:]] if field.endswith("_last10") else [number, number[1:]]
        keys.update(frappe.get_all("Patient", filters={field: ["in", values]},
                                   pluck="name", limit_page_length=2))
        if len(keys) > 1:
            return "neutral", None
    if not keys:
        return "new_enquiry", None
    doc = frappe.get_doc("Patient", next(iter(keys)), for_update=True)
    if (doc.status != "Active" or number not in {
            normalize_phone_number(doc.get(field)) for field in ("mobile", "phone", "whatsapp_no", "whatsapp")
    }):
        return "neutral", None
    return "existing_patient", doc


def permitted(doc, user):
    return bool(frappe.has_permission(doc.doctype, "read", doc=doc, user=user))


def same_company(patient, company):
    if frappe.get_meta("Patient").has_field("company"):
        return patient.get("company") == company
    # Patient is global on this site. Require evidence of an encounter in
    # this ERP company, separate from the DGX company routing key.
    name = frappe.db.get_value("Patient Encounter", {
        "patient": patient.name, "company": company, "docstatus": ["<", 2],
        "sr_encounter_status": ["not in", ["Cancelled", "Duplicate"]],
    }, "name", for_update=True)
    if not name:
        return False
    encounter = frappe.get_doc("Patient Encounter", name, for_update=True)
    return (encounter.patient == patient.name and encounter.company == company
            and permitted(encounter, frappe.session.user))


def resolve(number, settings):
    audience, patient = match(number)
    if patient:
        # On a dedicated site, routing uses the signed workspace and matched
        # department. Only the full care workflow accesses an encounter.
        if not phone_routes.inbound_only(settings) and (
                not permitted(patient, settings.care_service_user) or not same_company(patient, settings.care_company)):
            return "neutral", None
        # Only route using a valid link on the verified record. A stale or
        # unconfigured department must not downgrade a patient to a sales lead.
        department = patient.get("sr_medical_department")
        if (not isinstance(department, str) or not 0 < len(department) <= 140
                or not department.isprintable() or department.strip() != department
                or not frappe.db.exists("Medical Department", department)):
            return "neutral", None
    return audience, patient


def sales_allowed(settings, number):
    """Care automation and patient exclusion are independent controls."""
    if not policy.is_number(number):
        return False
    try:
        if not frappe.db.exists("DocType", "Patient"):
            # A CRM-only site can still run sales. A site expecting a care
            # database must stop if that database is missing.
            return not (phone_routes.inbound_only(settings) or getattr(settings, "care_enabled", 0))
        return match(number)[0] == "new_enquiry"
    except Exception:
        # A lookup failure is never a green light for an outbound call.
        frappe.logger("ai_lead_funnel").warning("Sales held while patient lookup is unavailable")
        return False
