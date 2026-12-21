"""Authoritative lead lifecycle. Serialize transitions on one funnel row.
Network actions belong in the dispatcher after the claiming transaction commits.
"""
from datetime import timedelta
import frappe
from frappe.utils import now_datetime, get_datetime, cint
from . import phone_routes, policy
from .care_identity import sales_allowed

FUNNEL = "AI Lead Funnel"
ATTEMPT = "AI Lead Attempt"
EVENT = "AI Funnel Event"
ACTIVE = ("Dispatching","Connected","Transferred","Unknown")
FINAL = ("Review","Stopped")


def settings():
    return frappe.get_single("AI Funnel Settings")


def is_running():
    s = settings()
    return bool(s.enabled and not s.paused and not phone_routes.inbound_only(s))


def live(s):
    return bool(s.enabled and not s.paused and not s.shadow_mode)


def outbound_live(s):
    return live(s) and not phone_routes.inbound_only(s)


def locked(name):
    return frappe.get_doc(FUNNEL, name, for_update=True)


def audit(kind, status, funnel=None, attempt=None, error=None, **kwargs):
    return frappe.get_doc(dict(doctype=EVENT, event_id=frappe.generate_hash(length=32), kind=kind,
        status=status, funnel=funnel, attempt=attempt, error=(error or "")[:500], **kwargs)).insert(ignore_permissions=True)


def put(doc, **values):
    frappe.db.set_value(doc.doctype, doc.name, values)
    doc.update(values)
    return doc


def sync(f, outcome=None):
    if f.shadow:
        return
    values=dict(alf_enabled=1, alf_level=f.level, alf_state=f.state,
        alf_attempts=f.attempt_count, alf_junk_reason=f.junk_reason,
        alf_last_call=f.last_attempt, alf_next_call=f.next_attempt,
        alf_agent=f.previous_agent, alf_paused=f.paused)
    if outcome:
        values["alf_outcome"]=outcome[:140]
    frappe.db.set_value("CRM Lead",f.lead,values,update_modified=False)


def number_for(lead):
    from vobiz_click_to_call.services.numbers import normalize_phone_number
    return normalize_phone_number(lead.get("mobile_no") or lead.get("phone") or lead.get("whatsapp_no"))


def before_lead(doc, method=None):
    s=settings()
    if (outbound_live(s) and doc.get("sr_lead_pipeline") in policy.entries(s.pipelines)
            and not doc.get("sr_source_patient") and not policy.terminal(doc)
            and policy.in_cohort(s,number_for(doc)) and sales_allowed(s,number_for(doc))):
        doc.alf_enabled=1
        doc.alf_state="Screening"
        doc.lead_owner=None


def after_lead(doc, method=None):
    if doc.get("alf_enabled") and is_running():
        frappe.enqueue("ai_lead_funnel.core.post_insert",lead=doc.name,enqueue_after_commit=True)


def post_insert(lead):
    if frappe.db.exists("CRM Lead",lead) and not frappe.db.exists(FUNNEL,{"lead":lead}):
        doc=frappe.get_doc("CRM Lead",lead)
        if doc.get("alf_enabled"):
            enroll(lead,"WhatsApp")


def enroll(lead_name, source="WhatsApp", conversation=None):
    s=settings()
    if not s.enabled or s.paused or (phone_routes.inbound_only(s) and source != "Phone"):
        return
    lead=frappe.get_doc("CRM Lead",lead_name,for_update=True)
    if not s.shadow_mode and lead.get("sr_lead_pipeline") not in phone_routes.pipelines(s):
        return
    if not s.shadow_mode and not policy.in_cohort(s,number_for(lead)):
        return
    if not sales_allowed(s,number_for(lead)):
        return
    name=frappe.db.get_value(FUNNEL,{"lead":lead_name},"name",for_update=True)
    if name:
        f=locked(name)
        if bool(f.shadow)!=bool(s.shadow_mode):
            return
        if conversation and not f.conversation and f.state=="Screening":
            put(f,conversation=conversation)
        if conversation and f.conversation!=conversation:
            return
        return f
    if policy.terminal(lead) or lead.get("sr_source_patient"):
        return
    number=number_for(lead)
    if not policy.is_number(number):
        return
    if not s.shadow_mode and lead.lead_owner and not lead.get("alf_enabled"):
        return
    f=frappe.get_doc(dict(doctype=FUNNEL,lead=lead_name,source=source,conversation=conversation,
        qualification="Pending",state="Screening",level=1,attempt_count=0,shadow=s.shadow_mode,
        customer_key=policy.fingerprint(number),origin_campaign=lead.get("campaign"),
        sr_lead_pipeline=lead.get("sr_lead_pipeline"),language=lead.get("lead_lan"),
        permission_to_call=0 if phone_routes.inbound_only(s) else (
            s.wa_callback_permission if source=="WhatsApp" else s.inbound_callback_permission)))
    f.insert(ignore_permissions=True)
    sync(f)
    return f


