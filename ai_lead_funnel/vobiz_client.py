"""Vobiz inbound browser handoff. No account scans, polling or write retries.

The SIP dialog UUID may identify a bridge. A number, even a unique
match, never identifies an active call. A site whose provider exports the
bridge link only after hangup needs an authoritative live link before use.
"""
from __future__ import annotations

import json
import re
import time
from http.client import HTTPSConnection
from urllib.parse import urlencode, urlsplit

_HOST = "api.vobiz.ai"
_BASE = f"https://{_HOST}/api/v1"
_MAX_RESPONSE = 32768
_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.ASCII | re.I)


class Unavailable(Exception):
    """Safe diagnostic. Never return provider text, call details or credentials."""

    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


def _credentials():
    try:
        from vobiz_click_to_call.services.settings import get_auth_credentials, get_settings

        settings = get_settings()
        account, token = get_auth_credentials(settings)
        if (settings.enabled in (1, "1")
                and (settings.get("base_url") or _BASE).strip().rstrip("/") == _BASE
                and re.fullmatch(r"[A-Za-z0-9_-]{4,100}", account)
                and re.fullmatch(r"[!-~]{1,1024}", token)):
            return account, token
    except Exception:
        pass
    raise Unavailable("vobiz_config")


def configured() -> bool:
    """Validate this site's settings only. Never contact Vobiz for readiness."""
    try:
        _credentials()
        return True
    except Unavailable:
        return False


def _uuid(value):
    if isinstance(value, str) and _UUID.fullmatch(value) and value != "00000000-0000-0000-0000-000000000000":
        return value.lower()
    return None


def _identity(ident, caller, did):
    uuid = _uuid(ident)
    if not uuid or caller == did or not all(
            isinstance(n, str) and re.fullmatch(r"\+[1-9][0-9]{6,14}", n) for n in (caller, did)):
        raise Unavailable("invalid_identity")
    return uuid


