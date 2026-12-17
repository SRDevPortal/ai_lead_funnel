"""Single-delivery adapter for the company-scoped Livkit Calling Flows webhook.

The dispatch worker owns CRM checks, locking, persisted request bodies and retries.
A workflow execution acknowledges the request, never a dial or a human answer.
"""
from __future__ import annotations

import http.client
import ipaddress
import json
import re
import socket
import ssl
import time
from contextlib import closing
from urllib.parse import urlsplit

from . import policy


_COMPANY = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_PATH = re.compile(r"/api/company-workflows/([a-z0-9][a-z0-9_-]{0,63})/[A-Za-z0-9][A-Za-z0-9_-]{0,99}/live")
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_EVENT = re.compile(r"[A-Za-z0-9_.:-]{1,140}")
_FIELDS = frozenset({
    "event_id", "attempt_id", "lead_id", "name", "number", "customer_type", "source",
    "sr_lead_pipeline", "language", "level", "summary", "consent_to_call", "company",
})
_LIMIT = 16384
_INVALID_URL = "Use the public HTTPS live webhook URL generated for this Livkit company."
_INVALID_BODY = "This record cannot be delivered as a sales call."


def _public(ip):
    # is_global by itself also allows multicast and some translation ranges.
    return (ip.is_global and not ip.is_multicast and not ip.is_reserved
            and not ip.is_link_local and not ip.is_loopback and not ip.is_unspecified
            and (ip.version == 4 or (ip.ipv4_mapped is None and ip.sixtofour is None
                                    and ip.teredo is None and not ip.is_site_local)))


def validate_url(url, company):
    """Check the exact UI-generated path without probing the network at save time."""
    if (not isinstance(company, str) or not _COMPANY.fullmatch(company)
            or not isinstance(url, str) or len(url) > 512 or not url.startswith("https://")
            or not re.fullmatch(r"[A-Za-z0-9:/._\[\]-]+", url)):
        raise ValueError(_INVALID_URL)
    try:
        target = urlsplit(url)
        host = target.hostname or ""
        port = target.port
    except ValueError:
        raise ValueError(_INVALID_URL) from None
    path = _PATH.fullmatch(target.path)
    authority = "[" + host + "]" if ":" in host else host
    if (not host or len(host) > 253 or port not in (None, 443)
            or target.netloc.lower() not in (authority, authority + ":443")
            or not path or path.group(1) != company):
        raise ValueError(_INVALID_URL)
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        labels = host.split(".")
        if (len(labels) < 2 or not all(_LABEL.fullmatch(x) for x in labels)
                or not labels[-1][0].isalpha()
                or labels[-1] in {"localhost", "local", "internal", "invalid", "localdomain", "lan"}
                or host.endswith(".home.arpa")):
            raise ValueError(_INVALID_URL) from None
    else:
        if not _public(ip):
            raise ValueError(_INVALID_URL)
    return url


def valid_token(token):
    """Livkit creates URL-safe workflow tokens. Never accept a saved password mask."""
    return isinstance(token, str) and bool(re.fullmatch(r"[A-Za-z0-9._~-]{32,1017}", token))


def _validate_payload(data, settings):
    if (not isinstance(data, dict) or data.keys() != _FIELDS
            or not isinstance(data["event_id"], str) or not _EVENT.fullmatch(data["event_id"])
            or data["event_id"] != data["attempt_id"] or data["company"] != settings.company
            or data["customer_type"] != "new_lead" or data["consent_to_call"] is not True
            or data["source"] not in ("WhatsApp", "Phone")
            or not isinstance(data["number"], str) or not policy.is_number(data["number"])
            or type(data["level"]) is not int or not 1 <= data["level"] <= 5):
        raise ValueError(_INVALID_BODY)
    for field, limit in (("lead_id", 140), ("name", 140), ("language", 64),
                         ("sr_lead_pipeline", 140), ("summary", 800)):
        v = data[field]
        if (not isinstance(v, str) or len(v) > limit or v.strip() != v
                or re.search(r"[\x00-\x1f\x7f]", v)):
            raise ValueError(_INVALID_BODY)
    if (not data["lead_id"] or not data["sr_lead_pipeline"]
            or data["sr_lead_pipeline"] not in policy.entries(settings.pipelines)):
        raise ValueError(_INVALID_BODY)


def _brief(value, limit):
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(_INVALID_BODY)
    return " ".join(value.split())[:limit].rstrip()