def linked_invoice(lead):
    rows=frappe.db.sql("""select si.name from `tabSales Invoice` si
        inner join `tabPatient Encounter` pe on si.source_encounter=pe.name
        where pe.sr_source_crm_lead=%s and si.docstatus<2 and ifnull(si.is_return,0)=0
        order by si.docstatus desc, si.creation desc limit 1""",(lead,))
    return rows[0][0] if rows else None


def sale_evidence(f,lead):
    """A withdrawal must never erase an existing order or invoice."""
    invoice=linked_invoice(f.lead) or f.invoice
    if invoice:
        return "Sales Invoice",invoice
    status=str(lead.get("status") or "").strip().casefold()
    if status=="order placed" or f.stop_reason=="Order Placed":
        return "Order Placed",None
    if status=="converted" or lead.get("converted") or f.stop_reason=="Converted":
        return "Converted",None
    return None,None


def queue_cancel(f):
    if f.current_attempt and f.state in ("Dispatching","Unknown"):
        frappe.db.set_value(ATTEMPT, f.current_attempt, "cancel_requested", 1)
        audit("Cancel","Pending",f.name,f.current_attempt,due_at=now_datetime())


def stop(f, reason, invoice=None):
    if f.state=="Stopped" and f.stop_reason==reason and f.invoice==invoice:
        return False
    queue_cancel(f)
    if f.current_attempt and f.state in ACTIVE:
        from . import agents
        agents.cancel_pending(f,frappe.get_doc(ATTEMPT,f.current_attempt))
    if f.review_task and frappe.db.get_value("ToDo",f.review_task,"status")=="Open":
        frappe.db.set_value("ToDo",f.review_task,"status","Closed")
    put(f,state="Stopped",stop_reason=reason,invoice=invoice,next_attempt=None,wa_due_at=None,callback_at=None)
    sync(f,reason)
    audit("Stop","Done",f.name,f.current_attempt,error=reason)
    return False


def available(f, lead=None):
    from vobiz_click_to_call.services.safety import get_blocked_reason
    if f.shadow or f.state=="Stopped":
        return False
    lead=lead or frappe.get_doc("CRM Lead",f.lead,for_update=True)
    reason=policy.terminal(lead)
    if reason and reason.casefold()!="human review needed":
        return stop(f,reason)
    invoice=linked_invoice(lead.name)
    if invoice:
        return stop(f,"Sales Invoice",invoice)
    if f.state=="Review":
        return False
    if reason or lead.get("sr_source_patient"):
        return stop(f,reason or "Existing patient")
    number=number_for(lead)
    if not policy.is_number(number) or policy.fingerprint(number)!=f.customer_key:
        return stop(f,"Contact changed - review required")
    if get_blocked_reason(number,"CRM Lead",lead.name):
        return stop(f,"Do Not Call")
    s=settings()
    if not sales_allowed(s,number):
        return stop(f,"Patient lookup requires review")
    return not f.paused and not lead.get("alf_paused") and policy.in_cohort(s,number)


def recheck(funnel_name):
    f=locked(funnel_name)
    if not f.shadow and f.state=="Stopped":
        sale,invoice=sale_evidence(f,frappe.get_doc("CRM Lead",f.lead,for_update=True))
        if sale:
            stop(f,sale,invoice)
        return False
    ok=available(f)
    if ok and f.state in ("Waiting","Queued") and not phone_routes.inbound_only(settings()):
        promised=frappe.db.get_value("CRM Lead",f.lead,"vobiz_next_follow_up")
        if promised and get_datetime(promised)>now_datetime() and get_datetime(promised)!=f.callback_at:
            put(f,callback_at=promised,next_attempt=policy.next_slot(now_datetime(),settings(),f.last_attempt,get_datetime(promised)))
            sync(f)
    return ok


