"""ERP side of an authenticated Livkit handoff. No public RPCs in this module.

The API owns the funnel/attempt lock and verifies call identity. Acquire further
locks in reservation -> Vobiz mapping -> call log order. Assign only after
both the transfer acknowledgement and evidence from the matching human leg.
"""
from __future__ import annotations

import json
import re
import secrets
from datetime import timedelta

import frappe

from .policy import is_number, fingerprint
from . import phone_routes

RESERVATION = "AI Agent Reservation"
ATTEMPT = "AI Lead Attempt"
LOG = "Vobiz Call Log"
RULE = "New Assignement System Rule"
SIP = re.compile(r"sip:([A-Za-z0-9_.-]{1,100})@([A-Za-z0-9.-]+(?::[0-9]{1,5})?)")
UUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
IN_FLIGHT = {"Transferring", "Unknown"}
ANSWER_CONFLICT = "Conflicting browser answer"
END_UNVERIFIED = "Browser end unverified. Check the carrier record."
CDR_DELAY = timedelta(seconds=30)
AWAITING = "Awaiting connection"
REVIEW = "Review needed"


def _set(doc, **values):
    frappe.db.set_value(doc.doctype, doc.name, values)
    doc.update(values)


def _enabled(cfg):
    return bool(cfg.enabled and not cfg.paused and not cfg.shadow_mode and cfg.browser_transfer_enabled)


def _timing_ok(cfg):
    ring, hold = int(cfg.ring_seconds or 0), int(cfg.reservation_seconds or 0)
    return 3 <= ring <= 60 and 10 <= hold <= 180 and ring < hold


def _browser_ready(cfg):
    from vobiz_system_call.api import settings as vsc

    return (vsc.is_enabled(cfg) and cfg.get("enable_cdr_sync")
            and vsc.device_enabled(vsc.CALL_DEVICE_BROWSER_SOFTPHONE, cfg))


def preflight(settings):
    """Validate local routing dependencies without contacting any provider."""
    if not settings.browser_transfer_enabled:
        return []
    from vobiz_system_call.api import settings as vsc

    errors = []
    if settings.get("inbound_transfer_method") == "Vobiz Transfer API":
        from . import vobiz_transfer
        errors.extend(vobiz_transfer.preflight())
    direct = phone_routes.inbound_only(settings)
    routes = phone_routes.rows(settings)
    pools = {r.get("assignment_rule") or settings.assignment_rule for r in routes
             if not direct or r.get("direction") == phone_routes.INBOUND}
    if not routes and (not direct or settings.inbound_pipeline):
        pools = {settings.assignment_rule}
    if any(not rule or not frappe.db.exists(RULE, rule) for rule in pools):
        errors.append("Select an assignment rule for each sales route or choose a default agent pool.")
    if not _timing_ok(settings):
        errors.append("Use 3–60 seconds for ringing and a longer reservation of 10–180 seconds.")
    if not _browser_ready(vsc.get_settings()):
        errors.append("Enable Vobiz, Browser Softphone and CDR sync before transferring calls.")
    return errors


def _pipeline(value):
    # Never treat a missing mapping as a wildcard. Use Python equality as
    # the final check because database collations can ignore case or spaces.
    return isinstance(value, str) and bool(value.strip()) and value == value.strip()


def _candidates(funnel, settings, attempt):
    from new_assignement_system.engine.eligibility import get_candidate_agents
    from new_assignement_system.engine.service import evaluate_assignment_readiness, get_settings

    # Explicit pool, independent of automatic CRM assignment rules. The NAS
    # service applies team, session, shift, role, pipeline and capacity checks.
    rule = frappe.get_doc(RULE, phone_routes.pool(settings, attempt))
    lead = frappe.get_doc("CRM Lead", funnel.lead, for_update=True).as_dict()
    pipeline = lead.get("sr_lead_pipeline")
    # Phone leads can still be awaiting duplicate checks after the AI answers.
    # Do not offer a transfer that the CRM would be unable to assign.
    if (not _pipeline(pipeline) or (attempt.get("sr_lead_pipeline") and attempt.sr_lead_pipeline != pipeline)
            or not evaluate_assignment_readiness(lead, get_settings())[0]):
        return [], pipeline
    if rule.get("pipeline") and pipeline not in re.split(r"\s*[,\n]\s*", rule.pipeline.strip()):
        return [], pipeline
    if rule.get("target_pipeline") and rule.target_pipeline != pipeline:
        return [], pipeline
    users = [r.agent for r in get_candidate_agents(rule, lead)
             if r.agent and r.agent not in {"Guest", "Administrator"}]
    if settings.prefer_previous and funnel.previous_agent in users:
        users.remove(funnel.previous_agent)
        users.insert(0, funnel.previous_agent)
    return users, pipeline


def unique_browser(mapping):
    """An endpoint shared by two enabled agent logins cannot identify the human."""
    return bool(mapping.browser_softphone_username and not frappe.db.exists("Vobiz User Mapping", {
        "browser_softphone_username": mapping.browser_softphone_username, "enabled": 1,
        "name": ["!=", mapping.name],
    }))


