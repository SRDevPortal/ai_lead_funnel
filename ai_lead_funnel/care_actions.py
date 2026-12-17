"""Self-service allowed only after the authenticated care handoff check."""
from datetime import datetime, timedelta
import re
import secrets
import unicodedata

import frappe

from . import care_clinical as clinical, care_identity as identity, core, policy
from .care_transfer import SESSION, OK, BLOCKED

REVIEW = {"status": "review"}
SHIPMENT = "Shipment Tracking Shipment"


def _assigned(session, reference, *, preferred=None, urgent=False):
    # Assignment comments can be visible outside the clinical viewer.
    # Never include the caller's name, number, address or treatment details.
    reviewer = session.reviewer
    if (not identity.permitted(reference, reviewer)
            or (session.patient and not frappe.has_permission("Patient", "read", doc=session.patient, user=reviewer))):
        raise ValueError("Reviewer access required")
    task = frappe.get_doc(dict(
        doctype="ToDo", reference_type=reference.doctype, reference_name=reference.name,
        allocated_to=reviewer, assigned_by=frappe.session.user, status="Open",
        description="Open Patient Care Review in Desk.", priority="High" if urgent else "Medium",
        date=(preferred or frappe.utils.now_datetime()).date(),
    )).insert()
    if not identity.permitted(task, reviewer):
        raise ValueError("Assignment could not be verified")
    return task.name


def request_callback(session, patient, payload, settings):
    from vobiz_click_to_call.services.safety import get_blocked_reason

    if payload.get("reason") != session.reason or not session.reason:
        return BLOCKED
    if session.issue and session.callback_task:
        return dict(status="ok", care_hours=settings.care_hours)
    preferred = None
    if payload.get("callback_at"):
        preferred = datetime.strptime(payload["callback_at"], "%Y-%m-%d %H:%M:%S")
        if preferred <= frappe.utils.now_datetime():
            return REVIEW
    if get_blocked_reason(session.callback_number):
        return REVIEW
    description = "Call reference " + session.name + ". Request " + session.reason + "."
    if preferred:
        description += f" Preferred callback {preferred:%Y-%m-%d %H:%M:%S} IST."
    issue = frappe.get_doc(dict(
        doctype="Issue", subject="Patient care follow-up requested", status="Open",
        company=session.care_company, description=description, vobiz_call_log=session.call_log,
        patient=session.patient, vobiz_patient=session.patient,
        sr_medical_department=patient.get("sr_medical_department") if patient else None,
    )).insert()
    if (issue.company != session.care_company or issue.get("lead") or issue.get("customer")
            or issue.get("contact") or (issue.get("patient") or None) != (session.patient or None)):
        raise ValueError("Unverified issue reference")
    task = _assigned(session, issue, preferred=preferred, urgent=session.reason == "safety")
    core.put(session, issue=issue.name, callback_task=task, preferred_at=preferred)
    return dict(status="ok", care_hours=settings.care_hours)


def shipping(session):
    filters = dict(patient=session.patient, company=session.care_company)
    if frappe.db.exists("DocType", SHIPMENT):
        name = frappe.db.get_value(SHIPMENT, filters, "name", order_by="creation desc", for_update=True)
        if name:
            shipment = frappe.get_doc(SHIPMENT, name, for_update=True)
            if (not identity.permitted(shipment, frappe.session.user)
                    or shipment.patient != session.patient or shipment.company != session.care_company
                    or not shipment.patient_encounter or shipment.docstatus == 2):
                return REVIEW
            source = frappe.get_doc(clinical.ENCOUNTER, shipment.patient_encounter, for_update=True)
            if (source.company != session.care_company or source.patient != session.patient
                    or not identity.permitted(source, frappe.session.user) or source.docstatus == 2):
                return REVIEW
            return _shipping_response(shipment.normalized_status, shipment.shipkia_estimated_delivery)
    # Some sites project tracking updates onto the encounter itself.
    name = frappe.db.get_value(clinical.ENCOUNTER, dict(filters, docstatus=["<", 2],
        pe_shipkia_status=["is", "set"]), "name", order_by="encounter_date desc, encounter_time desc",
        for_update=True)
    if not name:
        return REVIEW
    source = frappe.get_doc(clinical.ENCOUNTER, name, for_update=True)
    if (source.company != session.care_company or source.patient != session.patient
            or not identity.permitted(source, frappe.session.user) or source.docstatus == 2):
        return REVIEW
    return _shipping_response(source.pe_shipkia_status, source.pe_shipkia_estimated_delivery)


