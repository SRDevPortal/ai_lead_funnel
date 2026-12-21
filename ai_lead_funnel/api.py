"""Signed, narrowly scoped actions for the Livkit integration."""
import hmac
import json
import time
from datetime import timedelta
import frappe
from frappe.utils import now_datetime, get_datetime
from . import policy, agents, core, flow_binding, phone_routes

DENIED={"status":"blocked"}
OK={"status":"ok"}


def validate_preflight(f,a,s):
    from . import whatsapp
    now=now_datetime()
    if not (core.outbound_live(s) and f.permission_to_call and f.current_attempt==a.name
            and f.state=="Dispatching" and a.direction=="Outbound" and not a.counted
            and a.status in ("Submitting","Queued","Unknown")
            and f.attempt_count<s.max_attempts and a.date_started==now.date()
            and now-get_datetime(a.started_at)<timedelta(minutes=5)):
        return False
    lead=frappe.get_doc("CRM Lead",f.lead,for_update=True)
    if (a.get("cancel_requested") or not flow_binding.matches(a, s)
            or (flow_binding.is_flow(a) and (not a.sr_lead_pipeline
                or not s.get("flow_guard_confirmed") or lead.get("sr_lead_pipeline") != a.sr_lead_pipeline
                or core.number_for(lead) != a.number or (not phone_routes.rows(s) and a.did != s.business_did)))
            or lead.get("sr_lead_pipeline") not in policy.entries(s.pipelines)
            or lead.get("sr_dedupe_stage") in ("Pending","Processing","Waiting for Metadata","Failed")
            or not core.available(f,lead) or not whatsapp.ready(f)):
        return False
    promise=frappe.db.get_value("CRM Lead",f.lead,"vobiz_next_follow_up",for_update=True)
    return policy.allowed_now(now,s,f.last_attempt,get_datetime(promise) if promise else f.callback_at)


def make_attempt(f, s, number, direction="Outbound", call_id=None, *, did=None, trunk=None):
    if direction=="Outbound" and phone_routes.inbound_only(s):
        return
    now=now_datetime()
    key=policy.fingerprint(number,now.date())
    if frappe.db.exists(core.ATTEMPT,{"day_key":key}):
        return
    if f.last_attempt and get_datetime(f.last_attempt).date()>=now.date():
        return
    lead=frappe.get_doc("CRM Lead", f.lead, for_update=True)
    # A Calling Flow can choose among several outbound DIDs for the same pipeline.
    # Keep the DID empty until the trusted dispatcher binds one at Before Dial.
    if not phone_routes.rows(s):
        did = did or s.business_did
    a=frappe.get_doc(dict(doctype=core.ATTEMPT,funnel=f.name,lead=f.lead,
        delivery_mode=flow_binding.route(s) if direction=="Outbound" else "Inbound",
        sr_lead_pipeline=lead.get("sr_lead_pipeline"),
        route_key=flow_binding.route_key(s, lead.get("sr_lead_pipeline")) if direction=="Outbound" else None,
        direction=direction,day_key=key,date_started=now.date(),started_at=now,
        call_id=call_id or "",level=f.attempt_count+1,number=number,did=did,trunk=trunk,
        external_call_key=policy.fingerprint(s.company,call_id) if call_id else None,
        status="Claimed" if direction=="Outbound" else "Queued")).insert(ignore_permissions=True)
    core.put(f,state="Dispatching",current_attempt=a.name,level=a.level,wa_due_at=None,
             next_attempt=None,callback_at=None)
    core.sync(f)
    return a


def create_phone_lead(number,s,pipeline=None):
    from .install import authorized_creator
    pipeline = pipeline or s.inbound_pipeline
    if not authorized_creator(s.inbound_user,pipeline):
        return None
    previous=frappe.session.user
    try:
        frappe.set_user(s.inbound_user)
        return _insert_phone_lead(number,s,pipeline)
    finally:
        frappe.set_user(previous)


def _insert_phone_lead(number,s,pipeline):
    """Use CRM defaults plus both mandatory source dimensions for this site."""
    lead=frappe.new_doc("CRM Lead")
    lead.update(dict(first_name="Incoming enquiry",mobile_no=number,
        sr_lead_pipeline=pipeline,sr_lead_platform=s.inbound_platform,lead_owner=None))
    if phone_routes.inbound_only(s):
        # Only this signed phone intake opts into the funnel. Ordinary CRM inserts stay untouched.
        lead.update(dict(alf_enabled=1,alf_state="Screening"))
    try:
        lead._set_defaults()
    except ImportError as exc:
        # This local CRM install has residual metadata for a missing child
        # controller. Only a new, already defaulted parent with no children
        # can safely omit initialization of unused child defaults.
        if ("CRM Rolling Response Time" not in str(exc)
                or any(lead.get(df.fieldname) for df in lead.meta.get_table_fields())):
            raise
        lead._set_defaults=lambda: None
        try:
            return lead.insert()
        finally:
            del lead._set_defaults
    return lead.insert()