def _endpoint(mapping, pipeline, cfg, patient=None):
    from vobiz_click_to_call.api.console import is_agent_console_online
    from vobiz_click_to_call.services.queue_sources import queue_includes
    from vobiz_click_to_call.services.safety import get_working_hours_block_reason
    from vobiz_system_call.api import lifecycle, settings as vsc

    # The database filter may be case-insensitive. Check the locked row on
    # both reservation and revalidation, including patient-specific routes.
    if not _pipeline(pipeline) or mapping.get("pipeline") != pipeline:
        return None
    if patient is not None:
        from vobiz_click_to_call.services.patient_routing import patient_matches_mapping

        if (pipeline != patient.get("sr_medical_department")
                or not queue_includes(mapping.queue_source, "Patient")
                or not patient_matches_mapping(patient, mapping)):
            return None
    elif not queue_includes(mapping.queue_source, "CRM Lead"):
        return None
    if (not mapping.enabled or not mapping.browser_softphone_enabled
            or not mapping.browser_softphone_username
            or vsc.get_call_device(cfg, mapping) != vsc.CALL_DEVICE_BROWSER_SOFTPHONE
            or get_working_hours_block_reason(mapping.as_dict())
            or not lifecycle.presence(mapping.user) or not is_agent_console_online(mapping.user)):
        return None
    endpoint = vsc.get_profile_endpoint_uri(mapping.as_dict(), cfg)
    match = SIP.fullmatch(endpoint or "")
    if (match and match[1] == mapping.browser_softphone_username and re.search("[a-zA-Z]", match[1])
            and match[2] == vsc.get_browser_softphone_registrar(cfg) and unique_browser(mapping)):
        return endpoint
    return None


def _try_lock_mapping(lifecycle, user):
    """Older Vobiz versions expose a blocking lock_mapping(user) only."""
    if hasattr(lifecycle, "MappingLockBusy"):
        try:
            return lifecycle.lock_mapping(user, nowait=True)
        except lifecycle.MappingLockBusy:
            return None
    # Acquire the same row non-blockingly first so an agent already taking
    # another call cannot stall the voice worker. Skip ambiguous mappings.
    matches = frappe.get_all("Vobiz User Mapping", filters={"user": user, "enabled": 1},
                             pluck="name", limit_page_length=2)
    if len(matches) != 1 or not frappe.db.get_value(
            "Vobiz User Mapping", matches[0], "name", for_update=True, skip_locked=True):
        return None
    return lifecycle.lock_mapping(user)


def _available(users, pipeline, cfg, patient=None, *, allowed=None):
    from vobiz_system_call.api import lifecycle, settings as vsc

    if not users or not _pipeline(pipeline) or allowed == set():
        return
    # Filter busy mappings before locking. Recheck the authoritative mapping
    # under a NOWAIT lock shared with inbound calls and manual browser dials.
    candidates = frappe.get_all("Vobiz User Mapping", filters={
        "user": ["in", users], "enabled": 1, "browser_softphone_enabled": 1,
        "availability_status": "Available", "accept_calls": 1,
        "current_call_log": ["is", "not set"],
        "pipeline": pipeline,
    }, fields=["user", "browser_softphone_username", "browser_softphone_endpoint_uri"], limit_page_length=0)
    # Skip unrelated browsers before taking locks. The locked row is checked
    # again below to catch a changed login or route while selecting the agent.
    ready = {row.user for row in candidates if allowed is None
             or fingerprint(vsc.get_profile_endpoint_uri(row, cfg)) in allowed}
    for user in users:
        if user not in ready:
            continue
        mapping = _try_lock_mapping(lifecycle, user)
        if not mapping:
            continue
        if (mapping.user != user or mapping.current_call_log or not mapping.accept_calls
                or mapping.availability_status != "Available"
                or frappe.db.exists(RESERVATION, {"active_key": user})):
            continue
        endpoint = _endpoint(mapping, pipeline, cfg, patient)
        if endpoint and (allowed is None or fingerprint(endpoint) in allowed):
            lifecycle.assert_available(mapping)
            yield mapping, endpoint


def _create_log(attempt, mapping, endpoint, did, patient=None):
    from vobiz_system_call.api.settings import CALL_DEVICE_BROWSER_SOFTPHONE

    # From the browser's perspective the transferred leg is incoming. The
    # existing get_incoming_call validates mapping, DID and reference_route.
    data = {
        "doctype": LOG, "call_key": "AIF-" + secrets.token_hex(20),
        "source_app": "vobiz_click_to_call", "user": mapping.user,
        "direction": "Incoming", "status": "Ringing", "call_status": "funnel-reserved",
        "customer_number": attempt.number, "normalized_customer_number": attempt.number,
        "agent_number": endpoint, "from_number": attempt.number, "to_number": did,
        "did_number": did, "normalized_did": did, "caller_id": did,
        "callback_token": secrets.token_urlsafe(32), "start_time": frappe.utils.now(),
        "recording_status": "Not Started", "cdr_sync_status": "Not Synced",
        "request_json": json.dumps({
            "source": "vobiz_system_call", "call_device": CALL_DEVICE_BROWSER_SOFTPHONE,
            **({"reference_route": "patient", "ai_care_session": attempt.name}
               if patient else {"reference_route": "crm_lead", "ai_lead_funnel_attempt": attempt.name}),
        }),
    }
    if patient:
        data.update(reference_doctype="Patient", reference_name=patient.name, patient=patient.name)
    else:
        data.update(reference_doctype="CRM Lead", reference_name=attempt.lead, crm_lead=attempt.lead)
    # Vobiz matches inbound hangups by sip_call_id or call_uuid. The original
    # Voice AI dialog ends separately and must never identify this browser leg.
    return frappe.get_doc(data).insert(ignore_permissions=True)


def _same_call(funnel, attempt):
    return (funnel.current_attempt == attempt.name and attempt.funnel == funnel.name
            and attempt.lead == funnel.lead and bool(attempt.call_id and attempt.answered_at))


