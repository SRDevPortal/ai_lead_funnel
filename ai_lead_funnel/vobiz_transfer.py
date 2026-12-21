"""One verified inbound customer leg, one reserved browser, one transfer POST.

The provider gets two independent, short-lived URLs. The AI side can only
hang up. The caller side can only dial the endpoint held by this reservation.
Never use the customer's already-answered A-leg CDR as a browser answer.
"""
from datetime import timedelta
import hashlib
import hmac
import json
import re
from urllib.parse import urlencode, urlsplit
from xml.etree import ElementTree

import frappe

from . import agents, core, policy, vobiz_client as client

METHOD = "vobiz_api"
LABEL = "Vobiz Transfer API"
WEBHOOK = "/api/method/ai_lead_funnel.vobiz_transfer.instructions"
KEY = "ai_vobiz"
ENDPOINT = re.compile(r"sip:[a-zA-Z0-9_.-]{1,100}@registrar\.vobiz\.ai")


def selected(settings):
    return settings.get("inbound_transfer_method") == LABEL


def matches(settings, payload, inbound=True):
    if inbound and settings.get("inbound_transfer_method") not in (None, "", "SIP REFER", LABEL):
        return False
    method = payload.get("transfer_method", "sip_refer")
    return method == (METHOD if inbound and selected(settings) else "sip_refer")


def _origin():
    from vobiz_system_call.api import settings as vsc

    # Do not inherit a Host header from an incoming webhook.
    base = (vsc.get_settings().get("webhook_base_url") or "").strip().rstrip("/")
    if (not re.fullmatch(r"https://[a-zA-Z0-9.-]+(?::443)?", base)
            or not re.fullmatch(r"(?:[A-Za-z0-9-]+\.)+[a-zA-Z]{2,63}", urlsplit(base).hostname or "")
            or urlsplit(base).hostname.endswith((".internal", ".localhost", ".local"))):
        raise client.Unavailable("vobiz_config")
    return base


def preflight():
    try:
        _origin()
        if client.configured():
            return []
    except client.Unavailable:
        pass
    return ["In Vobiz Settings, set the account credentials and this site's public HTTPS webhook base URL."]


def prepare(sip_id, number, did):
    """Read the verified caller leg before announcing or marking an agent busy."""
    origin = _origin()
    caller = client.resolve_inbound(sip_id, number, did)
    if caller == sip_id.lower():
        raise client.Unavailable("bridge_unresolved")
    return {"caller": caller, "bridge": sip_id.lower(), "origin": origin, "phase": "prepared"}


def _save(log, data):
    raw = json.dumps(data, separators=(",", ":"), ensure_ascii=False)
    frappe.db.set_value(agents.LOG, log.name, {"request_json": raw})
    log.request_json = raw


def _binding(log, mapping, info):
    return policy.fingerprint(frappe.local.site, log.name, log.user, mapping.name, log.customer_number,
                              log.did_number, log.agent_number, info["caller"], info["bridge"], info["origin"])


def bind(log, mapping, info):
    from vobiz_system_call.api import lifecycle

    data = lifecycle.context(log)
    info["binding"] = _binding(log, mapping, info)
    data[KEY] = info
    _save(log, data)


def _valid(mapping, log, data, settings):
    from vobiz_system_call.api import lifecycle, settings as vsc

    info = data.get(KEY) or {}
    return bool(selected(settings) and agents._enabled(settings) and policy.in_cohort(settings, log.customer_number)
                and info.get("binding") and info["binding"] == _binding(log, mapping, info)
                and info["origin"] == _origin() and log.direction == "Incoming"
                and mapping.current_call_log == log.name and mapping.user == log.user
                and mapping.enabled and mapping.browser_softphone_enabled
                and mapping.availability_status == "Busy" and agents.unique_browser(mapping)
                and lifecycle.presence(mapping.user) and lifecycle.is_browser_call(log)
                and not data.get("agent_cancelled") and not data.get("browser_session_answered")
                and not lifecycle.has_browser_terminal_event(log) and log.status not in lifecycle.TERMINAL
                and ENDPOINT.fullmatch(log.agent_number or "")
                and vsc.get_profile_endpoint_uri(mapping.as_dict(), vsc.get_settings()) == log.agent_number)


def _mac(settings, log, info, role):
    # Domain separation from Studio's signed JSON. No raw secret or phone in URLs.
    secret = settings.get_password("shared_secret", raise_exception=False)
    if not secret or len(secret) < 32:
        raise client.Unavailable("vobiz_config")
    message = "\n".join(("vobiz-xml-v1", frappe.local.site, role, log.name, info["binding"], info["issued"]))
    return hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()


def _url(settings, log, info, role):
    query = urlencode({"ref": log.name, "leg": role, "grant": _mac(settings, log, info, role)})
    return info["origin"] + WEBHOOK + "?" + query


def execute(settings, mapping, log):
    """Invoked only after the signed begin transition and reservation revalidation."""
    from vobiz_system_call.api import lifecycle

    data = lifecycle.context(log)
    info = data.get(KEY) or {}
    if info.get("phase") != "prepared":
        return {"status": "transfer_unknown", "reason": "api_unknown"}
    try:
        if not data.get("ai_funnel_refer_at") or not _valid(mapping, log, data, settings):
            return {"status": "transfer_failed", "reason": "reservation_expired"}
        client.confirm_inbound(info["caller"], log.customer_number, log.did_number, info["bridge"])
        info.update(phase="issued", issued=str(frappe.utils.now_datetime()))
        caller_url = _url(settings, log, info, "caller")
        exit_url = _url(settings, log, info, "ai")
    except client.Unavailable as exc:
        return {"status": "transfer_failed", "reason": exc.reason}

    # Provider callbacks can arrive before HTTP returns. Persist our single-use
    # claim and release all mapping locks before that external write.
    _save(log, data)
    frappe.db.commit()
    receipt = {}
    outcome, reason = client.transfer_caller(info["caller"], caller_url, exit_url, receipt=receipt)
    if receipt.get("api_id"):
        # The browser may already have changed the log. Never save a stale copy.
        frappe.logger("ai_lead_funnel").info("Vobiz transfer %s %s %s", log.name, receipt["api_id"], reason)
    return {"status": outcome, "reason": reason}