def changed(doc, method=None):
    if getattr(frappe.flags,"in_install",False) or getattr(frappe.flags,"in_migrate",False):
        return
    if doc.doctype=="CRM Lead":
        if not doc.get("alf_enabled"):
            return
        lead=doc.name
    elif doc.doctype=="Patient Encounter":
        lead=doc.get("sr_source_crm_lead")
    else:
        lead=doc.get("source_encounter") and frappe.db.get_value("Patient Encounter",doc.source_encounter,"sr_source_crm_lead")
    if lead:
        name=frappe.db.get_value(FUNNEL,{"lead":lead},"name")
        if name:
            frappe.enqueue("ai_lead_funnel.core.recheck",funnel_name=name,enqueue_after_commit=True)


def lead_permissions(user=None):
    user=user or frappe.session.user
    if user=="Administrator" or set(frappe.get_roles(user)) & {"System Manager","Sales Manager"}:
        return ""
    if not frappe.db.has_column("CRM Lead","alf_enabled"):
        return ""
    escaped=frappe.db.escape(user)
    return ("(ifnull(`tabCRM Lead`.alf_enabled,0)=0 or "
            f"(`tabCRM Lead`.lead_owner={escaped} and `tabCRM Lead`.alf_state in ('Transferred','Review')))")


def qualify(funnel_name,decision,reason="",evidence="",summary="",callback_at=None):
    from vobiz_click_to_call.services.safety import block_number
    if decision not in ("opt_out","junk","workable","unclear"):
        raise ValueError("Unknown qualification")
    f=locked(funnel_name)
    s=settings()
    if (not s.enabled or s.paused) and decision!="opt_out":
        return
    reason="Do Not Call" if decision=="opt_out" else str(reason or "")[:500]
    if f.shadow or (s.shadow_mode and decision!="opt_out"):
        if f.shadow:
            put(f,qualification=decision,junk_reason=reason,evidence=str(evidence)[:500],wa_due_at=None)
            audit("Shadow screening","Done",f.name,error=decision)
        return
    lead=frappe.get_doc("CRM Lead",f.lead,for_update=True)
    if decision in ("junk","opt_out"):
        if decision=="junk" and (f.state in FINAL or policy.terminal(lead) or linked_invoice(f.lead)):
            return recheck(f.name)
        update={"status":"Junk"}
        sale=invoice=None
        if decision=="opt_out":
            sale,invoice=sale_evidence(f,lead)
            if sale:
                update.clear()
            update["vobiz_do_not_call"]=1
            number=number_for(lead)
            if policy.fingerprint(number)!=f.customer_key:
                return stop(f,"Contact mismatch - opt-out needs review")
            block_number(phone_number=number,reason="Do Not Call",reference_doctype="CRM Lead",reference_name=f.lead)
        frappe.db.set_value("CRM Lead",f.lead,update)
        put(f,qualification="Junk",junk_reason=reason,evidence=str(evidence or "")[:500])
        if sale:
            audit("Opt out after sale","Done",f.name,f.current_attempt)
            stop(f,sale,invoice)
            sync(f,"Do Not Call")
            return False
        return stop(f,"Do Not Call" if decision=="opt_out" else "Junk")
    if f.state not in ("Screening","Hold","Queued","Waiting") or not available(f,lead):
        return
    if decision=="unclear" or phone_routes.inbound_only(s):
        return
    promise=get_datetime(callback_at) if callback_at else f.callback_at
    due=policy.next_slot(now_datetime(),s,f.last_attempt,promise)
    if not f.permission_to_call:
        put(f,state="Hold",qualification="Workable",stop_reason="Calling permission required",wa_due_at=None)
    else:
        put(f,state="Queued" if not f.attempt_count else "Waiting",qualification="Workable",
            summary=str(summary or f.summary or "")[:1200],next_attempt=due,callback_at=promise,
            wa_due_at=None,stop_reason=None,evidence=str(evidence or "")[:500])
    sync(f)
    if f.state=="Queued" and due<=now_datetime():
        frappe.enqueue("ai_lead_funnel.dispatch.tick",enqueue_after_commit=True)