def _locked(funnel, attempt):
    if not attempt.get("reservation"):
        return None
    res = frappe.get_doc(RESERVATION, attempt.reservation, for_update=True)
    if (res.funnel != funnel.name or res.attempt != attempt.name or res.lead != funnel.lead
            or res.call_log != attempt.call_log or res.agent != attempt.agent):
        frappe.throw("Reservation does not belong to this call.", frappe.PermissionError)
    return res


def _leg(res):
    from vobiz_system_call.api import lifecycle

    mapping, log = lifecycle.lock_call(res.call_log)
    if (log.name != res.call_log or mapping.name != res.mapping
            or mapping.user != res.agent or log.user != res.agent
            or log.reference_doctype != "CRM Lead" or log.reference_name != res.lead
            or log.direction != "Incoming" or not lifecycle.is_browser_call(log)
            or lifecycle.context(log).get("reference_route") != "crm_lead"
            or lifecycle.context(log).get("ai_lead_funnel_attempt") != res.attempt):
        frappe.throw("Unverified browser call.", frappe.PermissionError)
    return mapping, log


def _settle(res, attempt, result):
    from vobiz_system_call.api import lifecycle

    mapping, log = _leg(res)
    terminal = {"Failed": "Failed", "Expired": "Cancelled", "Released": "Completed"}[result]
    # finish_locked preserves terminal results and releases only a matching
    # current_call_log. Late delivery must never clear a newer call.
    lifecycle.finish_locked(mapping, log, "funnel-" + result.lower(), status=terminal)
    _set(res, status=result, active_key=None, expires_at=None, release_reason="Browser leg " + result.lower())
    if result != "Released":
        _set(attempt, transfer_status=result)


def _other_owner(attempt, provider_uuid):
    return (frappe.db.exists(LOG, {"call_uuid": provider_uuid, "name": ["!=", attempt.call_log]})
            or frappe.db.exists(ATTEMPT, {"provider_uuid": provider_uuid, "name": ["!=", attempt.name]}))


def bind_provider(funnel, attempt, provider_uuid):
    """Bind a verified provider identifier from the authenticated ERP gateway."""
    from vobiz_system_call.api import lifecycle

    if (not _same_call(funnel, attempt) or not isinstance(provider_uuid, str)
            or not UUID.fullmatch(provider_uuid)
            or provider_uuid in {attempt.call_id, attempt.get("sip_id")}
            or attempt.get("provider_uuid") not in ("", None, provider_uuid)):
        return False
    res = _locked(funnel, attempt)
    if not res or res.status not in IN_FLIGHT | {"Transferred"} or res.active_key != res.agent:
        return False
    mapping, log = _leg(res)
    if (mapping.current_call_log != log.name or log.status in lifecycle.TERMINAL
            or (log.call_uuid and log.call_uuid != provider_uuid)
            or _other_owner(attempt, provider_uuid)):
        return False
    if not log.call_uuid:
        frappe.db.set_value(LOG, log.name, "call_uuid", provider_uuid)
        # One request when the signed gateway first binds the UUID. Subsequent
        # sweeps consume local Vobiz state, without duplicating its CDR worker.
        lifecycle.enqueue_reconcile(log.name)
    if not attempt.provider_uuid:
        _set(attempt, provider_uuid=provider_uuid)
    return True


def _still_reserved(res, funnel, attempt, settings, cfg):
    from vobiz_system_call.api import lifecycle

    if (not phone_routes.pool(settings, attempt) or not _timing_ok(settings) or attempt.get("ended_at")
            or frappe.utils.get_datetime(res.expires_at) <= frappe.utils.now_datetime()):
        return False
    users, pipeline = _candidates(funnel, settings, attempt)
    if res.agent not in users or res.get("lead_pipeline") != pipeline or not _browser_ready(cfg):
        return False
    mapping, log = _leg(res)
    return (res.active_key == res.agent and mapping.current_call_log == res.call_log
            and log.did_number == (attempt.get("did") or settings.get("business_did"))
            and log.customer_number == attempt.number and log.agent_number == res.endpoint
            and mapping.availability_status == "Busy" and log.status not in lifecycle.TERMINAL
            and not lifecycle.context(log).get("browser_session_answered")
            and not lifecycle.has_browser_terminal_event(log)
            and _endpoint(mapping, pipeline, cfg) == res.endpoint)


