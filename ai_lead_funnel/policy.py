"""Pure scheduling and outcome rules. All timestamps are site-local IST."""
from datetime import datetime, time, timedelta
import hashlib
import hmac
import re


def entries(value):
    return {line.strip() for line in (value or "").splitlines() if line.strip()}


def clock(value):
    if isinstance(value, timedelta):
        return (datetime.min + value).time()
    return time.fromisoformat(str(value))


def window(at, settings):
    start, end = clock(settings.window_start), clock(settings.window_end)
    if start >= end:
        raise ValueError("The follow-up window must open and close on the same day.")
    if at.time() >= end:
        at = datetime.combine(at.date() + timedelta(days=1), start)
    return max(at, datetime.combine(at.date(), start))


def next_slot(now, settings, last=None, promise=None):
    eligible = max(now, promise or now)
    if last is None:
        return eligible
    next_day = datetime.combine(last.date() + timedelta(days=1), time.min)
    return window(max(eligible, next_day), settings)


def allowed_now(now, settings, last=None, promise=None):
    return next_slot(now, settings, last, promise) == now


def terminal(lead):
    status = str(lead.get("status") or "").strip().casefold()
    if lead.get("vobiz_do_not_call") or lead.get("do_not_call") or status == "do not call":
        return "Do Not Call"
    if status == "junk":
        return "Junk"
    if lead.get("converted") or status in {"converted", "order placed"}:
        return "Converted" if status != "order placed" else "Order Placed"
    if lead.get("sr_is_archived") or status == "archived":
        return "Archived"
    if (lead.get("sr_is_duplicate") or lead.get("sr_duplicate_of_name") or lead.get("sr_duplicate_of")
            or lead.get("sr_dedupe_result") == "Duplicate" or status == "duplicate"):
        return "Duplicate"
    if status in {"existing patient", "human review needed"}:
        return lead.get("status")
    return ""


def is_number(value):
    return bool(re.fullmatch(r"\+[1-9][0-9]{7,14}", str(value or "")))


def in_cohort(settings, number):
    if (not is_number(number) or number==settings.business_did
            or any(r.get("did") == number for r in getattr(settings, "phone_routes", None) or [])):
        return False
    return not settings.pilot_only or number in entries(settings.pilot_numbers)


def signature(secret, timestamp, body):
    return hmac.new(secret.encode(), str(timestamp).encode("ascii") + b"." + body, hashlib.sha256).hexdigest()


def authenticated(secret, ts, raw, sent, now):
    return bool(secret and re.fullmatch("[0-9]{10}", ts or "") and abs(now - int(ts)) <= 300
                and re.fullmatch("[0-9a-f]{64}", sent or "")
                and hmac.compare_digest(signature(secret, ts, raw), sent))


def fingerprint(*fields):
    return hashlib.sha256("\0".join(map(str,fields)).encode()).hexdigest()
