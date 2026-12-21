"""Idempotent metadata installation and readiness checks. Never enable on install."""
import re
from urllib.parse import urlparse
import frappe
from frappe.utils import now_datetime, get_system_timezone
from .policy import entries, in_cohort, is_number, window
from . import calling_flows, flow_binding, phone_routes

CRM_FIELDS = [
    ("enabled", "AI Funnel Enabled", "Check"),
    ("level", "AI Funnel Level", "Int"),
    ("state", "AI Funnel State", "Data"),
    ("attempts", "AI Attempt Count", "Int"),
    ("junk_reason", "AI Junk Reason", "Small Text"),
    ("last_call", "Last AI Call", "Datetime"),
    ("next_call", "Next AI Call", "Datetime"),
    ("agent", "Last Human Agent", "Link"),
    ("outcome", "AI Last Outcome", "Data"),
    ("paused", "AI Automation Paused", "Check"),
]


def check_local_apps():
    required={"crm","erpnext","wa_chat_hub","vobiz_click_to_call","vobiz_system_call",
              "new_assignement_system","sriaas_clinic","crm_lead_dedupe","sriaas_role_permissions"}
    missing=required-set(frappe.get_installed_apps())
    if missing:
        frappe.throw("Missing installed apps: "+", ".join(sorted(missing)))


def setup():
    from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
    fields = [dict(fieldtype="Section Break", fieldname="alf_section", label="AI Lead Funnel",
                   collapsible=1,insert_after="status")]
    for key, label, kind in CRM_FIELDS:
        fields.append(dict(label=label,fieldname="alf_"+key,fieldtype=kind,
                           options="User" if kind=="Link" else None,read_only=1,no_copy=1,
                           insert_after=fields[-1]["fieldname"],default="0" if kind=="Check" else None))
    create_custom_fields({"CRM Lead":fields})
    for label, color in [("Human review needed","orange"),("Junk","red")]:
        if not frappe.db.exists("CRM Lead Status",label):
            frappe.get_doc(dict(doctype="CRM Lead Status", lead_status=label, color=color,
                                position=1+frappe.db.count("CRM Lead Status"))).insert(ignore_permissions=True)
    for dt, columns in [
        ("AI Funnel Event", ["kind","status","due_at"]),
        ("AI Lead Funnel", ["state","wa_due_at"]),
        ("AI Lead Funnel", ["state","next_attempt"]),
        ("AI Lead Attempt", ["status","next_retry"]),
        ("AI Agent Reservation", ["status","expires_at"]),
        ("AI Care Session", ["reviewer","review_status","creation"]),
    ]:
        frappe.db.add_index(dt, columns)
    # Frappe auto-populates a new Time field from the current clock. Use
    # persisted Singles to distinguish an unconfigured first install.
    if not frappe.db.sql("SELECT 1 FROM tabSingles WHERE doctype='AI Funnel Settings' AND field='enabled'"):
        doc=frappe.new_doc("AI Funnel Settings")
        doc.enabled, doc.paused, doc.shadow_mode = 0,1,1
        doc.delivery_mode=flow_binding.FLOW
        doc.window_start,doc.window_end = "10:00:00","20:00:00"
        doc.save(ignore_permissions=True)
    else:
        upgrade_delivery_mode()
    from . import dashboard
    dashboard.setup()


def upgrade_delivery_mode():
    """Existing coordinators remain selected. An empty lab starts on Calling Flows."""
    dt="AI Funnel Settings"
    if not frappe.db.get_single_value(dt, "delivery_mode"):
        legacy = frappe.db.get_single_value(dt, "dgx_url")
        frappe.db.set_single_value(dt, "delivery_mode", flow_binding.LEGACY if legacy else flow_binding.FLOW)