def reserve(funnel, attempt, settings, *, allowed=None, via_api=False):
    from . import core

    if (not _enabled(settings) or not _same_call(funnel, attempt) or attempt.get("ended_at")
            or funnel.state != "Connected"
            or not core.recheck(funnel.name)):
        return {"status": "blocked"}
    did = attempt.get("did") or settings.get("business_did")
    if (not phone_routes.pool(settings, attempt) or not _timing_ok(settings)
            or allowed == set() or not is_number(did) or not is_number(attempt.number) or did == attempt.number):
        return {"status": "unavailable"}

    from vobiz_click_to_call.api.call import mark_mapping_busy
    from vobiz_system_call.api import settings as vsc

    cfg = vsc.get_settings()
    if not _browser_ready(cfg):
        return {"status": "unavailable"}
    res = _locked(funnel, attempt)
    if res:
        if res.status != "Reserved":
            return {"status": "unavailable"}
        if ((allowed is not None and fingerprint(res.endpoint) not in allowed)
                or not _still_reserved(res, funnel, attempt, settings, cfg)):
            _settle(res, attempt, "Expired")
            return {"status": "unavailable"}
    else:
        users, pipeline = _candidates(funnel, settings, attempt)
        if via_api:
            from . import vobiz_client, vobiz_transfer
            try:
                info = vobiz_transfer.prepare(attempt.get("sip_id"), attempt.number, did)
            except vobiz_client.Unavailable as exc:
                return {"status": "unavailable", "reason": exc.reason}
        selected = next(_available(users, pipeline, cfg, allowed=allowed), None)
        if not selected:
            return {"status": "unavailable"}
        mapping, endpoint = selected
        log = _create_log(attempt, mapping, endpoint, did)
        if via_api:
            vobiz_transfer.bind(log, mapping, info)
        res = frappe.get_doc({
            "doctype": RESERVATION, "funnel": funnel.name, "lead": funnel.lead,
            "attempt": attempt.name, "agent": mapping.user, "mapping": mapping.name,
            "lead_pipeline": pipeline,
            "call_log": log.name, "endpoint": endpoint, "active_key": mapping.user,
            "status": "Reserved", "expires_at": frappe.utils.now_datetime()
            + timedelta(seconds=int(settings.reservation_seconds)),
        }).insert(ignore_permissions=True)
        mark_mapping_busy(mapping.name, log.name)
        _set(attempt, reservation=res.name, agent=res.agent, call_log=log.name, transfer_status="Reserved")
    return {"status": "reserved", **({"transfer_method": "vobiz_api"} if via_api else {}),
            "reservation_id": res.name, "endpoint": res.endpoint,
            "pipeline": res.lead_pipeline, "ring_seconds": int(settings.ring_seconds)}


def execute_vobiz(funnel, attempt, settings, payload):
    from vobiz_system_call.api import settings as vsc
    from . import core, vobiz_transfer

    if (not _same_call(funnel, attempt) or attempt.direction != "Inbound"
            or not vobiz_transfer.selected(settings) or payload.get("transfer_method") != vobiz_transfer.METHOD
            or not attempt.reservation or payload.get("reservation_id") != attempt.reservation
            or not _enabled(settings) or attempt.transfer_status != "Transferring"):
        return {"status": "blocked"}
    res = _locked(funnel, attempt)
    if not res or res.status != "Transferring":
        return {"status": "blocked"}
    if (funnel.state != "Connected" or not core.recheck(funnel.name)
            or not _still_reserved(res, funnel, attempt, settings, vsc.get_settings())):
        return {"status": "transfer_failed", "reason": "reservation_expired"}
    return vobiz_transfer.execute(settings, *_leg(res))


def _confirmed_end(attempt, mapping, log):
    from vobiz_system_call.api import lifecycle

    if log.status not in lifecycle.TERMINAL:
        return False
    if attempt.provider_uuid and log.call_uuid == attempt.provider_uuid:
        return True
    if lifecycle.context(log).get("ai_vobiz"):
        from . import vobiz_transfer
        return vobiz_transfer.confirmed_end(attempt, mapping, log)
    return False


def transfer_event(funnel, attempt, payload):
    from . import core
    from vobiz_system_call.api import lifecycle, settings as vsc

    event = payload.get("type") or payload.get("event")
    if (not _same_call(funnel, attempt) or not payload.get("reservation_id")
            or payload["reservation_id"] != attempt.get("reservation")):
        return False
    res = _locked(funnel, attempt)
    if not res or res.get("release_reason") == ANSWER_CONFLICT:
        return False
    # A verified provider end can release the mapping while a delayed REFER
    # result is still unknown. Never reclaim or release it a second time.
    if (event == "transferred" and res.status == "Released" and not res.active_key
            and attempt.transfer_status == "Unknown"
            and not attempt.get("ended_at")):
        mapping, log = _leg(res)
        if mapping.current_call_log or not _confirmed_end(attempt, mapping, log):
            return False
        _set(res, ownership_status=AWAITING)
        _set(attempt, transfer_status="Transferred")
        accepted = _confirm_owner(funnel, attempt, res, mapping, log)
        _queue(res.name)
        return accepted
    if res.active_key != res.agent:
        return False
    if event == "transferring" and res.status == "Reserved":
        cfg = core.settings()
        if (not _enabled(cfg) or funnel.state != "Connected" or not core.recheck(funnel.name)
                or not _still_reserved(res, funnel, attempt, cfg, vsc.get_settings())):
            cancel_pending(funnel, attempt)
            return False
        _set(res, status="Transferring", expires_at=frappe.utils.now_datetime()
             + timedelta(seconds=int(cfg.ring_seconds) + 15))
        _set(attempt, transfer_status="Transferring")
        # The incoming browser leg is now being issued. Vobiz must not run
        # its unissued-startup timeout while a REFER result is outstanding.
        _, log = _leg(res)
        context = lifecycle.context(log)
        context.update(ai_funnel_refer_at=frappe.utils.now(), ai_funnel_ring_seconds=int(cfg.ring_seconds))
        frappe.db.set_value(LOG, res.call_log, {"call_status": "browserCallStarted",
                                               "request_json": json.dumps(context)})
        return True
    if event == "transfer_failed" and res.status in IN_FLIGHT | {"Reserved"}:
        _, log = _leg(res)
        if lifecycle.context(log).get("browser_session_answered"):
            _set(res, status="Unknown", expires_at=None, release_reason=ANSWER_CONFLICT)
            _set(attempt, transfer_status="Unknown")
            return True
        _settle(res, attempt, "Failed")
        return True
    if event == "transfer_unknown" and res.status == "Transferring":
        _set(res, status="Unknown", expires_at=None, release_reason="Verify provider outcome")
        _set(attempt, transfer_status="Unknown")
        return True
    if event != "transferred" or res.status not in IN_FLIGHT | {"Transferred"}:
        return False
    mapping, log = _leg(res)
    if res.status != "Transferred":
        if mapping.current_call_log != res.call_log and not (
                log.status in lifecycle.TERMINAL and not mapping.current_call_log):
            return False
        # REFER success is a transport acknowledgement. It must never produce
        # a synthetic SDK answer, answer_time, Connected log or CRM assignment.
        _set(res, status="Transferred", ownership_status=AWAITING)
        _set(attempt, transfer_status="Transferred")
    return _confirm_owner(funnel, attempt, res, mapping, log)


