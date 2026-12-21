"""Reserve one eligible Vobiz browser agent. The published policy selects the carrier handoff."""
import json
import secrets
from datetime import timedelta

import frappe

from . import agents, core, phone_routes, policy

SESSION = "AI Care Session"
OK = {"status": "ok"}
BLOCKED = {"status": "blocked"}
UNAVAILABLE = {"status": "unavailable"}


def _leg(session):
    from vobiz_system_call.api import lifecycle

    mapping, log = lifecycle.lock_call(session.call_log)
    if (log.name != session.call_log or mapping.name != session.mapping
            or mapping.user != session.agent or log.user != session.agent
            or log.reference_doctype != "Patient" or log.reference_name != session.patient
            or log.direction != "Incoming" or not lifecycle.is_browser_call(log)
            or lifecycle.context(log).get("ai_care_session") != session.name):
        raise ValueError("Unverified care leg")
    return mapping, log


def release(session, outcome):
    from vobiz_system_call.api import lifecycle

    if session.state == "Reserved" or (session.state == "Transferring" and outcome == "Failed"):
        mapping, log = _leg(session)
        terminal = "Failed" if outcome == "Failed" else "Cancelled"
        lifecycle.finish_locked(mapping, log, "care-" + outcome.lower(), status=terminal)
    core.put(session, state="Connected", assistance=outcome, endpoint=None, hold_until=None)


def _allowed(mapping, patient, settings):
    from .care_identity import permitted
    if (not mapping.user or mapping.user in ("Guest", "Administrator")
            or not frappe.db.get_value("User", mapping.user, "enabled") or not permitted(patient, mapping.user)):
        return False
    if phone_routes.inbound_only(settings):
        return True
    return (mapping.user != settings.care_service_user
            and frappe.has_permission("Company", "read", doc=settings.care_company, user=mapping.user))


def _valid(session, patient, settings):
    from vobiz_system_call.api import lifecycle, settings as vsc

    if (not patient or not agents._enabled(settings) or not agents._timing_ok(settings)
            or frappe.utils.get_datetime(session.hold_until) <= frappe.utils.now_datetime()):
        return False
    cfg = vsc.get_settings()
    mapping, log = _leg(session)
    return (agents._browser_ready(cfg) and mapping.current_call_log == log.name
            and log.did_number == (session.get("did") or settings.business_did)
            and log.agent_number == session.endpoint and log.customer_number == session.callback_number
            and not lifecycle.context(log).get("browser_session_answered")
            and not lifecycle.has_browser_terminal_event(log)
            and mapping.availability_status == "Busy" and log.status not in lifecycle.TERMINAL
            and _allowed(mapping, patient, settings)
            and bool(session.endpoint)
            and agents._endpoint(mapping, patient.get("sr_medical_department"), cfg, patient) == session.endpoint)


def _reserved(session, settings, pipeline):
    return dict(status="reserved", reservation_id=session.reservation_id, pipeline=pipeline,
                **({"transfer_method": "vobiz_api"} if settings.get("inbound_transfer_method") == "Vobiz Transfer API" else {}),
                endpoint=session.endpoint, ring_seconds=int(settings.ring_seconds))


def reserve(session, patient, settings, payload):
    reason = payload["reason"]
    allowed = phone_routes.allowed_hashes(settings, payload)
    pipeline = patient.get("sr_medical_department") if patient else None
    if session.state == "Reserved":
        if (payload.get("refer_enabled") is True and reason == session.reason
                and (allowed is None or policy.fingerprint(session.endpoint) in allowed)
                and _valid(session, patient, settings)):
            return _reserved(session, settings, pipeline)
        release(session, "Unavailable")
    if session.state != "Connected":
        return BLOCKED
    core.put(session, reason=reason, assistance="Unavailable", preview_id=None, preview_until=None)
    if (not agents._pipeline(pipeline) or allowed == set() or reason == "identity" or payload.get("refer_enabled") is not True
            or not agents._enabled(settings) or not agents._timing_ok(settings)):
        return UNAVAILABLE

    from vobiz_click_to_call.api.inbound import patient_route_mappings
    from vobiz_click_to_call.api.call import mark_mapping_busy
    from vobiz_system_call.api import settings as vsc

    cfg = vsc.get_settings()
    if not agents._browser_ready(cfg):
        return UNAVAILABLE
    users = [row["user"] for row in patient_route_mappings(patient)
             if row.get("user") and row["user"] not in ("Guest", "Administrator")]
    info = None
    if payload.get("transfer_method") == "vobiz_api":
        from . import vobiz_client, vobiz_transfer
        try:
            info = vobiz_transfer.prepare(payload["sip_id"], session.callback_number, payload["did"])
        except vobiz_client.Unavailable as exc:
            return {"status": "unavailable", "reason": exc.reason}
    for mapping, endpoint in agents._available(users, pipeline, cfg, patient, allowed=allowed):
        if not _allowed(mapping, patient, settings):
            continue
        # Vobiz's own current_call_log lock also protects against manual
        # calls and sales reservations. No lead or CRM assignment is made.
        leg = frappe._dict(name=session.name, number=session.callback_number)
        log = agents._create_log(leg, mapping, endpoint, payload["did"], patient=patient)
        if info:
            vobiz_transfer.bind(log, mapping, info)
        mark_mapping_busy(mapping.name, log.name)
        core.put(session, state="Reserved", assistance="", agent=mapping.user, endpoint=endpoint,
                 mapping=mapping.name, call_log=log.name, reservation_id=secrets.token_hex(24),
                 hold_until=frappe.utils.now_datetime() + timedelta(seconds=int(settings.reservation_seconds)))
        return _reserved(session, settings, pipeline)
    return UNAVAILABLE