def incoming(b,s):
    from vobiz_system_call.api.webrtc import _incoming_patient
    from vobiz_click_to_call.services.safety import get_blocked_reason
    number=b.get("number")
    pipeline = phone_routes.inbound_pipeline(s, b)
    if (not core.live(s) or not pipeline or not policy.in_cohort(s,number)
            or ("trunk" in b and not phone_routes.valid_trunk(b["trunk"]))
            or not b.get("call_id") or get_blocked_reason(number)
            or frappe.db.exists(core.ATTEMPT, {"external_call_key": policy.fingerprint(s.company,b["call_id"])})):
        return DENIED
    patient,ambiguous=_incoming_patient(number)
    if patient or ambiguous or not core.sales_allowed(s,number):
        return DENIED
    meta=frappe.get_meta("CRM Lead")
    norm=[k for k in ("sr_mobile_norm","vobiz_mobile_last10","vobiz_phone_last10","vobiz_whatsapp_last10") if meta.has_field(k)]
    fields=[k for k in ("mobile_no","phone","whatsapp_no") if meta.has_field(k)]
    if not norm or not fields:
        return DENIED
    # An inbound route must never guess a customer from the newest shared number.
    conditions={k:number[-10:] for k in norm}
    for field in fields:
        conditions[field]=["in",[number,number[1:],number[-10:]]]
    candidates=frappe.get_all("CRM Lead",or_filters=conditions,fields=["name"],limit=4)
    genuine=[]
    for row in candidates:
        lead=frappe.get_doc("CRM Lead",row.name,for_update=True)
        if core.number_for(lead)!=number:
            return DENIED
        if policy.terminal(lead) not in ("Duplicate","Archived"):
            genuine.append(lead)
    if candidates and (len(candidates)>=4 or len(genuine)!=1):
        return DENIED
    if genuine:
        lead=genuine[0]
        if (phone_routes.rows(s) or phone_routes.inbound_only(s)) and lead.get("sr_lead_pipeline") != pipeline:
            return DENIED
    else:
        if not s.inbound_platform:
            return DENIED
        lead=create_phone_lead(number,s,pipeline)
        if not lead:
            return DENIED
    f=core.enroll(lead.name,"Phone")
    if not f or not core.available(f) or f.attempt_count>=s.max_attempts:
        return DENIED
    if f.state=="Dispatching" and f.current_attempt:
        prior=frappe.get_doc(core.ATTEMPT,f.current_attempt,for_update=True)
        # Only replace a local, unsubmitted outbound claim. Once a request
        # may have reached the carrier the same day must remain protected.
        if (prior.direction=="Outbound" and prior.status in ("Claimed","Retry")
                and not prior.counted and not prior.call_id):
            core.put(prior,status="Cancelled",ended_at=now_datetime(),day_key=None,
                     last_error="Incoming customer call superseded local queue")
            core.put(f,state="Screening",current_attempt=None)
    if f.state in core.ACTIVE:
        return DENIED
    a=make_attempt(f,s,number,"Inbound",b["call_id"],did=b["did"],trunk=b.get("trunk"))
    if not a:
        return DENIED
    if b.get("sip_id"):
        core.put(a,sip_id=str(b["sip_id"])[:140])
    if b.get("voice_revision"):
        core.put(a,voice_revision=str(b["voice_revision"])[:140])
    return dict(status="ok",attempt_id=a.name,lead_id=f.lead,summary=f.summary or "",
                customer_type="new_lead",sr_lead_pipeline=a.sr_lead_pipeline)


def _flow_permit(f, a, s, b):
    """Authorize only a matching queued call. Never infer permission from a webhook receipt."""
    if (b.get("lead_id") != f.lead or not b.get("call_id")
            or b.get("number") != a.number or not phone_routes.outbound_allowed(s, a, b)
            or b.get("sr_lead_pipeline") != a.sr_lead_pipeline
            or not validate_preflight(f, a, s)):
        return DENIED
    try:
        identifiers = flow_binding.identifiers(a, s.company, b)
    except ValueError:
        return DENIED
    if not a.get("dial_authorized_at"):
        identifiers.update(dial_authorized_at=now_datetime(), did=b.get("from_number", b.get("did")), trunk=b.get("trunk"))
    if identifiers:
        # external_call_key has a unique database index across all attempts.
        core.put(a, **identifiers)
    return dict(status="ok", attempt_id=a.name, call_id=a.call_id, lead_id=f.lead,
                customer_type="new_lead", sr_lead_pipeline=a.sr_lead_pipeline,
                call_summary=str(f.summary or "")[:800])