def _ownership_review(res, note):
    from . import core

    _set(res, ownership_status=REVIEW, ownership_note=note)
    core.audit("Ownership review", "Error", res.funnel, res.attempt, error=note)


def _provider_answer(attempt, res, log, context):
    """Read an already synced, authenticated, exact browser CDR. No provider polling."""
    uuid = attempt.get("provider_uuid")
    if (not uuid or not UUID.fullmatch(uuid) or log.call_uuid != uuid
            or uuid in {attempt.call_id, attempt.get("sip_id")} or _other_owner(attempt, uuid)
            or log.get("cdr_sync_status") != "Synced" or not log.get("end_time")):
        return
    try:
        record = json.loads(frappe.db.get_value(LOG, log.name, "cdr_json", for_update=True) or "{}")
        ring = int(context.get("ai_funnel_ring_seconds") or 0)
        if not isinstance(record, dict) or not 3 <= ring <= 60:
            return
        candidate = dict(uuid=uuid, did=log.did_number, endpoint=res.endpoint, ring=ring,
                         refer=frappe.utils.get_datetime(context["ai_funnel_refer_at"]),
                         answer=None, end=frappe.utils.get_datetime(log.end_time))
        return _verified_cdr(candidate, record.get("matched_cdr"))
    except (ValueError, TypeError, KeyError, OverflowError):
        return


def browser_answered(mapping, log, context):
    """Shared sales and care evidence. A terminal event or REFER alone is not an answer."""
    from vobiz_system_call.api import lifecycle

    return (context.get("browser_session_answered") is True
            and context.get("browser_terminal_event") not in {"failed", "onCallFailed"}
            and ((mapping.current_call_log == log.name and log.status not in lifecycle.TERMINAL
                  and log.call_status in {"browser-audio-connected", "browser-ended-pending-provider"})
                 or (log.status == "Completed" and not mapping.current_call_log)))


def _confirm_owner(funnel, attempt, res, mapping, log):
    """Called under the reservation/mapping/log locks in either event order."""
    from . import core
    from vobiz_system_call.api import lifecycle, settings as vsc

    if res.get("ownership_status") != AWAITING:
        return res.get("ownership_status") != "Skipped"
    if (not _same_call(funnel, attempt) or attempt.transfer_status != "Transferred"
            or res.status not in {"Transferred", "Released"} or attempt.get("ended_at")
            or attempt.status in {"Ended", "Cancelled", "Technical"}
            or funnel.state not in {"Connected", "Transferred", "Unknown"}
            or not core.recheck(funnel.name)):
        _set(res, ownership_status="Skipped", ownership_note="Lead or attempt no longer eligible.")
        return False
    lead = frappe.db.get_value("CRM Lead", res.lead, ["sr_lead_pipeline", "lead_owner"],
                               as_dict=True, for_update=True)
    pipeline = res.get("lead_pipeline")
    data = lifecycle.context(log)
    did = attempt.get("did") or core.settings().get("business_did")
    if (not lead or not _pipeline(pipeline) or lead.sr_lead_pipeline != pipeline
            or mapping.get("pipeline") != pipeline or not data.get("ai_funnel_refer_at")
            or (mapping.current_call_log != log.name and
                (mapping.current_call_log or log.status not in lifecycle.TERMINAL))
            or not unique_browser(mapping) or log.agent_number != res.endpoint or log.customer_number != attempt.number
            or not is_number(did) or log.did_number != did
            or vsc.get_profile_endpoint_uri(mapping.as_dict(), vsc.get_settings()) != res.endpoint):
        _ownership_review(res, "Verify lead pipeline, mapped agent and browser route.")
        return True
    # The incoming SDK marks request_json on an authenticated onCallAnswered.
    # A generic Connected status, the customer answer, a UUID or a disposition
    # alone cannot identify the human who answered.
    browser = browser_answered(mapping, log, data)
    if not browser and not _provider_answer(attempt, res, log, data):
        if log.get("cdr_sync_status") == "Synced" or (res.status == "Released" and not attempt.provider_uuid):
            _ownership_review(res, "No verified answer for this agent and browser call.")
        elif res.status == "Released" and not res.get("ownership_note"):
            # A signed end event may precede the independently synced CDR.
            _set(res, ownership_note="Call ended. Awaiting verified provider answer.")
        return True

    if browser and log.status not in lifecycle.TERMINAL:
        values = {"status": "Connected"}
        if lifecycle.has_browser_terminal_event(log):
            values["call_status"] = "browser-ended-pending-provider"
        elif not log.answer_time:
            # Incoming browser callbacks record the SDK marker and modification
            # time, but leave answer_time blank. Never substitute the REFER time.
            values["answer_time"] = log.get("modified") or frappe.utils.now()
        frappe.db.set_value(LOG, log.name, values)

    if lead.lead_owner != res.agent:
        from new_assignement_system.engine.service import assign_lead

        # Assignment also updates team, task and load counters. Roll back all
        # of those together, preserving the confirmed telephony outcome.
        point = "aif_ownership"
        frappe.db.savepoint(point)
        try:
            result = assign_lead(res.lead, res.agent, reason="Confirmed browser handoff",
                                 triggered_by="AI Lead Funnel", ignore_permissions=True)
            assigned = (result.get("status") == "ok" and
                        frappe.db.get_value("CRM Lead", res.lead, "lead_owner", for_update=True) == res.agent)
        except Exception:
            assigned = False
        if not assigned:
            frappe.db.rollback(save_point=point)
            _ownership_review(res, "Human connected. Check the assignment rules and update Lead Owner.")
            return True
    _set(res, ownership_status="Assigned", ownership_note="Browser answer" if browser else "Verified provider CDR")
    _set(funnel, previous_agent=res.agent)
    core.sync(funnel)
    return True