def execute_vobiz(session, patient, settings, payload):
    from . import vobiz_transfer

    if (session.state != "Transferring" or not session.reservation_id
            or payload.get("reservation_id") != session.reservation_id
            or not vobiz_transfer.selected(settings) or payload.get("transfer_method") != vobiz_transfer.METHOD):
        return BLOCKED
    if not _valid(session, patient, settings):
        return {"status": "transfer_failed", "reason": "reservation_expired"}
    return vobiz_transfer.execute(settings, *_leg(session))


def transfer(session, patient, settings, payload):
    kind = payload["type"]
    if not session.reservation_id or payload.get("reservation_id") != session.reservation_id:
        return BLOCKED
    if kind == "care_decline" and session.state == "Reserved":
        release(session, "Declined")
        return OK
    if kind == "care_transferring" and session.state == "Reserved":
        # Livkit signs one authorization basis for this reservation. Automatic
        # handoff never implies spoken consent for another action.
        automatic = payload.get("authorization") == "automatic" and "confirmed" not in payload
        spoken = payload.get("confirmed") is True and "authorization" not in payload
        if not (automatic or spoken):
            return BLOCKED
        if not _valid(session, patient, settings):
            release(session, "Unavailable")
            return UNAVAILABLE
        _, log = _leg(session)
        context = json.loads(log.request_json)
        context.update(ai_funnel_refer_at=frappe.utils.now(), ai_funnel_ring_seconds=int(settings.ring_seconds),
                       ai_funnel_transfer_authorization="automatic" if automatic else "spoken")
        frappe.db.set_value(agents.LOG, log.name, {
            "call_status": "browserCallStarted", "request_json": json.dumps(context),
        })
        core.put(session, state="Transferring", hold_until=frappe.utils.now_datetime()
                 + timedelta(seconds=int(settings.ring_seconds) + 15))
        return OK
    if session.state != "Transferring":
        return BLOCKED
    if kind == "care_transfer_failed" and payload.get("connected") is True:
        from vobiz_system_call.api import lifecycle

        _, log = _leg(session)
        if lifecycle.context(log).get("browser_session_answered"):
            core.put(session, state="Unknown", hold_until=None)
            return BLOCKED
        release(session, "Failed")
        return OK
    if kind == "care_transfer_unknown":
        core.put(session, state="Unknown", hold_until=None)
        return OK
    if kind == "care_transferred":
        # A carrier success can arrive before the browser's authenticated SDK event.
        # Keep the reservation and check local evidence once after the ringing window.
        core.put(session, state="Awaiting answer", hold_until=frappe.utils.now_datetime()
                 + timedelta(seconds=int(settings.ring_seconds) + 15))
        _check_answer(session)
        return OK
    return BLOCKED


def _check_answer(session, *, final=False):
    from vobiz_system_call.api import lifecycle, settings as vsc

    try:
        mapping, log = _leg(session)
    except (ValueError, frappe.PermissionError, frappe.DoesNotExistError):
        # A changed mapping must not stop the scheduler from settling other sessions.
        core.put(session, state="Unknown", hold_until=None)
        return
    details = lifecycle.context(log)
    if (not details.get("ai_funnel_refer_at") or not session.endpoint or not agents.unique_browser(mapping)
            or not session.get("did") or log.did_number != session.did or log.customer_number != session.callback_number
            or log.agent_number != session.endpoint
            or not agents._pipeline(mapping.get("pipeline"))
            or session.binding.partition(":")[2] != policy.fingerprint(session.patient, mapping.pipeline)
            or vsc.get_profile_endpoint_uri(mapping.as_dict(), vsc.get_settings()) != session.endpoint
            or (mapping.current_call_log and mapping.current_call_log != log.name)):
        core.put(session, state="Unknown", hold_until=None)
    elif agents.browser_answered(mapping, log, details):
        if log.status not in lifecycle.TERMINAL:
            values = {"status": "Connected"}
            if not log.answer_time and log.get("modified") and not lifecycle.has_browser_terminal_event(log):
                values["answer_time"] = log.modified
            frappe.db.set_value(agents.LOG, log.name, values)
        core.put(session, state="Transferred", hold_until=None)
    elif final:
        core.put(session, state="Unknown", hold_until=None)


def sweep():
    """Local cleanup only. A missing transfer result never releases an active leg."""
    now = frappe.utils.now_datetime()
    for name in frappe.get_all(SESSION, filters={"hold_until": ["<=", now]},
                               pluck="name", order_by="hold_until asc", limit_page_length=50):
        session = frappe.get_doc(SESSION, name, for_update=True)
        if not session.hold_until or frappe.utils.get_datetime(session.hold_until) > now:
            continue
        if session.state == "Reserved":
            release(session, "Unavailable")
        elif session.state == "Awaiting answer":
            _check_answer(session, final=True)
        elif session.state == "Transferring":
            core.put(session, state="Unknown", hold_until=None)