@frappe.whitelist(allow_guest=True, methods=["POST"])
def flow_preflight(**kwargs):
    """Bind a call and return the current lead context with a dedicated credential.

    The trusted server-side dispatcher calls this immediately before dialing.
    The credential cannot report outcomes, transfer a call, or access patient data.
    """
    request=frappe.request
    raw=request.get_data(cache=True)
    s=core.settings()
    key=s.get_password("preflight_key", raise_exception=False) if s.get("preflight_key") else None
    supplied=request.headers.get("X-Funnel-Preflight-Key", "")
    if (not key or len(key)<32 or len(raw)>4096 or not isinstance(supplied,str)
            or not hmac.compare_digest(key.encode(), supplied.encode())):
        frappe.throw("Unauthorized", frappe.PermissionError)
    try:
        b=json.loads(raw)
    except (ValueError, UnicodeError):
        return DENIED
    required={"company","lead_id","attempt_id","call_id","number","sr_lead_pipeline"}
    if (not isinstance(b,dict) or b.get("company")!=s.company
            or not required <= b.keys() <= required | {"execution_id","from_number","did","trunk"}
            or not all(isinstance(v,str) and 0<len(v)<=140 for v in b.values())):
        return DENIED
    b["type"]="preflight"
    return handle(b,s,flow_only=True)