def cancel_pending(funnel, attempt):
    """A stop may cancel an unused hold, never an active or uncertain bridge."""
    res = _locked(funnel, attempt) if attempt else None
    if res and res.status == "Reserved":
        _settle(res, attempt, "Expired")


def finish_call(funnel, attempt):
    """Only called with authenticated evidence of the human leg ending."""
    res = _locked(funnel, attempt) if attempt else None
    if res and res.status in IN_FLIGHT | {"Transferred"}:
        if res.get("ownership_status") == AWAITING:
            _confirm_owner(funnel, attempt, res, *_leg(res))
        _settle(res, attempt, "Released")
        _queue(res.name)


def verify_ended(funnel, attempt, outcome):
    """Manager recovery only, after an explicit end and carrier evidence check."""
    from vobiz_system_call.api import lifecycle

    if (not _same_call(funnel, attempt) or attempt.status in {"Ended", "Technical", "Cancelled"}
            or attempt.transfer_status not in {"Transferred", "Unknown"}
            or (attempt.transfer_status == "Transferred" and outcome != "human_completed")):
        frappe.throw("No corresponding unresolved handoff.")
    res = _locked(funnel, attempt)
    if not res or res.status not in {attempt.transfer_status, "Released"}:
        frappe.throw("The handoff has changed. Refresh and check the carrier record.")
    if res.status != "Released":
        _, log = _leg(res)
        if log.status not in lifecycle.TERMINAL and lifecycle.healthy_browser_call(log):
            frappe.throw("The browser still reports an active call. Verify it has ended before reconciling.")
        if outcome == "human_completed":
            finish_call(funnel, attempt)
        else:
            _settle(res, attempt, "Failed")
    return res


def _queue(name, *, check_end=False):
    def enqueue():
        try:
            job = "check_browser_end" if check_end else "reconcile"
            frappe.enqueue("ai_lead_funnel.agents." + job, reservation=name,
                           queue="default" if check_end else "short",
                           job_id="aif-agent-" + job + "-" + name, deduplicate=True)
        except Exception:
            # The durable log and reservation are picked up by the minute sweep.
            frappe.logger("ai_lead_funnel").warning("Pending browser reconciliation %s", name)
    frappe.db.after_commit.add(enqueue)


def on_call_change(doc, method=None):
    # Vobiz saves its call log before writing lead.status with db.set_value.
    # Defer the read so we see both halves of the same committed disposition.
    if not doc.name.startswith("AIF-") or not (
            doc.get("disposition_at") or doc.get("call_status") == "browser-audio-connected"
            or doc.get("cdr_sync_status") == "Synced"):
        return
    queue_for_log(doc.name)


def queue_for_log(name):
    reservation = frappe.db.get_value(RESERVATION, {"call_log": name}, "name")
    if reservation:
        _queue(reservation)


def _lock_chain(reservation):
    keys = frappe.db.get_value(RESERVATION, reservation, ["funnel", "attempt"], as_dict=True)
    if not keys:
        return
    funnel = frappe.get_doc("AI Lead Funnel", keys.funnel, for_update=True)
    attempt = frappe.get_doc(ATTEMPT, keys.attempt, for_update=True)
    if attempt.reservation != reservation:
        return
    return funnel, attempt, _locked(funnel, attempt)


def _browser_candidate(funnel, attempt, res, cfg, vobiz):
    """An SDK UUID is a lookup hint only. Require the exact routed browser session."""
    from vobiz_system_call.api import lifecycle, settings as vsc

    if (not _enabled(cfg) or not _browser_ready(vobiz) or not _same_call(funnel, attempt)
            or res.status != "Transferred" or res.active_key != res.agent
            or attempt.transfer_status != "Transferred" or attempt.provider_uuid
            or attempt.status in {"Ended", "Cancelled", "Technical"} or funnel.get("shadow")):
        return
    mapping, log = _leg(res)
    data = lifecycle.context(log)
    uuid = log.recording_call_uuid or ""
    did = attempt.get("did") or cfg.get("business_did")
    if (mapping.current_call_log != log.name or not mapping.browser_softphone_enabled
            or mapping.availability_status != "Busy" or log.status not in {"Ringing", "Connected"}
            or vsc.get_profile_endpoint_uri(mapping.as_dict(), vobiz) != res.endpoint
            or not SIP.fullmatch(res.endpoint) or log.agent_number != res.endpoint
            or log.customer_number != attempt.number or log.did_number != did
            or not is_number(did) or did == attempt.number or log.call_uuid
            or not UUID.fullmatch(uuid) or uuid in {attempt.call_id, attempt.get("sip_id")}
            or data.get("browser_session_answered") is not True or not lifecycle.has_browser_terminal_event(log)
            or log.call_status != "browser-ended-pending-provider"
            or not data.get("browser_terminal_at") or not data.get("ai_funnel_refer_at")
            or lifecycle.healthy_browser_call(log) or _other_owner(attempt, uuid)):
        return
    refer = frappe.utils.get_datetime(data["ai_funnel_refer_at"])
    end = frappe.utils.get_datetime(data["browser_terminal_at"])
    ring = int(data.get("ai_funnel_ring_seconds") or 0)
    if not 3 <= ring <= 60 or end < refer or end + CDR_DELAY > frappe.utils.now_datetime():
        return
    return dict(uuid=uuid, did=did, endpoint=res.endpoint, refer=refer, end=end,
                answer=frappe.utils.get_datetime(log.answer_time) if log.answer_time else None,
                ring=ring, log=log.name, agent=res.agent, attempt=attempt.name)


