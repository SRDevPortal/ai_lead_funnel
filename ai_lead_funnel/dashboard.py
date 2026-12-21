"""System Manager reporting and operator controls. All figures are enrollment cohorts."""
from __future__ import annotations

from datetime import date, timedelta
import json

import frappe

from . import phone_routes

FUNNEL = "AI Lead Funnel"
ATTEMPT = "AI Lead Attempt"
SETTINGS = "AI Funnel Settings"
WORKSPACE = "AI Lead Funnel Operations"  # /app/ai-lead-funnel belongs to the DocType.
PAGE = "ai-funnel-dashboard"
CARE_WORKSPACE = "Patient Care Tasks"
CARE_PAGE = "ai-care-review"
PAGE_SIZE = 20
REPORTS = (
    ("AI Funnel Lead Outcomes", FUNNEL,
     ["lead", "source", "creation", "sr_lead_pipeline", "origin_campaign", "level", "attempt_count",
      "state", "stop_reason", "previous_agent", "next_attempt", "shadow"]),
    ("AI Funnel Call Outcomes", ATTEMPT,
     ["funnel", "lead", "level", "direction", "started_at", "answered_at", "ended_at", "counted",
      "outcome", "transfer_status", "agent", "disposition", "voice_revision", "duration"]),
)


def setup():
    """Install once and preserve any subsequent operator customizations."""
    for title, doctype, fields in REPORTS:
        if frappe.db.exists("Report", title):
            continue
        report = frappe.get_doc({
            "doctype": "Report", "name": title, "report_name": title, "module": FUNNEL, "is_standard": "No",
            "disabled": 0, "prepared_report": 0, "add_total_row": 0,
            "report_type": "Report Builder", "ref_doctype": doctype, "roles": [{"role": "System Manager"}],
            "json": json.dumps({"fields": [[field, doctype] for field in fields],
                                "filters": [], "order_by": "creation desc", "page_length": 50}),
        })
        # Import a complete Report fixture. Some v15 sites retain an optional
        # DocType to Sync table without a controller for its default template.
        previous = frappe.flags.in_import
        try:
            frappe.flags.in_import = True
            report.insert(ignore_permissions=True)
        finally:
            frappe.flags.in_import = previous
    if not frappe.db.exists("Workspace", CARE_WORKSPACE):
        # Keep clinical work separate from the System Manager's sales reports.
        shortcuts = [
            dict(label="Patient Care Review", type="Page", link_to=CARE_PAGE),
            dict(label="ToDo", type="DocType", link_to="ToDo", doc_view="List"),
        ]
        content = [
            dict(id=f"alf-care-{n}", type="shortcut", data=dict(shortcut_name=item["label"], col=4))
            for n, item in enumerate(shortcuts)
        ]
        frappe.get_doc({
            "doctype": "Workspace", "title": CARE_WORKSPACE, "label": CARE_WORKSPACE, "module": FUNNEL,
            "public": 1, "icon": "healthcare", "roles": [{"role": "Physician"}],
            "content": json.dumps(content), "shortcuts": shortcuts,
        }).insert(ignore_permissions=True)
    if frappe.db.exists("Workspace", WORKSPACE):
        return
    links = [
        ("Page", PAGE, "Funnel dashboard"), ("DocType", SETTINGS, "Settings"),
        ("Report", REPORTS[0][0], "Lead outcomes"), ("Report", REPORTS[1][0], "Call outcomes"),
        ("DocType", FUNNEL, "Leads"), ("DocType", ATTEMPT, "Attempts"),
        ("DocType", "AI Agent Reservation", "Reservations"), ("DocType", "AI Funnel Event", "Event log"),
    ]
    content, shortcuts = [], []
    for index, (kind, target, label) in enumerate(links):
        if index in (0, 4):
            content.append({"id": f"alf-h-{index}", "type": "header", "data": {
                "text": "AI Lead Funnel" if not index else "Records", "level": 4, "col": 12}})
        shortcuts.append({"label": label, "type": kind, "link_to": target,
                          "doc_view": "List" if kind == "DocType" and target != SETTINGS else ""})
        content.append({"id": f"alf-s-{index}", "type": "shortcut",
                        "data": {"shortcut_name": label, "col": 3}})
    frappe.get_doc({
        "doctype": "Workspace", "title": WORKSPACE, "label": WORKSPACE, "module": FUNNEL,
        "public": 1, "icon": "line-chart", "roles": [{"role": "System Manager"}],
        "content": json.dumps(content), "shortcuts": shortcuts,
    }).insert(ignore_permissions=True)


STATES = ("Screening", "Queued", "Dispatching", "Connected", "Transferred", "Waiting",
          "Hold", "Unknown", "Review", "Stopped")