def build_body(s, f, a, lead):
    """Freeze an allowlist of sales fields after validate_preflight, before sending."""
    if (not lead or lead.get("doctype") != "CRM Lead" or lead.get("sr_source_patient")
            or policy.terminal(lead) or a.direction != "Outbound" or f.permission_to_call != 1
            or lead.get("name") != f.lead or a.lead != f.lead or a.name != f.current_attempt
            or a.funnel != f.name or not isinstance(a.number, str) or not policy.is_number(a.number)
            or f.customer_key != policy.fingerprint(a.number)):
        raise ValueError(_INVALID_BODY)
    data = {
        "event_id": a.name, "attempt_id": a.name, "lead_id": f.lead,
        "name": _brief(lead.get("lead_name") or lead.get("first_name"), 140),
        "number": a.number, "customer_type": "new_lead", "source": f.source,
        "sr_lead_pipeline": lead.get("sr_lead_pipeline"),
        "language": _brief(f.language, 64), "level": a.level,
        "summary": _brief(f.summary, 800), "consent_to_call": True, "company": s.company,
    }
    _validate_payload(data, s)
    body = json.dumps(data, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    if len(body.encode("utf-8")) > _LIMIT:
        raise ValueError(_INVALID_BODY)
    return body


def _object(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("Duplicate JSON field.")
    return data


class _UnsafeAddress(ValueError):
    pass


def _resolve(host):
    """Check every DNS answer, then connect to one vetted address without resolving again."""
    answers = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    if not answers:
        raise socket.gaierror()
    for family, _, _, _, address in answers:
        if (family not in (socket.AF_INET, socket.AF_INET6) or address[1] != 443
                or not _public(ipaddress.ip_address(address[0]))):
            raise _UnsafeAddress(_INVALID_URL)
    return answers[0][0], answers[0][4]


def _seconds(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError()
    return remaining


def _post(url, token, raw, event_id, timeout):
    """One POST. Pin the address while preserving the original host for SNI and TLS."""
    target = urlsplit(url)
    deadline = time.monotonic() + timeout
    family, address = _resolve(target.hostname)
    tls = ssl.create_default_context()
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    with socket.socket(family, socket.SOCK_STREAM) as stream:
        stream.settimeout(min(3, _seconds(deadline)))
        stream.connect(address)
        stream.settimeout(_seconds(deadline))
        with tls.wrap_socket(stream, server_hostname=target.hostname) as encrypted:
            # http.client neither follows redirects nor uses environment proxies.
            with closing(http.client.HTTPSConnection(target.hostname, context=tls)) as conn:
                conn.auto_open = False
                conn.sock = encrypted
                encrypted.settimeout(_seconds(deadline))
                conn.request("POST", target.path, body=raw, headers={
                    "Authorization": "Bearer " + token,
                    "Idempotency-Key": event_id,
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "Accept-Encoding": "identity",
                })
                encrypted.settimeout(_seconds(deadline))
                with conn.getresponse() as response:
                    if response.status not in (200, 202):
                        return response.status, response.getheader("Retry-After"), b""
                    if (response.headers.get_content_type() != "application/json"
                            or response.getheader("Content-Encoding", "identity") != "identity"):
                        return response.status, None, b""
                    content = bytearray()
                    while not response.isclosed() and len(content) <= _LIMIT:
                        encrypted.settimeout(_seconds(deadline))
                        block = response.read1(_LIMIT + 1 - len(content))
                        if not block:
                            break
                        content.extend(block)
                    if response.length:
                        return response.status, None, b""
                    return response.status, None, bytes(content)


def _result(status, retry_header, raw, event_id):
    if status in (401, 403):
        return "auth", {}, None
    if status == 429:
        retry = (retry_header if isinstance(retry_header, str)
                 and re.fullmatch(r"[0-9]{1,5}", retry_header) else None)
        return "retry", {}, retry
    if status not in (200, 202) or not raw or len(raw) > _LIMIT:
        return "unknown", {}, None
    ack = json.loads(raw.decode("utf-8"), object_pairs_hook=_object)
    if (not isinstance(ack, dict) or ack.get("event_id", event_id) != event_id
            or ack.get("attempt_id", event_id) != event_id):
        return "unknown", {}, None
    # A 202 can be an idempotent replay of an execution already in progress.
    execution = ack.get("execution_id")
    if execution is not None and (not isinstance(execution, str)
                                  or not re.fullmatch(r"[a-f0-9]{32}", execution)):
        return "unknown", {}, None
    data = {"execution_id": execution} if execution else {}
    if status == 202:
        if execution and ack.get("status") in ("queued", "running", "completed"):
            return "queued", data, None
        return "unknown", data, None

    # The default Respond to Webhook node nests the actual queue ID under call.
    call = ack.get("call", {})
    if not isinstance(call, dict) or call.get("status") == "simulated":
        return "unknown", data, None
    call_id = ack.get("call_id", call.get("request_id"))
    if call_id is not None:
        if (not isinstance(call_id, str) or not re.fullmatch(r"call_[a-f0-9]{32}", call_id)
                or call.get("request_id", call_id) != call_id):
            return "unknown", data, None
        data["call_id"] = call_id
    if ack.get("status") == "blocked" and not call and not call_id:
        return "blocked", data, None
    if ack.get("status") in ("accepted", "queued") and data:
        return "accepted", data, None
    return "unknown", data, None


def send(s, body):
    """Return the dispatch category, safe identifiers and optional retry delay.

    The caller reconciles ambiguous responses. Never switch to a second dial path
    and never send an automatic second HTTP request inside this adapter.
    """
    try:
        url = validate_url(s.calling_flow_url, s.company)
        timeout = int(s.timeout_seconds)
        if not 1 <= timeout <= 30 or not isinstance(body, str):
            return "blocked", {}, None
        raw = body.encode("utf-8")
        if len(raw) > _LIMIT:
            return "blocked", {}, None
        data = json.loads(body, object_pairs_hook=_object)
        _validate_payload(data, s)
    except (TypeError, ValueError, AttributeError, OverflowError, RecursionError):
        return "blocked", {}, None
    try:
        token = s.get_password("calling_flow_token", raise_exception=False)
    except Exception:
        return "auth", {}, None
    if not valid_token(token):
        return "auth", {}, None
    try:
        status, header, response = _post(url, token, raw, data["event_id"], timeout)
        return _result(status, header, response, data["event_id"])
    except _UnsafeAddress:
        return "blocked", {}, None
    except (socket.gaierror, ConnectionRefusedError):
        return "retry", {}, None
    except (OSError, http.client.HTTPException, ValueError, TypeError, RecursionError):
        return "unknown", {}, None