def _verified_cdr(candidate, response):
    """Require a single answered, ended browser record from the authenticated account."""
    from vobiz_system_call.api import lifecycle

    if not isinstance(response, dict):
        return
    row = response.get("data", response)
    if isinstance(row, list) and len(row) == 1:
        row = row[0]
    if not isinstance(row, dict):
        return
    ids = {row[k] for k in ("uuid", "call_uuid") if row.get(k)}
    states = {str(row[k]).lower() for k in ("status", "call_status") if row.get(k)}
    sources = {str(row[k]) for k in ("caller_id_number", "from") if row.get(k)}
    targets = {str(row[k]) for k in ("destination_number", "to") if row.get(k)}
    if (ids != {candidate["uuid"]} or not states or not states <= {"completed", "ended", "hangup"}
            or not sources or not sources <= {candidate["did"], candidate["did"].lstrip("+")}
            or not targets or not targets <= {candidate["endpoint"], candidate["endpoint"][4:]}):
        return
    started, answered, ended = [lifecycle.provider_datetime(row.get(k))
                                 for k in ("start_time", "answer_time", "end_time")]
    if (not all((started, answered, ended)) or not started <= answered <= ended
            or not -5 <= (started - candidate["refer"]).total_seconds() <= candidate["ring"] + 5
            or not -5 <= (answered - candidate["refer"]).total_seconds() <= candidate["ring"] + 5
            or (not candidate["answer"] and answered == ended)
            or (candidate["answer"] and abs((answered - candidate["answer"]).total_seconds()) > 30)
            or abs((ended - candidate["end"]).total_seconds()) > 30):
        return
    return row, answered, ended


def check_browser_end(reservation):
    """Single-use worker. Commit the claim before any authenticated provider read."""
    from . import core
    from vobiz_system_call.api import settings as vsc
    from vobiz_click_to_call.services import recovery_policy
    from vobiz_click_to_call.services.client import VobizClient

    chain = _lock_chain(reservation)
    if not chain:
        return
    funnel, attempt, res = chain
    if (res.status != "Transferred" or res.release_reason == END_UNVERIFIED
            or attempt.provider_uuid or not res.active_key):
        return
    cfg, vobiz = core.settings(), vsc.get_settings()
    try:
        candidate = _browser_candidate(*chain, cfg, vobiz)
    except (frappe.PermissionError, ValueError, TypeError):
        # A stale mapping or malformed terminal marker must not lead to a
        # fresh recovery job every minute.
        candidate = None
    # Durable even if Redis loses its cooldown, a worker dies or a second
    # scheduler enqueues the same reservation. Operators can still reconcile.
    _set(res, release_reason=END_UNVERIFIED, expires_at=None)
    if not candidate:
        return
    frappe.db.commit()
    evidence = None
    try:
        with recovery_policy.attempt(res.call_log, purpose="ai-funnel-browser-end") as allowed:
            if allowed:
                # Do not use lookup_cdr: it also searches by phone/date and
                # accepts matches on related UUIDs belonging to other legs.
                response = VobizClient(vobiz).retrieve_cdr(candidate["uuid"])
                evidence = _verified_cdr(candidate, response)
    except Exception:
        # Do not copy provider exceptions, headers or customer data into logs.
        frappe.logger("ai_lead_funnel").warning("Browser CDR unavailable for %s", reservation)
    if not evidence:
        return
    chain = _lock_chain(reservation)
    if (not chain or chain[2].release_reason != END_UNVERIFIED
            or _browser_candidate(*chain, core.settings(), vsc.get_settings()) != candidate):
        return
    funnel, attempt, res = chain
    row, answered, ended = evidence
    _set(attempt, provider_uuid=candidate["uuid"])
    frappe.db.set_value(LOG, res.call_log, {"call_uuid": candidate["uuid"], "end_time": ended})
    finish_call(funnel, attempt)
    # Keep a minimal record of the exact evidence. No recording URLs or raw response.
    keys = ("uuid", "call_uuid", "status", "call_status", "start_time", "answer_time", "end_time",
            "caller_id_number", "from", "destination_number", "to")
    frappe.db.set_value(LOG, res.call_log, {
        "answer_time": answered, "duration": (ended - answered).total_seconds(),
        "cdr_sync_status": "Synced", "cdr_synced_at": frappe.utils.now(),
        "cdr_json": json.dumps({"matched_cdr": {k: row[k] for k in keys if row.get(k)}}, default=str),
    })
    core.audit("Browser CDR verified", "Done", funnel.name, attempt.name)