SALES = "f.stop_reason IN ('Sales Invoice','Converted','Order Placed')"
OPT_OUT = "(f.stop_reason='Do Not Call' OR f.junk_reason='Do Not Call')"
GROUPS = {
    "all": "1=1", "sales": SALES, "junk": "f.stop_reason='Junk'",
    "paused": "f.paused=1", "opt_out": OPT_OUT,
    "ai_sales": SALES + " AND COALESCE(f.previous_agent,'')=''",
    "human_sales": SALES + " AND COALESCE(f.previous_agent,'')<>''",
    "attention": """(f.state IN ('Hold','Unknown','Review') OR ca.transfer_status='Unknown'
                      OR r.ownership_status IN ('Review needed','Awaiting connection')
                      OR (ca.transfer_status='Transferred' AND ca.status NOT IN ('Ended','Technical','Cancelled')
                          AND r.status='Released'))""",
    **{f"level-{level}": f"f.level={level}" for level in range(1, 6)},
    **{state: f"f.state='{state}'" for state in STATES},
}


def _where(filters):
    if isinstance(filters, str):
        filters = json.loads(filters)
    if not isinstance(filters, dict):
        frappe.throw("Invalid dashboard filters.")
    today = frappe.utils.now_datetime().date()
    try:
        start = date.fromisoformat(filters.get("from_date") or str(today - timedelta(days=29)))
        end = date.fromisoformat(filters.get("to_date") or str(today))
        if start > end or (end - start).days >= 366 or end == date.max:
            raise ValueError
    except (ValueError, TypeError):
        frappe.throw("Choose an enrollment date range of 1 to 366 days.")
    mode, source = filters.get("mode") or "Live", filters.get("source") or "All"
    if mode not in ("Live", "Shadow") or source not in ("All", "Phone", "WhatsApp"):
        frappe.throw("Invalid reporting mode or source.")
    params = {"start": start, "until": end + timedelta(days=1), "shadow": int(mode == "Shadow")}
    where = ["f.creation >= %(start)s", "f.creation < %(until)s", "f.shadow=%(shadow)s"]
    if source != "All":
        where.append("f.source=%(source)s")
        params["source"] = source
    for field in ("sr_lead_pipeline", "origin_campaign", "previous_agent", "voice_revision"):
        value = filters.get(field)
        if not value:
            continue
        if not isinstance(value, str) or len(value) > 140:
            frappe.throw("Use a single filter value of up to 140 characters.")
        params[field] = value.strip()
        if field == "voice_revision":
            where.append("EXISTS (SELECT 1 FROM `tabAI Lead Attempt` va WHERE va.funnel=f.name "
                         "AND va.voice_revision=%(voice_revision)s)")
        else:
            where.append(f"f.{field}=%({field})s")
    return " AND ".join(where), params


def _revenue(where, params):
    # Keep the invoice table unaliased so Frappe's company/user predicates work.
    if not frappe.has_permission("Sales Invoice", "read"):
        return None
    from frappe.desk.reportview import get_match_cond

    return frappe.db.sql(f"""
        SELECT `tabSales Invoice`.currency, COUNT(*) AS invoices, SUM(`tabSales Invoice`.net_total) AS total
        FROM `tabAI Lead Funnel` f
        JOIN `tabPatient Encounter` pe ON pe.sr_source_crm_lead=f.lead
        JOIN `tabSales Invoice` ON `tabSales Invoice`.source_encounter=pe.name
        WHERE {where} AND `tabSales Invoice`.docstatus=1 AND IFNULL(`tabSales Invoice`.is_return,0)=0
          {get_match_cond("Sales Invoice")}
        GROUP BY `tabSales Invoice`.currency ORDER BY `tabSales Invoice`.currency
    """, params, as_dict=True)


