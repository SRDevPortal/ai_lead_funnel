"""Bind a CRM attempt to one route, workflow execution and telephone call.

An asynchronous workflow acknowledgement is not a dial. Execution, call and
attempt identifiers are separate. This module never makes a network request.
"""
from collections.abc import Mapping
import re

from .policy import fingerprint
from . import phone_routes

FLOW = "Calling Flow"
LEGACY = "Legacy coordinator"


def route(settings):
    # Sites predating the delivery_mode field keep their coordinator until
    # a manager explicitly selects a published workflow. Fresh installs use FLOW.
    return settings.get("delivery_mode") or LEGACY


def route_key(settings, pipeline=None):
    mode = route(settings)
    if mode not in (FLOW, LEGACY):
        raise ValueError("Unknown outbound delivery route")
    target = settings.get("calling_flow_url" if mode == FLOW else "dgx_url") or ""
    if phone_routes.rows(settings):
        return fingerprint(mode, settings.company, target, pipeline, phone_routes.outbound_choices(settings, pipeline))
    return fingerprint(mode, settings.company, target, settings.business_did)


def matches(attempt, settings):
    mode = attempt.get("delivery_mode") or LEGACY
    if phone_routes.inbound_only(settings) or mode != route(settings):
        return False
    expected = attempt.get("route_key")
    if phone_routes.rows(settings) and (mode != FLOW or not phone_routes.outbound_choices(
            settings, attempt.get("sr_lead_pipeline"))):
        return False
    return expected == route_key(settings, attempt.get("sr_lead_pipeline")) if expected else mode == LEGACY


def is_flow(attempt):
    return attempt.get("delivery_mode") == FLOW and attempt.direction == "Outbound"


def identifiers(attempt, company, response):
    """Return only newly bound fields. Reject conflicting and malformed IDs."""
    if not isinstance(response, Mapping):
        raise ValueError("Invalid call binding")
    execution = response.get("execution_id")
    call = response.get("call_id")
    updates = {}
    if execution is not None:
        if (not isinstance(execution, str) or not re.fullmatch("[a-f0-9]{32}", execution)
                or attempt.get("flow_execution_id") not in (None, "", execution)):
            raise ValueError("Invalid or conflicting workflow execution")
        updates["flow_execution_id"] = execution
    if call is not None:
        if (not isinstance(call, str) or not re.fullmatch("call_[a-f0-9]{32}", call)
                or attempt.get("call_id") not in (None, "", call)):
            raise ValueError("Invalid or conflicting call")
        updates.update(call_id=call, external_call_key=fingerprint(company, call))
    if not updates:
        raise ValueError("Missing call binding")
    return {key: value for key, value in updates.items() if attempt.get(key) != value}


def same_destination(attempt, lead, body):
    """Never reuse a submitted payload for a different caller or department."""
    return (isinstance(body, dict)
            and body.get("lead_id") == lead.name == attempt.lead
            and body.get("number") == attempt.number
            and body.get("attempt_id") == attempt.name
            and bool(attempt.get("sr_lead_pipeline"))
            and body.get("sr_lead_pipeline") == lead.get("sr_lead_pipeline") == attempt.sr_lead_pipeline)