def reconcile(reservation):
    from . import core

    chain = _lock_chain(reservation)
    if not chain:
        return
    funnel, attempt, res = chain
    if res.status == "Reserved":
        if frappe.utils.get_datetime(res.expires_at) <= frappe.utils.now_datetime():
            _settle(res, attempt, "Expired")
        return
    if res.get("ownership_status") == AWAITING:
        _confirm_owner(funnel, attempt, res, *_leg(res))
    if res.status in IN_FLIGHT | {"Transferred"}:
        mapping, log = _leg(res)
        due = bool(res.expires_at and frappe.utils.get_datetime(res.expires_at) <= frappe.utils.now_datetime())
        if res.status == "Transferring":
            if not due:
                return
            # Missing REFER callback. Do not infer a successful or failed
            # handoff from the customer leg, browser timeout or a final CDR.
            _set(res, status="Unknown", expires_at=None, release_reason="Missing transfer result")
            _set(attempt, transfer_status="Unknown")
            if attempt.name == funnel.current_attempt:
                core.complete(funnel, attempt, "unknown")
        if not _confirmed_end(attempt, mapping, log):
            if due and res.expires_at:
                _set(res, expires_at=None, release_reason="Awaiting confirmed call end")
            return
        _settle(res, attempt, "Released")
    if res.status != "Released" or attempt.transfer_status != "Transferred":
        return
    if res.get("ownership_status") != "Assigned":
        # Leave unresolved handoffs visible for staff. Do not infer an answer
        # from a disposition or promote an unverified previous agent.
        return
    if (attempt.disposition or funnel.current_attempt != attempt.name
            or attempt.status in {"Ended", "Cancelled", "Technical"}):
        # A later human correction writes lead.status directly. Re-evaluate
        # stop conditions without counting or completing the old call again.
        core.recheck(funnel.name)
        return
    row = frappe.db.get_value(LOG, res.call_log, [
        "user", "reference_name", "reference_doctype", "disposition_at", "disposition_by",
        "disposition", "follow_up_datetime",
    ], as_dict=True, for_update=True)
    if (not row or row.reference_doctype != "CRM Lead" or row.reference_name != res.lead
            or row.user != res.agent or row.disposition_by != res.agent or not row.disposition_at):
        return
    status = frappe.db.get_value("CRM Lead", res.lead, "status", for_update=True)
    if status in {"Select Option", "Agent Not Available", None, ""} and not row.disposition:
        _set(res, release_reason="Awaiting agent disposition")
        return
    core.human_outcome(funnel.name, attempt.name, res.agent, row.disposition or status,
                       callback_at=row.follow_up_datetime)


def sweep():
    """Recover missed after-commit jobs, expired holds and provider CDR updates."""
    names = frappe.db.sql("""
        SELECT r.name FROM `tabAI Agent Reservation` r
        JOIN `tabAI Lead Attempt` a ON a.name = r.attempt
        JOIN `tabAI Lead Funnel` f ON f.name = r.funnel
        JOIN `tabVobiz Call Log` l ON l.name = r.call_log
        WHERE (r.active_key IS NOT NULL AND r.expires_at <= %s)
           OR (r.ownership_status=%s AND r.status IN ('Transferred','Released')
               AND a.transfer_status='Transferred' AND f.current_attempt=a.name
               AND l.modified>=r.modified
               AND (l.call_status IN ('browser-audio-connected','browser-ended-pending-provider')
                    OR l.cdr_sync_status='Synced'))
           OR (r.active_key IS NOT NULL AND r.status IN ('Transferred','Unknown')
               AND ((COALESCE(a.provider_uuid,'')<>'' AND l.call_uuid=a.provider_uuid)
                    OR l.call_status='vobiz-browser-ended')
               AND l.status IN ('Completed','Failed','Busy','No Answer','Cancelled','Canceled'))
           OR (r.status='Released' AND a.transfer_status='Transferred'
               AND r.ownership_status='Assigned'
               AND f.current_attempt=a.name AND COALESCE(a.disposition, '')=''
               AND a.status NOT IN ('Ended','Cancelled','Technical')
               AND l.disposition_at IS NOT NULL AND l.disposition_by=r.agent
               AND (COALESCE(r.release_reason,'')<>'Awaiting agent disposition' OR l.disposition_at>r.modified))
        ORDER BY r.expires_at, r.name LIMIT 100
    """, (frappe.utils.now_datetime(), AWAITING), pluck=True)
    for name in names:
        _queue(name)
    # The native SDK endpoint uses db.set_value, so it bypasses document
    # hooks. Only inspect new terminal hints after allowing the CDR to settle.
    candidates = frappe.db.sql("""
        SELECT r.name FROM `tabAI Agent Reservation` r
        JOIN `tabAI Lead Attempt` a ON a.name=r.attempt
        JOIN `tabAI Lead Funnel` f ON f.name=r.funnel
        JOIN `tabVobiz Call Log` l ON l.name=r.call_log
        WHERE r.active_key=r.agent AND r.status='Transferred' AND a.transfer_status='Transferred'
          AND f.current_attempt=a.name AND COALESCE(r.release_reason,'')<>%s
          AND COALESCE(a.provider_uuid,'')='' AND COALESCE(l.call_uuid,'')=''
          AND COALESCE(l.recording_call_uuid,'')<>'' AND l.modified<=%s
          AND l.call_status='browser-ended-pending-provider'
        ORDER BY l.modified, r.name LIMIT 20
    """, (END_UNVERIFIED, frappe.utils.now_datetime() - CDR_DELAY), pluck=True)
    for name in candidates:
        _queue(name, check_end=True)