def _dial(log, settings, info, seconds):
    from vobiz_system_call.api import webrtc

    # Use the installed browser XML builder without incoming_action. That route
    # can reassign an unanswered call to another, unapproved agent.
    root = ElementTree.fromstring(webrtc._dial_user_xml(log.agent_number, log.did_number))
    dial = root.find("Dial")
    if (root.tag != "Response" or root.attrib or len(root) != 1 or dial is None
            or set(dial.attrib) - {"callerId", "timeout", "timeLimit"}
            or dial.get("callerId") != log.did_number.lstrip("+")
            or len(dial) != 1 or dial[0].tag != "User" or dial[0].attrib or len(dial[0])
            or dial[0].text != log.agent_number):
        raise ValueError("Unexpected browser routing XML")
    dial.set("timeout", str(seconds))
    dial.set("action", _url(settings, log, info, "done"))
    dial.set("method", "POST")
    return ElementTree.tostring(root, encoding="unicode")


def _finish(mapping, log, data, info):
    from vobiz_system_call.api import lifecycle, webrtc

    if not info.get("dialed") or info.get("ended"):
        return
    info["ended"] = True
    _save(log, data)
    status = webrtc._dial_callback_state(log, webrtc._request_params())
    terminal = ("Completed" if data.get("browser_session_answered") is True else
                {"busy": "Busy", "no-answer": "No Answer", "timeout": "No Answer",
                 "failed": "Failed"}.get(status, "Cancelled"))
    lifecycle.finish_locked(mapping, log, "vobiz-browser-ended", status=terminal, confirmed_end=True)
    # Release the separate sales reservation in normal funnel lock order.
    if data.get("ai_lead_funnel_attempt"):
        agents.queue_for_log(log.name)


def confirmed_end(attempt, mapping, log):
    """The signed Dial action ends the held call. It cannot establish an answer."""
    from vobiz_system_call.api import lifecycle

    info = lifecycle.context(log).get(KEY) or {}
    return bool(info.get("phase") == "issued" and info.get("dialed") is True and info.get("ended") is True
                and info.get("bridge") == (attempt.get("sip_id") or "").lower()
                and info.get("caller") and info["caller"] != info["bridge"]
                and info.get("origin") and info.get("binding") == _binding(log, mapping, info))


def _authorized(log, data, settings, leg, grant):
    info = data.get(KEY) or {}
    if info.get("phase") != "issued" or not info.get("issued"):
        return False
    age = frappe.utils.now_datetime() - frappe.utils.get_datetime(info["issued"])
    ttl = timedelta(days=1) if leg == "done" else timedelta(seconds=30)
    return timedelta(0) <= age <= ttl and hmac.compare_digest(_mac(settings, log, info, leg), grant)


@frappe.whitelist(allow_guest=True, methods=["POST"])
def instructions(ref=None, leg=None, grant=None, **kwargs):
    """Vobiz XML callback. The call log is the sole source of the browser URI."""
    from vobiz_system_call.api import webrtc

    denied = webrtc._plain_response("Invalid or expired transfer.", 403)
    try:
        return _instructions(ref, leg, grant, denied)
    except Exception:
        frappe.db.rollback()
        return denied


def _instructions(ref, leg, grant, denied):
    from vobiz_system_call.api import lifecycle, webrtc

    if (leg not in ("caller", "ai", "done") or not isinstance(ref, str) or not 1 <= len(ref) <= 140
            or not isinstance(grant, str) or not re.fullmatch("[0-9a-f]{64}", grant)):
        return denied
    settings = core.settings()
    row = frappe.db.get_value(agents.LOG, ref, ["name", "request_json"], as_dict=True)
    if not row or not _authorized(row, lifecycle.context(row), settings, leg, grant):
        return denied
    mapping, log = lifecycle.lock_call(ref)
    data = lifecycle.context(log)
    if not _authorized(log, data, settings, leg, grant):
        return denied
    info = data[KEY]
    params = webrtc._request_params()
    if leg == "done":
        if (params.get("DialALegUUID") or params.get("CallUUID")) != info["caller"]:
            return denied
        _finish(mapping, log, data, info)
        return webrtc._xml_response(webrtc._empty_xml())
    if leg == "ai":
        # Never deliver Hangup for the verified caller leg.
        if info.get("ai_xml") or params.get("CallUUID") != info["bridge"] or info["bridge"] == info["caller"]:
            return denied
        xml = webrtc._hangup_xml()
        info["ai_xml"] = True
    else:
        if (params.get("CallUUID") != info["caller"] or info.get("dialed")
                or info.get("ended") or not _valid(mapping, log, data, settings)):
            return denied
        seconds = data.get("ai_funnel_ring_seconds")
        if type(seconds) is not int or not 3 <= seconds <= 60:
            return denied
        xml = _dial(log, settings, info, seconds)
        info["dialed"] = True
    _save(log, data)
    return webrtc._xml_response(xml)