def handle(b,s,flow_only=False):
    kind=b["type"]
    if kind=="inbound":
        return incoming(b,s)
    attempt=b.get("attempt_id")
    if not isinstance(attempt,str) or not attempt:
        return DENIED
    name=frappe.db.get_value(core.ATTEMPT,attempt,"funnel")
    if not name:
        return DENIED
    f=core.locked(name)
    a=frappe.get_doc(core.ATTEMPT,attempt,for_update=True)
    call=b.get("call_id")
    flow=flow_binding.is_flow(a)
    if a.funnel!=f.name or a.lead!=f.lead:
        return DENIED
    if a.call_id and a.call_id!=call and not (flow and kind=="flow_blocked" and not call):
        return DENIED
    if flow_only and not flow:
        return DENIED
    if kind=="preflight":
        if flow:
            return _flow_permit(f, a, s, b)
        return OK if validate_preflight(f,a,s) else DENIED
    if flow:
        if kind=="flow_blocked":
            # A signed rejection can beat the HTTP receipt. Require a known
            # correlation or retry the same event once the receipt arrives.
            if (a.get("dial_authorized_at") or a.counted or a.name!=f.current_attempt
                    or a.status not in ("Submitting","Queued","Unknown")):
                return DENIED
            if not a.call_id and not a.flow_execution_id and a.status=="Submitting":
                return {"status":"retry"}
            if not ((a.call_id and a.call_id==call) or
                    (a.flow_execution_id and b.get("execution_id")==a.flow_execution_id)):
                return DENIED
            try:
                updates=flow_binding.identifiers(a,s.company,b)
            except ValueError:
                return DENIED
            if updates:
                core.put(a, **updates)
            from .dispatch import no_send
            no_send(f, a, "Calling Flow stopped before dialing")
            return OK
        if not a.call_id or not call or not a.get("dial_authorized_at"):
            return DENIED
        if b.get("execution_id"):
            try:
                updates=flow_binding.identifiers(a,s.company,b)
            except ValueError:
                return DENIED
            if updates and kind in ("dialed","answered","ended"):
                core.put(a, **updates)
        if kind=="dialed":
            if a.name!=f.current_attempt or a.status not in ("Submitting","Queued","Connected","Unknown"):
                return DENIED
            if not a.dial_started_at:
                core.put(a,dial_started_at=now_datetime())
            return OK
        if kind=="ended":
            if b.get("outcome")=="technical" and (b.get("dialed") is not False or a.dial_started_at or a.answered_at or a.counted):
                return DENIED
            if b.get("outcome") not in ("unknown","technical") and not (
                    a.dial_started_at or a.answered_at or b.get("dialed") is True):
                return DENIED
    if not call and kind!="unknown":
        return DENIED
    if not a.call_id and call:
        if a.status not in ("Submitting","Unknown"):
            return DENIED
        core.put(a,call_id=call)
    if kind=="opt_out":
        core.qualify(f.name,"opt_out",evidence=b.get("evidence") or a.name)
        return OK
    if a.name!=f.current_attempt or a.status in ("Technical","Ended","Cancelled"):
        return DENIED
    if kind=="junk":
        core.qualify(f.name,"junk",reason=b.get("reason") or "Unrelated enquiry",
                     evidence=b.get("evidence") or a.name)
        return OK
    if kind in ("answered", "reserve", "transferring") and not phone_routes.sales_matches(s,a,b):
        return DENIED
    if kind=="answered":
        if f.state not in ("Dispatching","Connected") or not core.live(s) or not core.available(f):
            return DENIED
        if not a.answered_at:
            revision=str(b.get("voice_revision") or "")[:140]
            if revision and a.voice_revision and revision!=a.voice_revision:
                return DENIED
            # The customer leg cannot identify the later browser leg.
            core.put(a,status="Connected",answered_at=now_datetime(),trunk=a.get("trunk") or b.get("trunk"),
                     sip_id=str(b.get("sip_id") or a.sip_id or "")[:140],
                     voice_revision=revision or a.voice_revision)
            core.count(f,a)
            core.put(f,state="Connected",qualification="Workable")
            core.sync(f)
        return OK
    if kind=="callback":
        if f.state!="Connected" or not core.outbound_live(s) or not b.get("callback_at"):
            return DENIED
        requested=get_datetime(b["callback_at"])
        if (requested.tzinfo or requested<=now_datetime()
                or not f.permission_to_call or f.attempt_count>=s.max_attempts
                or not policy.allowed_now(requested,s,get_datetime(f.last_attempt))
                or not core.available(f)):
            return DENIED
        core.put(f,callback_at=requested)
        return OK
    if kind in ("reserve", "transferring"):
        from . import vobiz_transfer
        if not vobiz_transfer.matches(s, b, a.direction == "Inbound"):
            return {"status":"unavailable", "reason":"method_mismatch"}
    if kind=="vobiz_execute":
        return agents.execute_vobiz(f, a, s, b)
    if kind=="reserve":
        if not core.live(s) or not core.available(f):
            return DENIED
        if not s.browser_transfer_enabled:
            return {"status":"unavailable"}
        return agents.reserve(f,a,s,allowed=phone_routes.allowed_hashes(s,b),
                              via_api=b.get("transfer_method") == vobiz_transfer.METHOD)
    if kind=="provider_bound" and a.transfer_status in ("Transferring","Transferred","Unknown"):
        if b.get("reservation_id")!=a.reservation or not a.reservation:
            return DENIED
        return OK if agents.bind_provider(f,a,b.get("provider_uuid")) else DENIED
    if kind in ("transferring","transfer_failed","transfer_unknown","transferred"):
        if kind=="transferring" and (not core.live(s) or not s.browser_transfer_enabled or not core.available(f)):
            return DENIED
        if not agents.transfer_event(f,a,b):
            return DENIED
        if f.state not in core.FINAL:
            state={"transfer_unknown":"Unknown","transferred":"Transferred"}.get(kind,"Connected")
            if a.transfer_status == "Unknown":
                state="Unknown"
            core.put(f,state=state)
            core.sync(f,kind)
        return OK
    if (kind=="human_ended" and a.transfer_status=="Transferred" and a.provider_uuid
            and a.provider_uuid==b.get("provider_uuid") and a.reservation==b.get("reservation_id")):
        agents.finish_call(f,a)
        return OK
    if kind in ("unknown","ended"):
        if a.transfer_status in ("Transferred","Transferring","Unknown"):
            return DENIED
        outcome="unknown" if kind=="unknown" else b.get("outcome")
        if outcome not in ("connected","busy","rejected","no_answer","technical","unknown","voicemail"):
            return DENIED
        agents.cancel_pending(f,a)
        core.complete(f,a,outcome,b.get("summary"))
        if outcome in ("no_answer","busy","rejected","voicemail") and f.state=="Waiting" and f.wa_pending_since:
            frappe.enqueue("ai_lead_funnel.api.resume_chat", name=f.name, attempt=a.name, enqueue_after_commit=True)
        return OK
    return DENIED


def resume_chat(name,attempt):
    from . import whatsapp
    f=frappe.get_doc(core.FUNNEL,name)
    if f.current_attempt==attempt and f.state=="Waiting" and core.is_running():
        whatsapp.resume(f)