def review(f):
    if not f.review_task:
        possible = (f.previous_agent, frappe.db.get_value("CRM Lead", f.lead, "lead_owner"),
                    settings().get("review_user"))
        assignee = next((user for user in possible if user and user!="Guest"
                         and frappe.db.get_value("User",user,"enabled")), "Administrator")
        task=frappe.get_doc(dict(doctype="ToDo",description="Review CRM lead after final AI attempt",
            reference_type="CRM Lead",reference_name=f.lead,allocated_to=assignee,
            status="Open")).insert(ignore_permissions=True)
        f.review_task=task.name
    frappe.db.set_value("CRM Lead",f.lead,"status","Human review needed")
    put(f,state="Review",stop_reason="Attempts exhausted",next_attempt=None,wa_due_at=None,review_task=f.review_task)
    sync(f,"Human review needed")


def count(f,a):
    if a.counted:
        return
    put(a,counted=1)
    put(f,last_attempt=a.started_at,attempt_count=cint(f.attempt_count)+1,level=a.level)


def complete(f,a,outcome,summary=None):
    if a.status in ("Ended","Technical","Cancelled"):
        return
    now=now_datetime()
    if outcome=="technical" and (a.get("dial_started_at") or a.answered_at or a.counted):
        # Never release a confirmed dial's daily key on conflicting evidence.
        outcome="unknown"
    if outcome=="unknown":
        put(a,status="Unknown",outcome=outcome,request_body=None)
        if f.state not in FINAL and f.current_attempt==a.name:
            put(f,state="Unknown",next_attempt=None)
            sync(f,outcome)
        return
    if outcome=="technical" and not a.answered_at and not a.counted:
        put(a,status="Technical",ended_at=now,outcome=outcome,day_key=None)
        if f.state not in FINAL and f.current_attempt==a.name:
            # No carrier attempt occurred. Only retry a confirmed pre-dial failure.
            failures=frappe.db.count(ATTEMPT,{"funnel":f.name,"status":"Technical","level":a.level})
            s=settings()
            state="Hold" if phone_routes.inbound_only(s) or failures>s.max_retries else "Queued"
            put(f,state=state,current_attempt=None,next_attempt=now+timedelta(minutes=5) if state=="Queued" else None)
            sync(f,outcome)
        return
    count(f,a)
    put(a,status="Ended",ended_at=now,outcome=outcome,
        summary=str(summary or a.summary or "")[:1200],duration=max(0,int((now-get_datetime(a.started_at)).total_seconds())))
    if f.state in FINAL or f.current_attempt!=a.name:
        return
    # A pause prevents new calls. It must not strand an ended attempt.
    available(f)
    if f.state in FINAL:
        return
    s=settings()
    if phone_routes.inbound_only(s):
        # Keep the result and owner, but never create a follow-up from this call.
        put(f,state="Hold",stop_reason=phone_routes.TRANSFERS,next_attempt=None,
            callback_at=None,wa_due_at=None,summary=a.summary or f.summary)
        sync(f,outcome)
        return
    if f.attempt_count>=s.max_attempts:
        review(f)
        return
    promised=f.callback_at
    human=frappe.db.get_value("CRM Lead",f.lead,"vobiz_next_follow_up")
    if human and get_datetime(human)>now:
        promised=get_datetime(human)
    if promised and get_datetime(promised)<=now:
        promised=None
    due=policy.next_slot(now,s,get_datetime(f.last_attempt),promised)
    put(f,level=f.attempt_count+1,state="Waiting",next_attempt=due,callback_at=promised,
        summary=a.summary or f.summary,wa_due_at=None)
    sync(f,outcome)


def human_outcome(funnel_name,attempt_name,agent,disposition,callback_at=None):
    f=locked(funnel_name)
    a=frappe.get_doc(ATTEMPT,attempt_name,for_update=True)
    if a.funnel!=f.name or a.agent!=agent or a.transfer_status!="Transferred":
        return
    if a.status in ("Ended","Technical","Cancelled"):
        recheck(f.name)
        return
    put(a,disposition=str(disposition or "")[:140])
    if f.current_attempt!=a.name:
        return
    put(f,previous_agent=agent,callback_at=get_datetime(callback_at) if callback_at else None)
    complete(f,a,"human")
    recheck(f.name)