def _shipping_response(state, eta):
    state = (state or "").replace("_", " ").strip()
    if not re.fullmatch(r"[A-Za-z][a-zA-Z -]{0,47}", state):
        return REVIEW
    expected = frappe.utils.getdate(eta).isoformat() if eta else ""
    return dict(status="ok", shipment_status=state, expected_delivery=expected)


def _plain(text, size):
    if not isinstance(text, str) or not text.isprintable() or len(text) > size or re.search(r"[<>]", text):
        raise ValueError("Readback details required")
    result = " ".join(unicodedata.normalize("NFC", text).split())
    if not result:
        raise ValueError("Readback details required")
    return result


def _known_name(patient):
    name = patient.get("patient_name") or " ".join(patient.get(k) or "" for k in (
        "first_name", "middle_name", "last_name"))
    return _plain(name, 140).casefold()


def _pending(session):
    # The locked patient row serializes independent sessions. A later draft
    # or pending review blocks a second automatic draft, including across calls.
    return frappe.db.get_value(SESSION, {
        "patient": session.patient, "care_company": session.care_company,
        "review_status": ["in", ["Pending", "Callback"]],
    }, "name", for_update=True)


def _confirm(session, patient, payload, source, revision, now):
    confirmation = _plain(payload.get("confirmation_id"), 140)
    if (payload.get("confirmed") is not True or not session.preview_id
            or session.preview_id != payload.get("preview_id") or not session.preview_until
            or now >= frappe.utils.get_datetime(session.preview_until)
            or session.preview_digest != policy.fingerprint(revision, _known_name(patient), session.customer_address)
            or not session.customer_address or _pending(session)):
        return REVIEW
    saved = clinical.draft(source)
    task = _assigned(session, saved)
    core.put(session, confirmation_key=policy.fingerprint(session.preview_id, confirmation),
             source_encounter=source.name, source_digest=clinical.digest(source), draft_encounter=saved.name,
             review_task=task, review_status="Pending", preview_until=None, plan_until=None)
    return OK


def treatment(session, patient, payload, settings, replay=False):
    kind = payload["type"]
    now = frappe.utils.now_datetime()
    if kind == "care_prescription":
        if not settings.care_playback_enabled or session.reason != "dosage":
            return REVIEW
        source = clinical.latest(patient.name, session.care_company)
        return dict(status="ok", date=str(source.encounter_date), **clinical.projection(source))
    if (not settings.care_repeat_enabled or session.reason != "repeat"
            or kind not in ("care_plan", "care_preview", "care_confirm")):
        return REVIEW
    if session.draft_encounter:
        if (kind == "care_confirm" and payload.get("confirmed") is True
                and session.preview_id == payload.get("preview_id")
                and session.confirmation_key == policy.fingerprint(session.preview_id, payload.get("confirmation_id"))):
            return OK
        return REVIEW
    if _pending(session):
        return REVIEW
    source = clinical.latest(patient.name, session.care_company)
    revision = clinical.revision(source)
    info = dict(status="ok", date=str(source.encounter_date), count=len(clinical.projection(source)["medicines"]))
    if kind == "care_plan":
        if not replay:
            core.put(session, plan_digest=revision, plan_until=now + timedelta(seconds=60))
        if not session.plan_until or now >= frappe.utils.get_datetime(session.plan_until) or revision != session.plan_digest:
            return REVIEW
        return dict(info, source_hash=revision)
    if kind == "care_confirm":
        return _confirm(session, patient, payload, source, revision, now)
    if (payload.get("reason") != "repeat" or revision != payload.get("source_hash")
            or revision != session.plan_digest or not session.plan_until
            or now >= frappe.utils.get_datetime(session.plan_until)):
        return REVIEW
    name = _plain(payload.get("customer_name"), 140).casefold()
    address = _plain(payload.get("customer_address"), 500)
    if name != _known_name(patient):
        core.put(session, staff_only=1, preview_id=None, preview_until=None)
        return REVIEW
    signature = policy.fingerprint(revision, name, address)
    if (session.preview_digest != signature or not session.preview_id
            or not session.preview_until or frappe.utils.get_datetime(session.preview_until) <= now):
        if replay:
            return REVIEW
        core.put(session, preview_id=secrets.token_hex(24), preview_digest=signature,
                 preview_until=now + timedelta(seconds=60), customer_address=address)
    remaining = int((frappe.utils.get_datetime(session.preview_until) - now).total_seconds())
    return dict(info, preview_id=session.preview_id, expires_in=remaining)
