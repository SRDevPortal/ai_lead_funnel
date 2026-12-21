"""Call-bound patient care. Only api.event authenticates and dispatches these functions."""
from contextlib import contextmanager, nullcontext
from datetime import timedelta
import json
import secrets

import frappe

from . import care_actions as actions, care_clinical as clinical, care_identity as identity
from . import care_transfer as transfer, core, policy, phone_routes
from .care_transfer import SESSION, OK, BLOCKED

REASONS = {"shipment", "dosage", "repeat", "person", "family", "change", "other", "safety", "identity"}
STAFF_ONLY = {"family", "change", "safety", "identity"}
END_REASONS = {"ended", "blocked", "timeout", "transferred", "transfer_unknown"}
ROUTE = {"company", "call_id", "sip_id", "number", "did", "room", "trunk", "type", "event_id"}
FIELDS = {
    "care_route": (), "care_start": (), "care_end": ("reason",),
    "care_reserve": ("reason", "refer_enabled", "allowed_endpoint_hashes", "transfer_method"), "care_decline": ("reservation_id",),
    "care_vobiz_execute": ("reservation_id", "transfer_method"),
    "care_transferring": ("reservation_id", "confirmed", "authorization", "transfer_method"), "care_transfer_unknown": ("reservation_id",),
    "care_transferred": ("reservation_id",), "care_transfer_failed": ("reservation_id", "connected"),
    "care_task": ("reason", "callback_at"), "care_opt_out": ("confirmed",),
    "care_shipping": (), "care_prescription": (), "care_plan": (),
    "care_preview": ("reason", "customer_name", "customer_address", "source_hash"),
    "care_confirm": ("preview_id", "confirmed", "confirmation_id"),
}
FINAL_EVENTS = {"care_end", "care_transfer_unknown", "care_transferred", "care_transfer_failed", "care_opt_out"}


TRANSFER_EVENTS = FINAL_EVENTS | {"care_route", "care_start", "care_reserve", "care_decline", "care_transferring", "care_vobiz_execute"}


def _id(value):
    return isinstance(value, str) and 0 < len(value) <= 140 and value.isprintable() and value.strip() == value


def _account(user, company):
    return (user and user not in ("Guest", "Administrator") and company
            and frappe.db.get_value("User", user, "enabled")
            and frappe.has_permission("Company", "read", doc=company, user=user))


def readiness(settings):
    """Local checks only. Never contact DGX, a carrier or a customer."""
    if phone_routes.inbound_only(settings):
        if not all(frappe.db.exists("DocType", dt) for dt in ("Patient", "Medical Department")):
            return ["Install Patient and Medical Department before enabling patient transfers."]
        if not frappe.get_meta("Patient").has_field("sr_medical_department") or not identity.indexed():
            return ["Check the Patient department and Vobiz phone indexes."]
        return []
    if not settings.get("care_enabled"):
        return []
    errors = []
    company, service, reviewer = settings.care_company, settings.care_service_user, settings.care_reviewer
    if not company or not frappe.db.exists("Company", company):
        errors.append("Select the ERP company for patient care.")
    if not phone_routes.inbound_pipelines(settings) or (not phone_routes.rows(settings) and not _id(settings.care_trunk)):
        errors.append("Select the dedicated inbound pipeline and exact patient care trunk.")
    if (not settings.care_hours or len(settings.care_hours) > 160
            or any(c in settings.care_hours for c in "<>")):
        errors.append("Provide plain-text care hours of up to 160 characters.")
    if not all(frappe.db.exists("DocType", name) for name in ("Patient", "Medical Department", clinical.ENCOUNTER)):
        return errors + ["Install the patient, department and encounter records before enabling care."]
    if not frappe.get_meta("Patient").has_field("sr_medical_department"):
        errors.append("Configure Patient Medical Department before routing patient calls.")
    if not identity.indexed():
        errors.append("Restore the Vobiz Patient phone indexes before enabling patient routing.")
    if not _account(service, company) or not _account(reviewer, company) or service == reviewer:
        errors.append("Select separate active service and review accounts with access to the care company.")
        return errors
    if "Physician" not in frappe.get_roles(reviewer):
        errors.append("Choose a Physician as the assigned care reviewer.")
    access = [("Patient", "read"), (clinical.ENCOUNTER, "read"), ("Issue", "create"), ("ToDo", "create")]
    if settings.care_repeat_enabled:
        access.append((clinical.ENCOUNTER, "create"))
        if not frappe.has_permission(clinical.ENCOUNTER, "write", user=reviewer):
            errors.append("The assigned reviewer needs write access to Patient Encounter drafts.")
        if not frappe.db.exists("SR Lead Source", "Vobiz") or not frappe.db.exists("SR Encounter Status", "Draft"):
            errors.append("Set up the Vobiz encounter source and Draft status for repeat requests.")
    if frappe.db.exists("DocType", actions.SHIPMENT):
        access.append((actions.SHIPMENT, "read"))
    if any(not frappe.has_permission(dt, operation, user=service) for dt, operation in access):
        errors.append("Check care service access to Patient, Patient Encounter, shipping, Issue and ToDo.")
    if (not all(frappe.has_permission(dt, "read", user=reviewer)
                for dt in ("Patient", clinical.ENCOUNTER, "Issue", "ToDo"))
            or not frappe.has_permission("ToDo", "write", user=reviewer)):
        errors.append("The reviewer needs Patient, Patient Encounter, Issue and ToDo read access and ToDo write access.")
    if settings.care_repeat_enabled or settings.care_playback_enabled:
        meta = frappe.get_meta(clinical.ENCOUNTER)
        needed = clinical.TABLES | set(clinical.PARENT_FIELDS) | {"sr_encounter_status"}
        if not meta.track_changes or not all(meta.has_field(field) for field in needed):
            errors.append("Verify medication fields and enable Patient Encounter change history.")
    return errors


