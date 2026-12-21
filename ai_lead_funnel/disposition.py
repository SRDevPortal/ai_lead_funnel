"""Read-only post-call decision for the signed-in Vobiz browser agent."""
import frappe


@frappe.whitelist(methods=["POST"])
def skip_unanswered(call_log):
    """Return only a decision. A missing or unrecognized log keeps the normal dialog."""
    user = frappe.session.user
    if (not user or user == "Guest" or not isinstance(call_log, str) or not 0 < len(call_log) <= 140
            or not frappe.utils.cint(frappe.db.get_single_value("AI Funnel Settings", "answered_transfers_only"))):
        return False

    from vobiz_system_call.api import lifecycle

    row = frappe.db.get_value(
        "Vobiz Call Log", {"name": call_log, "user": user, "direction": "Incoming"},
        ["call_key", "request_json", "status", "answer_time", "billsec", "reference_doctype",
         "disposition", "disposition_at"], as_dict=True,
    )
    if (not row or row.status not in lifecycle.TERMINAL or row.disposition or row.disposition_at
            or not (row.call_key or "").startswith("AIF-") or not lifecycle.is_browser_call(row)):
        return False

    context = lifecycle.context(row)
    marker = {"Patient": "ai_care_session", "CRM Lead": "ai_lead_funnel_attempt"}.get(row.reference_doctype)
    if not marker or not isinstance(context.get(marker), str) or not context[marker].strip():
        return False
    # An incoming SDK answer may precede the provider's timestamp or CDR.
    return not (context.get("browser_session_answered") or row.answer_time or frappe.utils.cint(row.billsec) > 0)
