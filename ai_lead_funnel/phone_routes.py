"""Resolve signed telephone routes exclusively from the active tenant's ERP settings."""
import re

from . import policy

INBOUND = "Inbound"
OUTBOUND = "Outbound"
TRANSFERS = "Inbound transfers only"


def inbound_only(settings):
    """Opt in per site. Existing installations keep their selected delivery mode."""
    return settings.get("delivery_mode") == TRANSFERS


def pipelines(settings):
    # Inbound routes already name the pipelines. Do not require a second list.
    return inbound_pipelines(settings) if inbound_only(settings) else policy.entries(settings.pipelines)


def rows(settings):
    return settings.get("phone_routes") or []


def valid_trunk(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[a-zA-Z0-9_.:-]{1,140}", value))


def issues(settings):
    errors, seen = [], set()
    enrolled = pipelines(settings)
    for i, row in enumerate(rows(settings), 1):
        direction, did, trunk, pipeline = (row.get(k) for k in ("direction", "did", "trunk", "pipeline"))
        if inbound_only(settings) and direction == OUTBOUND:
            continue  # Stored outbound rows are dormant until the original mode is restored.
        if (direction not in (INBOUND, OUTBOUND) or not policy.is_number(did)
                or not valid_trunk(trunk) or pipeline not in enrolled):
            errors.append(f"Phone route {i} needs a direction, E.164 number, exact trunk ID and enrolled pipeline.")
            continue
        key = (direction, did, trunk, pipeline if direction == OUTBOUND else None)
        if key in seen:
            errors.append(f"Phone route {i} is ambiguous. Keep one inbound pipeline per DID and trunk, "
                          "and one outbound row per DID, trunk and pipeline.")
        seen.add(key)
    return errors


def select(settings, direction, did, trunk, pipeline=None):
    """Never infer or substitute a different trunk, direction, department or number."""
    if not policy.is_number(did) or not valid_trunk(trunk) or (inbound_only(settings) and direction != INBOUND):
        return None
    candidates = [r for r in rows(settings) if r.get("direction") == direction
                  and r.get("did") == did and r.get("trunk") == trunk
                  and (direction == INBOUND or r.get("pipeline") == pipeline)]
    if len(candidates) != 1:
        return None
    row = candidates[0]
    if (row.get("pipeline") in pipelines(settings)
            and (pipeline is None or pipeline == row.get("pipeline"))):
        return row


def inbound_pipeline(settings, payload):
    did, trunk = payload.get("did"), payload.get("trunk")
    if rows(settings):
        row = select(settings, INBOUND, did, trunk)
        return row.get("pipeline") if row else None
    if inbound_only(settings) and (not valid_trunk(trunk) or trunk != settings.care_trunk):
        return None
    if policy.is_number(did) and did == settings.business_did:
        return settings.inbound_pipeline


def care_allowed(settings, payload):
    if rows(settings):
        return bool(select(settings, INBOUND, payload["did"], payload["trunk"]))
    return (payload["did"] == settings.business_did and payload["trunk"] == settings.care_trunk
            and (not inbound_only(settings) or valid_trunk(payload["trunk"])))


def inbound_pipelines(settings):
    if rows(settings):
        return {r.get("pipeline") for r in rows(settings) if r.get("direction") == INBOUND and r.get("pipeline")}
    return {settings.inbound_pipeline} if settings.inbound_pipeline else set()


def outbound_choices(settings, pipeline):
    if inbound_only(settings):
        return []
    return sorted((r.get("did"), r.get("trunk")) for r in rows(settings)
                  if r.get("direction") == OUTBOUND and r.get("pipeline") == pipeline)


def outbound_allowed(settings, attempt, payload):
    """The first Before Dial may choose among exact rows. Every later request is pinned."""
    did = payload.get("from_number", payload.get("did"))
    trunk = payload.get("trunk")
    if (inbound_only(settings) or not policy.is_number(did) or payload.get("did", did) != did or did == attempt.number
            or (trunk is not None and not valid_trunk(trunk))):
        return False
    if rows(settings):
        if not select(settings, OUTBOUND, did, trunk, attempt.sr_lead_pipeline):
            return False
    elif did != settings.business_did:
        return False
    return (not attempt.did or attempt.did == did) and (not attempt.get("trunk") or attempt.trunk == trunk)


def sales_matches(settings, attempt, payload):
    """Strict for the routes table. Existing single-DID installs can drain old events."""
    direction = attempt.direction
    if direction not in (INBOUND, OUTBOUND):
        return False
    expected = {"direction": direction.lower(), "did": attempt.did, "trunk": attempt.get("trunk")}
    if inbound_only(settings):
        return (direction == INBOUND and all(payload.get(k) == v for k, v in expected.items())
                and bool(attempt.sr_lead_pipeline)
                and inbound_pipeline(settings, payload) == attempt.sr_lead_pipeline)
    if rows(settings):
        return (all(payload.get(k) == v for k, v in expected.items())
                and bool(select(settings, direction, attempt.did, attempt.trunk, attempt.sr_lead_pipeline)))
    return (attempt.did == settings.business_did
            and all(k not in payload or not v or payload[k] == v for k, v in expected.items())
            and ("trunk" not in payload or valid_trunk(payload["trunk"])))


def pool(settings, attempt):
    if rows(settings):
        row = select(settings, attempt.direction, attempt.did, attempt.trunk, attempt.sr_lead_pipeline)
        if not row:
            return None
        return row.get("assignment_rule") or settings.assignment_rule
    return settings.assignment_rule


def allowed_hashes(settings, payload):
    """None preserves an old coordinator. An empty set strictly denies every browser."""
    if "allowed_endpoint_hashes" not in payload and not rows(settings) and not inbound_only(settings):
        return None
    values = payload.get("allowed_endpoint_hashes")
    if (not isinstance(values, list) or not 1 <= len(values) <= 250
            or not all(isinstance(v, str) and re.fullmatch("[0-9a-f]{64}", v) for v in values)):
        return set()
    return set(values)