@frappe.whitelist(allow_guest=True,methods=["POST"])
def event(**kwargs):
    """Frappe provides transport. No authority derives from the Guest role."""
    raw=frappe.request.get_data(cache=True)
    headers=frappe.request.headers
    s=core.settings()
    secret=s.get_password("shared_secret",raise_exception=False) if s.shared_secret else None
    if len(raw)>32768 or not policy.authenticated(secret,headers.get("X-Funnel-Timestamp"),
            raw,headers.get("X-Funnel-Signature"),time.time()):
        frappe.throw("Unauthorized",frappe.PermissionError)
    b=json.loads(raw)
    if not isinstance(b,dict) or not s.company or b.get("company")!=s.company:
        frappe.throw("Invalid company",frappe.PermissionError)
    for key in ("type","event_id","attempt_id","call_id"):
        value=b.get(key,"")
        if not isinstance(value,str) or len(value)>140 or (not value and key in ("type","event_id")):
            frappe.throw("Invalid event")
    if len(raw)>16384 and b["type"] not in ("reserve", "care_reserve"):
        return DENIED
    if b["type"].startswith("care_"):
        # Clinical responses never enter the ordinary sales event cache.
        from .care import process
        return process(b,s)
    # Never reuse a cached go-ahead when permission or account status changed.
    if b["type"]=="preflight":
        return handle(b,s)
    key="dgx-"+policy.fingerprint(b["company"], b["event_id"])
    digest=policy.fingerprint(json.dumps(b,sort_keys=True))
    with frappe.cache.lock(frappe.cache.make_key(key),timeout=45,blocking_timeout=5):
        existing=frappe.db.get_value(core.EVENT,{"event_id":key},["digest","response"],as_dict=True,for_update=True)
        if existing:
            if existing.digest!=digest:
                frappe.throw("Conflicting replay",frappe.PermissionError)
            response = json.loads(existing.response)
            # Delivery replay must not re-authorize a second carrier request.
            # A repeated reservation can only return the original, still valid hold.
            if b["type"]=="transferring":
                return DENIED
            if b["type"]=="reserve" and response.get("status")=="reserved":
                current=handle(b,s)
                return current if current==response else DENIED
            return response
        reply=handle(b,s)
        if reply.get("status")=="retry":
            return reply
        frappe.get_doc(dict(doctype=core.EVENT,event_id=key,kind=b["type"],status=reply["status"],
            digest=digest,response=json.dumps(reply),attempt=b.get("attempt_id") or None,
            funnel=frappe.db.get_value(core.ATTEMPT,b["attempt_id"],"funnel") if b.get("attempt_id") else None)
            ).insert(ignore_permissions=True,ignore_links=True)
        frappe.db.commit()
        return reply


@frappe.whitelist(methods=["POST"])
def pause_lead(name,paused=1):
    frappe.only_for("System Manager")
    f=core.locked(name)
    if str(paused) not in ("0","1") or f.shadow or f.state in core.FINAL:
        frappe.throw("Choose pause or resume on an active funnel.")
    flag=int(paused)
    if flag:
        core.queue_cancel(f)
        if f.current_attempt and f.state in core.ACTIVE:
            agents.cancel_pending(f,frappe.get_doc(core.ATTEMPT,f.current_attempt,for_update=True))
    core.put(f,paused=flag)
    core.sync(f)
    core.audit("Manual pause" if flag else "Manual resume","Done",name)
    return OK


@frappe.whitelist(methods=["POST"])
def resolve_unknown(name, outcome, attempt, evidence):
    frappe.only_for("System Manager")
    f=core.locked(name)
    if (f.shadow or f.state!="Unknown" or not attempt or f.current_attempt!=attempt
            or outcome not in ("connected","no_answer","busy","rejected","technical")
            or not isinstance(evidence,str) or not 5<=len(evidence.strip())<=140):
        frappe.throw("Choose a verified outcome for an unresolved call.")
    a=frappe.get_doc(core.ATTEMPT,f.current_attempt,for_update=True)
    if (a.status!="Unknown" or a.funnel!=f.name or a.lead!=f.lead
            or (a.get("dial_started_at") and outcome=="technical")
            or ((a.answered_at or a.counted) and outcome!="connected")):
        frappe.throw("The outcome conflicts with the recorded attempt.")
    if a.transfer_status in ("Transferred","Transferring","Unknown"):
        frappe.throw("Verify the human leg first.")
    agents.cancel_pending(f,a)
    core.complete(f,a,outcome)
    core.audit("Manual reconciliation","Done",name,a.name,error=outcome+" / "+evidence.strip())
    return OK