@contextmanager
def _as_service(user):
    previous = frappe.session.user
    muted = frappe.flags.mute_messages
    try:
        frappe.flags.mute_messages = True
        frappe.set_user(user)
        yield
    finally:
        frappe.set_user(previous)
        frappe.flags.mute_messages = muted


def _valid(b, s):
    kind = b.get("type")
    direct = phone_routes.inbound_only(s)
    if direct and kind not in TRANSFER_EVENTS:
        return False
    if (kind not in FIELDS or (not direct and not s.care_company) or not s.company or b.get("company") != s.company
            or any(not _id(b.get(k)) for k in ROUTE)
            or not policy.is_number(b["number"]) or b["number"] == b["did"]
            or not policy.is_number(b["did"]) or not phone_routes.care_allowed(s, b)):
        return False
    enabled = s.browser_transfer_enabled if direct else s.care_enabled
    if kind not in FINAL_EVENTS and not (enabled and core.live(s) and policy.in_cohort(s, b["number"])):
        return False
    permitted = ROUTE.union(FIELDS[kind])
    if kind != "care_route":
        permitted.update(("session", "care_id"))
        if not _id(b.get("care_id")) or (kind != "care_end" and not _id(b.get("session"))):
            return False
    return not set(b).difference(permitted)


def _keys(b, s):
    route = policy.fingerprint(s.company, b["trunk"], b["sip_id"], b["room"])
    call = policy.fingerprint(s.company, b["call_id"])
    # Separate the session namespaces even if an operator changes modes mid-call.
    scope = ("transfer", frappe.local.site) if phone_routes.inbound_only(s) else (s.care_company,)
    binding = policy.fingerprint(route, call, b["number"], b["did"], *scope)
    return route, call, binding


def _resolve(number, s):
    try:
        return identity.resolve(number, s)
    except Exception:
        frappe.logger("ai_lead_funnel").warning("Patient identity lookup unavailable")
        return "neutral", None


def _patient_key(patient):
    return policy.fingerprint(patient.name, patient.get("sr_medical_department"))