@frappe.whitelist()
def snapshot(filters=None, group="all", page=0):
    frappe.only_for("System Manager")
    where, params = _where(filters or {})
    if not isinstance(group, str) or group not in GROUPS or not str(page).isdigit() or int(page) > 100000:
        frappe.throw("Invalid dashboard selection.")
    settings = frappe.get_single(SETTINGS)
    now = frappe.utils.now_datetime()
    counts = frappe.db.sql(f"""
        SELECT f.level, f.state, COUNT(*) AS n,
            SUM(IF(f.stop_reason='Junk',1,0)) AS junk,
            SUM(IF({OPT_OUT},1,0)) AS opt_out,
            SUM(IF(f.paused=1,1,0)) AS paused,
            SUM(IF({SALES} AND COALESCE(f.previous_agent,'')='',1,0)) AS ai_sales,
            SUM(IF({SALES} AND COALESCE(f.previous_agent,'')<>'',1,0)) AS human_sales
        FROM `tabAI Lead Funnel` f WHERE {where} GROUP BY f.level, f.state
    """, params, as_dict=True)
    totals = dict.fromkeys(GROUPS, 0)
    for row in counts:
        n = int(row.n)
        totals["all"] += n
        for key in (f"level-{row.level}", row.state):
            if key in totals:
                totals[key] += n
        for key in ("junk", "opt_out", "paused", "ai_sales", "human_sales"):
            totals[key] += int(row[key])
    totals["sales"] = totals["ai_sales"] + totals["human_sales"]
    revision = "AND a.voice_revision=%(voice_revision)s" if "voice_revision" in params else ""
    calls = frappe.db.sql(f"""
        SELECT COUNT(*) AS attempted, COUNT(a.answered_at) AS answered,
            COUNT(IF(a.transfer_status='Transferred',1,NULL)) AS transferred,
            COUNT(IF(a.transfer_status='Transferred' AND r.ownership_status='Assigned',1,NULL)) AS assigned
        FROM `tabAI Lead Funnel` f JOIN `tabAI Lead Attempt` a ON a.funnel=f.name
        LEFT JOIN `tabAI Agent Reservation` r ON r.name=a.reservation AND r.attempt=a.name
        WHERE {where} AND a.counted=1 {revision}
    """, params, as_dict=True)[0]
    sales = _revenue(where, params)
    params.update(offset=int(page)*PAGE_SIZE, limit=PAGE_SIZE+1)
    rows = frappe.db.sql(f"""
        SELECT f.name, f.lead, f.level, f.state, f.source, f.stop_reason, f.paused, f.previous_agent,
               f.next_attempt, f.current_attempt, ca.transfer_status, ca.call_log, ca.status AS attempt_status,
               ca.answered_at, ca.counted, r.status AS reservation_state, r.ownership_status, r.name AS reservation_name
        FROM `tabAI Lead Funnel` f
        LEFT JOIN `tabAI Lead Attempt` ca ON ca.name=f.current_attempt AND ca.funnel=f.name
        LEFT JOIN `tabAI Agent Reservation` r ON r.name=ca.reservation AND r.attempt=ca.name
        WHERE {where} AND ({GROUPS[group]})
        ORDER BY f.modified DESC, f.name DESC LIMIT %(limit)s OFFSET %(offset)s
    """, params, as_dict=True)
    # No patient, task or encounter data enters the sales dashboard.
    direct = phone_routes.inbound_only(settings)
    clinical = not direct and settings.care_enabled
    care = dict(enabled=bool(settings.browser_transfer_enabled if direct else settings.care_enabled),
                playback=bool(clinical and settings.care_playback_enabled),
                repeats=bool(clinical and settings.care_repeat_enabled))
    return {"care": care, "inbound_only": direct,
            "mode": "Disabled" if not settings.enabled else "Paused" if settings.paused else
            "Shadow" if settings.shadow_mode else "Live", "at": now, "totals": totals, "calls": calls,
            "revenue": sales, "rows": rows[:PAGE_SIZE], "more": len(rows) > PAGE_SIZE}


@frappe.whitelist(methods=["POST"])
def halt(action):
    """Only reduce permissions. Activation always goes through Settings validation."""
    frappe.only_for("System Manager")
    from . import core

    if action not in ("pause", "disable"):
        frappe.throw("Choose pause or disable.")
    updates = {"paused": 1}
    if action == "disable":
        updates["enabled"] = 0
    # A damaged configuration must not prevent the emergency stop.
    frappe.db.set_single_value(SETTINGS, updates)
    core.audit("Emergency pause" if action == "pause" else "Automation disabled", "Done")
    return {"paused": True}


@frappe.whitelist(methods=["POST"])
def resolve_handoff(name, attempt, outcome, evidence):
    """Manual recovery when the carrier did not provide a conclusive end event."""
    frappe.only_for("System Manager")
    from . import agents, core

    if (outcome not in ("human_completed", "transfer_failed") or not isinstance(evidence, str)
            or not 5 <= len(evidence.strip()) <= 140):
        frappe.throw("Provide a verified outcome and carrier evidence reference.")
    f = core.locked(name)
    if not attempt or f.current_attempt != attempt or f.shadow:
        frappe.throw("This call is no longer the current attempt.")
    a = frappe.get_doc(ATTEMPT, attempt, for_update=True)
    res = agents.verify_ended(f, a, outcome)
    core.audit("Handoff verified", "Done", f.name, a.name, error=outcome+" / "+evidence.strip())
    if outcome == "human_completed":
        core.put(a, transfer_status="Transferred")
        # A manually reconciled end alone cannot establish who answered.
        # Only the verified assignment path may promote the previous agent.
        agents.reconcile(res.name)
        a.reload()
        if a.status != "Ended":
            core.complete(f, a, "human")
    else:
        core.put(a, transfer_status="Failed")
        core.complete(f, a, "connected")
    return {"status": "ok"}