def validate_settings(s):
    direct = phone_routes.inbound_only(s)
    if not direct:
        window(now_datetime(), s)
    for key, low, high in [
        ("max_attempts",1,5),("max_concurrent",1,100),("calls_per_second",1,20),
        ("timeout_seconds",1,30),("max_retries",0,5),("failure_threshold",1,20),
        ("cooldown_minutes",1,1440),("silence_seconds",5,3600),
        ("reservation_seconds",10,180),("ring_seconds",3,60)
    ]:
        if direct and key not in ("ring_seconds", "reservation_seconds", "max_attempts"):
            continue
        if not low <= int(s.get(key) or 0) <= high:
            frappe.throw(f"{key} must be between {low} and {high}.")
    if s.ring_seconds >= s.reservation_seconds:
        frappe.throw("The reservation must outlast the ringing interval.")
    if not direct and s.get("review_user") and (s.review_user=="Guest" or not frappe.db.get_value("User",s.review_user,"enabled")):
        frappe.throw("Choose an enabled user for human review.")
    if not s.enabled or s.paused:
        return
    if not s.activated_at or any(s.has_value_changed(field) for field in ("enabled", "shadow_mode", "delivery_mode")):
        s.activated_at=now_datetime()
    problems=check(s)
    if problems:
        frappe.throw("<br>".join(frappe.utils.escape_html(p) for p in problems))


def authorized_creator(user,pipeline):
    from sriaas_clinic.api.crm_lead.guards import _has_team_leader_role, _is_privileged
    if (not user or not pipeline or user in ("Administrator","Guest")
            or not frappe.db.get_value("User",user,"enabled")
            or not (_has_team_leader_role(user) or _is_privileged(user))):
        return False
    # The clinic applies a second, record-level check for blank-owner leads.
    # A generic "create" permission alone misses the team's pipeline grants.
    probe=frappe.get_doc(dict(doctype="CRM Lead",lead_owner=None,owner=user,sr_lead_pipeline=pipeline))
    return bool(frappe.has_permission("CRM Lead","create",user=user,doc=probe))


def _password(s, name):
    value=s.get(name) or ""
    if value and not value.strip("*"):
        value=s.get_password(name,raise_exception=False) or ""
    return value


def delivery_checks(s):
    errors=[]
    mode=flow_binding.route(s)
    if mode==flow_binding.FLOW:
        try:
            calling_flows.validate_url(s.get("calling_flow_url"),s.company)
        except ValueError:
            errors.append("Use the published HTTPS Calling Flow URL for this Livkit company.")
        token=_password(s,"calling_flow_token")
        key=_password(s,"preflight_key")
        if not calling_flows.valid_token(token):
            errors.append("Set the live Calling Flow bearer token.")
        if key and not calling_flows.valid_token(key):
            errors.append("Use a URL-safe Before Call key with at least 32 characters.")
        secret=_password(s,"shared_secret")
        if (token and token==secret) or (key and key in (token,secret)):
            errors.append("Use separate credentials for webhook delivery, preflight and signed events.")
        if not s.get("flow_guard_confirmed"):
            errors.append("Verify that the dispatcher blocks dialing unless Frappe explicitly approves Before Call.")
    elif mode==flow_binding.LEGACY:
        url=urlparse(s.dgx_url or "")
        if (url.scheme!="https" or not url.hostname or url.username or url.password or
                url.query or url.fragment or url.path not in ("","/")):
            errors.append("Provide the approved legacy coordinator HTTPS origin.")
    else:
        errors.append("Choose one supported outbound delivery route.")
    return errors