def _session(b, s):
    """Lock the session before the patient, including on repeated route checks."""
    route, call, binding = _keys(b, s)
    direct = phone_routes.inbound_only(s)
    company, reviewer = (None, None) if direct else (s.care_company, s.care_reviewer)
    name = frappe.db.get_value(SESSION, {"route_key": route}, "name", for_update=True)
    if name:
        session = frappe.get_doc(SESSION, name, for_update=True)
        if (session.binding.partition(":")[0] != binding or session.call_key != call or session.company != s.company
                or (session.care_company or None) != company or session.callback_number != b["number"]
                or (session.reviewer or None) != reviewer):
            return None, None
        return session, None
    if b["type"] != "care_route":
        return None, None
    resolved = _resolve(b["number"], s)
    audience, patient = resolved
    if audience == "new_enquiry":
        if direct and not phone_routes.inbound_pipeline(s, b):
            return None, None
        return "new_enquiry", None
    if direct and not patient:
        return None, None
    if patient:
        # Two 64-character digests fit the existing 140-character Data field.
        # The call stays identifiable for cleanup if the patient changes later.
        binding += ":" + _patient_key(patient)
    session = frappe.get_doc(dict(
        doctype=SESSION, company=s.company, care_company=company, reviewer=reviewer,
        patient=patient.name if patient else None, audience=audience, callback_number=b["number"], did=b["did"],
        route_key=route, call_key=call, binding=binding, state="Routed",
    )).insert(ignore_permissions=True, set_name=secrets.token_hex(24))
    return session, resolved


def _end(session, reason):
    if reason not in END_REASONS:
        return BLOCKED
    if session.state == "Reserved":
        transfer.release(session, "Unavailable")
    state = session.state
    if state == "Transferring":
        state = "Unknown"
    elif state not in ("Transferred", "Awaiting answer", "Unknown"):
        state = "Ended"
    core.put(session, state=state, ended_at=frappe.utils.now_datetime(),
             hold_until=session.hold_until if state=="Awaiting answer" else None,
             disposition=session.disposition or reason, preview_until=None, plan_until=None,
             customer_address=session.customer_address if session.draft_encounter else None)
    return OK


def _opt_out(session, payload):
    from vobiz_click_to_call.services.safety import block_number

    if payload.get("confirmed") is not True:
        return BLOCKED
    if session.state == "Reserved":
        transfer.release(session, "Unavailable")
    block_number(phone_number=session.callback_number, reason="Do Not Call")
    core.put(session, disposition="opt_out", staff_only=1, preview_until=None, plan_until=None)
    return OK


def handle(b, s, replay=False):
    kind = b["type"]
    session, resolved = _session(b, s)
    if session == "new_enquiry":
        return dict(status="ok", audience=session)
    if not session:
        return BLOCKED
    if session.ended_at:
        return OK if kind == "care_end" and b.get("care_id") == session.name else BLOCKED
    if (kind not in FINAL_EVENTS
            and frappe.utils.now_datetime() - frappe.utils.get_datetime(session.creation) > timedelta(hours=2)):
        return BLOCKED
    if kind != "care_route" and b["care_id"] != session.name:
        return BLOCKED
    voice = policy.fingerprint(s.company, b["session"]) if b.get("session") else None
    starting = kind == "care_start" and session.state == "Routed" and bool(voice)
    if kind != "care_route" and not starting and (
            session.voice_session != voice or (not voice and kind != "care_end")):
        return BLOCKED
    patient = None
    if kind not in FINAL_EVENTS and session.audience == "existing_patient":
        audience, patient = resolved or _resolve(b["number"], s)
        if (audience != session.audience or not patient or patient.name != session.patient
                or session.binding.partition(":")[2] != _patient_key(patient)):
            if session.state == "Reserved":
                transfer.release(session, "Unavailable")
            core.put(session, staff_only=1, preview_until=None, plan_until=None)
            return BLOCKED
    if kind == "care_route":
        response = dict(status="ok", audience=session.audience, care_id=session.name)
        if patient:
            response.update(customer_type="existing_patient",
                            sr_medical_department=patient.get("sr_medical_department"))
        return response
    if starting:
        core.put(session, voice_session=voice, state="Connected", started_at=frappe.utils.now_datetime())
        return OK
    if kind == "care_start":
        return OK if session.state == "Connected" else BLOCKED
    if kind == "care_end":
        return _end(session, b.get("reason"))
    if kind == "care_opt_out":
        return _opt_out(session, b)
    if kind in FINAL_EVENTS:
        return transfer.transfer(session, None, s, b)
    if kind == "care_vobiz_execute":
        return transfer.execute_vobiz(session, patient, s, b)
    if kind in ("care_reserve", "care_transferring"):
        from . import vobiz_transfer
        if not vobiz_transfer.matches(s, b):
            return {"status": "unavailable", "reason": "method_mismatch"}
    if session.disposition or session.state not in ("Connected", "Reserved"):
        return BLOCKED
    if kind == "care_reserve":
        if b.get("reason") not in REASONS or type(b.get("refer_enabled")) is not bool:
            return BLOCKED
        if replay:
            # An earlier signed check cannot reserve a second agent after
            # the caller declined, disconnected or switched to a new reason.
            if session.reason != b["reason"]:
                return BLOCKED
            if session.state == "Connected" and session.assistance == "Unavailable":
                return transfer.UNAVAILABLE
            if session.state != "Reserved":
                return BLOCKED
        if b["reason"] in STAFF_ONLY:
            core.put(session, staff_only=1)
        return transfer.reserve(session, patient, s, b)
    if kind in ("care_decline", "care_transferring"):
        return transfer.transfer(session, patient, s, b)
    if session.state != "Connected" or not session.assistance:
        return BLOCKED
    if kind == "care_task":
        return actions.request_callback(session, patient, b, s)
    if not patient or session.staff_only:
        return BLOCKED
    if kind == "care_shipping":
        return actions.shipping(session) if session.reason == "shipment" else BLOCKED
    return actions.treatment(session, patient, b, s, replay)