def _object(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return data


def _invalid(value):
    raise ValueError("Invalid JSON constant")


def _remaining(deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError
    return left


class _Client:
    def __init__(self, seconds):
        self.deadline = time.monotonic() + seconds
        self.account, token = _credentials()
        self.headers = {"X-Auth-ID": self.account, "X-Auth-Token": token, "Content-Type": "application/json"}

    def request(self, path, payload=None):
        # A single HTTPS request. http.client does not use ambient proxies,
        # follow redirects or replay an ambiguous POST on a stale connection.
        conn = HTTPSConnection(_HOST, timeout=min(1.5, _remaining(self.deadline)))
        try:
            conn.connect()
            sock = conn.sock
            sock.settimeout(_remaining(self.deadline))
            body = json.dumps(payload).encode() if payload is not None else None
            conn.request("POST" if body else "GET", f"/api/v1/Account/{self.account}/{path}", body, self.headers)
            sock.settimeout(_remaining(self.deadline))
            with conn.getresponse() as response:
                if response.status not in (200, 202):
                    return response.status, {}
                raw = bytearray()
                while not response.isclosed():
                    sock.settimeout(_remaining(self.deadline))
                    chunk = response.read1(min(4096, _MAX_RESPONSE + 1 - len(raw)))
                    if not chunk:
                        break
                    raw.extend(chunk)
                    if len(raw) > _MAX_RESPONSE:
                        raise ValueError("Oversize response")
                if response.length or time.monotonic() >= self.deadline:
                    raise ValueError("Incomplete response")
                data = json.loads(raw.decode("utf-8"), object_pairs_hook=_object, parse_constant=_invalid)
                if (not isinstance(data, dict) or data.get("account_id", self.account) != self.account
                        or data.get("success", True) is not True or data.get("error")):
                    raise ValueError("Invalid response")
                return response.status, data
        finally:
            conn.close()

    def get(self, path, *, missing_ok=False):
        try:
            status, row = self.request(path)
        except TimeoutError:
            raise Unavailable("lookup_timeout") from None
        except Exception:
            raise Unavailable("lookup_failed") from None
        if status == 404:
            if missing_ok:
                return None
            raise Unavailable("call_not_live")
        if status != 200:
            raise Unavailable("lookup_failed")
        return row

    def live(self, uuid, *, bridge_lookup=False):
        row = self.get(f"Call/{uuid}/?status=live", missing_ok=bridge_lookup)
        if row is not None:
            actual = _uuid(row.get("call_uuid"))
            # Only a provider-reported bridge link can alias the first query.
            if actual != uuid and not (bridge_lookup and actual and row.get("direction") == "inbound"
                                       and _uuid(row.get("bridge_uuid")) == uuid):
                raise Unavailable("call_mismatch")
            if row.get("call_status") != "in-progress":
                raise Unavailable("call_not_live")
        return row

    def bridge(self, sip_id, caller, did):
        # This can help only if a matching CDR is already visible. Confirm
        # the linked UUID on the live API, even for a single match.
        query = urlencode(dict(from_number=caller[1:], to_number=did[1:], call_direction="inbound", per_page=5))
        rows = self.get("cdr/search?" + query).get("data")
        if not isinstance(rows, list) or len(rows) > 5 or any(not isinstance(r, dict) for r in rows):
            raise Unavailable("lookup_failed")
        matches = [r for r in rows if _uuid(r.get("bridge_uuid")) == sip_id]
        if len(matches) != 1:
            raise Unavailable("bridge_unresolved")
        row = matches[0]
        if (row.get("account_id", self.account) != self.account or row.get("call_direction") != "inbound"
                or row.get("end_time") or row.get("hangup_cause")
                or row.get("caller_id_number") not in (caller, caller[1:])
                or row.get("destination_number") not in (did, did[1:])):
            raise Unavailable("call_mismatch")
        return _uuid(row.get("uuid"))


def _verify(row, caller, did):
    if (row.get("direction") != "inbound" or row.get("from") not in (caller, caller[1:])
            or row.get("to") not in (did, did[1:])):
        raise Unavailable("call_mismatch")


def resolve_inbound(sip_id, caller, did) -> str:
    """Resolve a single provider-linked caller before reservation. At most three reads."""
    sip_id = _identity(sip_id, caller, did)
    client = _Client(4)
    row = client.live(sip_id, bridge_lookup=True)
    linked = set()
    if row and row.get("direction") == "inbound":
        _verify(row, caller, did)
        uid = _uuid(row["call_uuid"])
        if uid == sip_id:
            return uid
        linked.add(uid)
    elif row:
        if row.get("direction") != "outbound":
            raise Unavailable("call_mismatch")
        for key in ("parent_call_uuid", "request_uuid", "bridge_uuid"):
            if row.get(key):
                uid = _uuid(row[key])
                if not uid:
                    raise Unavailable("call_mismatch")
                if uid != sip_id:
                    linked.add(uid)
    if len(linked) > 1:
        raise Unavailable("call_mismatch")
    uid = linked.pop() if linked else client.bridge(sip_id, caller, did)
    if not uid or uid == sip_id:
        raise Unavailable("bridge_unresolved")
    inbound = client.live(uid)
    _verify(inbound, caller, did)
    if inbound.get("bridge_uuid") and _uuid(inbound["bridge_uuid"]) != sip_id:
        raise Unavailable("call_mismatch")
    return uid


def confirm_inbound(call_uuid, caller, did, bridge) -> None:
    """Recheck the same live A leg immediately before consuming the reservation."""
    uid = _identity(call_uuid, caller, did)
    expected = _uuid(bridge)
    if not expected or expected == uid:
        raise Unavailable("invalid_identity")
    row = _Client(2).live(uid)
    _verify(row, caller, did)
    if row.get("bridge_uuid") and _uuid(row["bridge_uuid"]) != expected:
        raise Unavailable("call_mismatch")


def _target(url):
    """Validate the shape of an ERP-generated callback. Its origin is site configuration."""
    if not isinstance(url, str) or len(url) > 2048 or re.search(r"[\s\\\x00-\x1f\x7f#]", url):
        raise ValueError("Invalid callback URL")
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    if (parsed.scheme != "https" or parsed.username is not None or not parsed.path.startswith("/")
            or not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", host)
            or host.endswith((".local", ".localhost", ".internal")) or parsed.port == 0):
        raise ValueError("Invalid callback origin")
    return (host, parsed.port or 443), (parsed.path, parsed.query)


def transfer_caller(call_uuid, answer_url, ai_exit_url, *, receipt=None) -> tuple[str, str]:
    """Request both redirects once. Browser-answer evidence comes from separate callbacks."""
    uid = _uuid(call_uuid)
    try:
        origin, caller = _target(answer_url)
        ai_origin, ai = _target(ai_exit_url)
        if not uid or origin != ai_origin or caller == ai:
            return "transfer_failed", "invalid_identity"
        client = _Client(3)
    except (ValueError, Unavailable):
        return "transfer_failed", "vobiz_config"

    try:
        # Redirecting only the A leg would leave the AI leg in its previous flow.
        status, row = client.request(f"Call/{uid}/", {
            "legs": "both", "aleg_url": answer_url, "aleg_method": "POST",
            "bleg_url": ai_exit_url, "bleg_method": "POST",
        })
        # Keep only an opaque provider request ID for internal reconciliation.
        if receipt is not None and _uuid(row.get("api_id")):
            receipt["api_id"] = _uuid(row["api_id"])
        if status in (400, 401, 403, 404, 422):
            return "transfer_failed", "api_rejected"
        if (status in (200, 202) and _uuid(row.get("call_uuid")) == uid
                and row.get("message") == "call transferred" and isinstance(row.get("api_id"), str)
                and row["api_id"].strip()):
            return "transferred", "api_accepted"
    except Exception:
        # The server may already have released the original leg.
        pass
    return "transfer_unknown", "api_unknown"