def check(s):
    errors=[]
    direct = phone_routes.inbound_only(s)
    if not direct and get_system_timezone() not in ("Asia/Calcutta","Asia/Kolkata"):
        errors.append("Use the India site timezone before enabling the funnel.")
    routes = phone_routes.rows(s)
    inbound = phone_routes.inbound_pipelines(s)
    errors.extend(phone_routes.issues(s))
    if direct:
        if not s.browser_transfer_enabled:
            errors.append("Allow direct browser transfers for inbound calls.")
        if routes and not inbound:
            errors.append("Include an inbound number and trunk in Approved phone routes.")
        if not routes and not phone_routes.valid_trunk(s.care_trunk):
            errors.append("Enter the LiveKit inbound trunk ID for the business number.")
    else:
        if routes and flow_binding.route(s) != flow_binding.FLOW:
            errors.append("Use Calling Flow delivery with Approved phone routes.")
        if not (s.wa_channels or inbound):
            errors.append("Select dedicated WhatsApp channels or a dedicated inbound pipeline.")
    if direct or s.get("care_enabled"):
        from .care import readiness as care_readiness
        errors.extend(care_readiness(s))
    if not s.shadow_mode:
        if s.pilot_only:
            numbers=entries(s.pilot_numbers)
            if not numbers or not all(in_cohort(s,n) for n in numbers):
                errors.append("Provide authorised internal E.164 numbers for the pilot, excluding the business number.")
        if not direct:
            errors.extend(delivery_checks(s))
        secret = _password(s, "shared_secret")
        if len(secret.strip())<32 or secret!=secret.strip() or (not routes and not is_number(s.business_did)):
            errors.append("Set a signing secret of at least 32 characters and a valid business number.")
        if not direct and (not s.live_tested or not s.routes_confirmed):
            errors.append("Verify calling permission, carrier capacity, dedicated routing and legacy queue exclusions.")
        if not re.fullmatch("[A-Za-z0-9_-]{1,64}",s.company or ""):
            errors.append("Provide a valid Livkit company key.")
        pipelines = phone_routes.pipelines(s)
        if not direct and (not pipelines or not inbound <= pipelines):
            errors.append("List the dedicated pipelines, including the inbound pipeline if selected.")
        if any(not frappe.db.exists("SR Lead Pipeline",p) for p in pipelines):
            errors.append("Use existing SR Lead Pipeline names.")
        if inbound and not (s.inbound_platform and frappe.db.exists("SR Lead Platform",s.inbound_platform)):
            errors.append("Select the CRM platform for direct phone leads.")
        if any(not authorized_creator(s.inbound_user, pipeline) for pipeline in inbound):
            errors.append("The CRM service account needs permission to create unassigned leads in this pipeline, including protected source fields. Check its team and pipeline access.")
        from . import agents,whatsapp
        if s.browser_transfer_enabled:
            errors.extend(agents.preflight(s))
        if not direct and s.wa_channels:
            errors.extend(whatsapp.preflight(s))
        if inbound or not direct:
            errors.extend(assignment_checks(s))
    return errors


@frappe.whitelist()
def readiness():
    frappe.only_for("System Manager")
    s=frappe.get_single("AI Funnel Settings")
    s.shadow_mode=0
    return check(s)


def assignment_checks(s):
    from new_assignement_system.settings import get_settings
    from new_assignement_system.engine.rules import get_metadata_filters, _is_match_any, _matches_any
    existing = get_settings()
    errors = []
    if existing.enabled:
        if existing.fallback_user:
            errors.append("A global assignment fallback can claim managed leads.")
        for row in frappe.get_all("New Assignement System Rule", filters={"enabled":1},fields=["*"]):
            match_all = not _is_match_any(row)
            if match_all and row.pipeline and all(not _matches_any(row.pipeline,p) for p in phone_routes.pipelines(s)):
                continue
            if match_all and existing.enable_metadata_based_assignment and any(
                r.fieldname=="alf_enabled" and r.operator=="Not Equals" and str(r.value).strip()=="1"
                for r in get_metadata_filters(row.name)
            ):
                continue
            errors.append("Exclude alf_enabled = 1 from assignment rule " + row.name)
    for rule in frappe.get_all("Assignment Rule",filters={"document_type":"CRM Lead","disabled":0},
                               fields=["name","assign_condition"]):
        if "alf_enabled" not in (rule.assign_condition or ""):
            errors.append("Review the CRM Lead assignment restriction on " + rule.name)
    return errors