def process(b, s):
    """Serialize signed events and redact responses from the sales audit log.

    A repeated grant cannot revive an ended session or a stale prescription.
    The only durable replay data is the signed request digest and result code.
    """
    direct = phone_routes.inbound_only(s)
    if b.get("type") == "care_route" and not direct and not s.care_enabled:
        # Livkit checks patient identity first, even on a sales-only installation.
        # A positive, ambiguous or unavailable patient lookup never becomes a lead.
        if (core.live(s) and set(b) == ROUTE and all(_id(b[k]) for k in ROUTE)
                and s.company and b["company"] == s.company
                and policy.in_cohort(s, b["number"]) and phone_routes.inbound_pipeline(s, b)
                and phone_routes.care_allowed(s, b) and identity.sales_allowed(s, b["number"])):
            return {"status": "ok", "audience": "new_enquiry"}
        return BLOCKED
    if not _valid(b, s):
        return BLOCKED
    key = "care-" + policy.fingerprint(s.company, b["event_id"])
    digest = policy.fingerprint(json.dumps(b, sort_keys=True))
    try:
        with frappe.cache.lock(frappe.cache.make_key(key), timeout=45, blocking_timeout=5):
            old = frappe.db.get_value(core.EVENT, {"event_id": key}, ["digest", "status"],
                                      as_dict=True, for_update=True)
            if old and old.digest != digest:
                return BLOCKED
            if old and old.status in ("review", "blocked"):
                return {"status": old.status}
            if old and old.status == "ok" and b["type"] in FINAL_EVENTS:
                return OK
            if not direct:
                if (not _account(s.care_service_user, s.care_company)
                        or s.care_service_user == s.care_reviewer):
                    return BLOCKED
                if b["type"] not in FINAL_EVENTS and (
                        not _account(s.care_reviewer, s.care_company)
                        or "Physician" not in frappe.get_roles(s.care_reviewer)):
                    return BLOCKED
            actor = nullcontext() if direct else _as_service(s.care_service_user)
            with actor:
                reply = handle(b, s, replay=bool(old))
                if not old:
                    frappe.get_doc(dict(
                        doctype=core.EVENT, event_id=key, digest=digest, kind=b["type"],
                        status=reply["status"], response="{}",
                    )).insert(ignore_permissions=True)
                frappe.db.commit()
            return reply
    except Exception:
        # A failed exact-copy check or task insert must also undo the draft,
        # assignment comments and any after-commit hooks. No clinical traceback.
        frappe.db.rollback()
        frappe.logger("ai_lead_funnel").warning("Care action requires review: %s", b["type"])
        return actions.REVIEW if b["type"] in {
            "care_confirm", "care_task", "care_preview", "care_prescription", "care_plan", "care_shipping",
        } else BLOCKED
