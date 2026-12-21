"""Local scheduler, admission control and bounded delivery. No idle HTTP checks."""
from datetime import timedelta
from email.utils import parsedate_to_datetime
import json
import random
import time
import requests
import frappe
from frappe.utils import now_datetime, get_datetime
from redis.exceptions import LockNotOwnedError
from . import core, policy, whatsapp, agents, api, flow_binding

BUSY=("Claimed","Preparing","Submitting","Queued","Connected","Retry","Unknown")


def retry_seconds(header,tries):
    if header:
        try:
            return max(1,int(header))
        except (TypeError, ValueError):
            try:
                return max(1,int(parsedate_to_datetime(header).timestamp()-time.time())+1)
            except (ValueError, TypeError, OverflowError):
                pass
    return min(60,2**tries)+random.randint(0,3)


def send(s,path,body):
    """Only a definite rejection permits retry. A timeout could mean a successful dial."""
    secret=s.get_password("shared_secret")
    if not secret or not s.dgx_url.startswith("https://"):
        return "auth",{},None
    stamp=str(int(time.time()))
    raw=body.encode("utf-8")
    try:
        response=requests.post(s.dgx_url.rstrip("/")+path,data=raw,
            timeout=(3,int(s.timeout_seconds)),allow_redirects=False,headers={
                "Content-Type":"application/json","X-Funnel-Timestamp":stamp,
                "X-Funnel-Signature":policy.signature(secret,stamp,raw)})
    except requests.exceptions.ConnectTimeout:
        return "retry",{},None
    except requests.RequestException:
        return "unknown",{},None
    if response.status_code in (401,403):
        return "auth",{},None
    if response.status_code==429:
        return "retry",{},response.headers.get("Retry-After")
    if response.status_code!=200:
        return "unknown",{},None
    try:
        data=response.json()
        if isinstance(data,dict) and data.get("status") in ("queued","accepted","blocked"):
            return data["status"],data,None
    except ValueError:
        pass
    return "unknown",{},None


def paused():
    return bool(frappe.cache.get_value("alf-dgx-break"))


def breaker(s,result,wait=0):
    if result in ("queued","accepted"):
        frappe.cache.delete_value("alf-dgx-errors")
        return
    if result=="blocked":
        return
    key=frappe.cache.make_key("alf-dgx-errors")
    n=frappe.cache.incr(key)
    frappe.cache.expire(key,3600)
    if result=="auth" or n>=s.failure_threshold or wait:
        seconds=max(wait,int(s.cooldown_minutes)*60 if n>=s.failure_threshold else 1)
        first=not paused()
        frappe.cache.set_value("alf-dgx-break",1,expires_in_sec=seconds)
        if result=="auth":
            frappe.db.set_single_value("AI Funnel Settings","paused",1)
        if first:
            core.audit("Call delivery protection","Error",error=f"Dispatch suspended. Reason {result}.")
            frappe.log_error(title="AI funnel dispatch suspended",message=f"Voice delivery response {result}. Check the funnel dashboard.")


def eligible(f,s,now):
    if (not core.outbound_live(s) or f.shadow or f.paused or not f.permission_to_call
            or f.state not in ("Waiting","Queued") or not f.next_attempt or f.next_attempt>now
            or f.attempt_count>=s.max_attempts or not core.available(f)):
        return False
    if not whatsapp.ready(f):
        return False
    lead=frappe.get_doc("CRM Lead",f.lead,for_update=True)
    if lead.get("sr_lead_pipeline") not in policy.entries(s.pipelines):
        return False
    if lead.get("sr_dedupe_stage") in ("Pending","Processing","Waiting for Metadata","Failed"):
        return False
    promise=f.callback_at
    if lead.get("vobiz_next_follow_up") and get_datetime(lead.vobiz_next_follow_up)>now:
        promise=get_datetime(lead.vobiz_next_follow_up)
    when=policy.next_slot(now,s,f.last_attempt,promise)
    if when>now:
        core.put(f,next_attempt=when,callback_at=promise)
        core.sync(f)
        return False
    return True


def claim(s,now):
    if not core.outbound_live(s):
        return
    active=frappe.db.count(core.ATTEMPT,{"status":["in",BUSY]})
    late=frappe.get_all(core.ATTEMPT,filters={"status":"Retry","next_retry":["<=",now]},
                        fields=["name","funnel"],limit=1,order_by="next_retry")
    if late:
        f=core.locked(late[0].funnel)
        a=frappe.get_doc(core.ATTEMPT,late[0].name,for_update=True)
        if a.status=="Retry" and f.current_attempt==a.name and f.state=="Dispatching":
            core.put(a,status="Claimed",next_retry=None)
            return a.name
        if a.status=="Retry":
            core.put(a,status="Cancelled",day_key=None,ended_at=now)
        return
    if active>=s.max_concurrent:
        return
    rows=frappe.db.sql("""select name from `tabAI Lead Funnel`
        where state in ('Waiting','Queued') and paused=0 and shadow=0 and permission_to_call=1
        and next_attempt<=%s order by (callback_at is null),next_attempt,creation,name limit 25""",(now,),pluck=True)
    for name in rows:
        f=core.locked(name)
        if not eligible(f,s,now):
            if f.state in ("Waiting","Queued") and f.next_attempt and f.next_attempt<=now:
                core.put(f,next_attempt=now+timedelta(minutes=1))
            continue
        number=core.number_for(frappe.get_doc("CRM Lead",f.lead))
        a=api.make_attempt(f,s,number)
        if a:
            return a.name
        core.put(f,next_attempt=policy.next_slot(now,s,now))
        core.sync(f)


def tick():
    s=core.settings()
    if not core.outbound_live(s) or paused():
        return
    lock=frappe.cache.lock(frappe.cache.make_key("alf-dispatch"),timeout=30,blocking_timeout=0)
    if not lock.acquire(blocking=False):
        return
    try:
        key=frappe.cache.make_key("alf-cps-"+str(int(time.time())))
        for _ in range(int(s.calls_per_second)):
            if int(frappe.cache.get(key) or 0)>=s.calls_per_second:
                break
            name=claim(s,now_datetime())
            frappe.db.commit()
            if not name:
                break
            frappe.cache.incr(key)
            frappe.cache.expire(key,3)
            frappe.enqueue("ai_lead_funnel.dispatch.deliver",attempt=name,job_id="alf-send-"+name,
                           queue="short",deduplicate=True)
    finally:
        try:
            lock.release()
        except LockNotOwnedError:
            pass


def no_send(f,a,reason):
    core.put(a,status="Cancelled",ended_at=now_datetime(),day_key=None,last_error=reason,request_body=None)
    if f.current_attempt==a.name and f.state in ("Dispatching","Unknown"):
        core.put(f,state="Hold",current_attempt=None,stop_reason=reason)
        core.sync(f,reason)


def deliver(attempt):
    ref=frappe.db.get_value(core.ATTEMPT,attempt,"funnel")
    if not ref:
        return
    f=core.locked(ref)
    a=frappe.get_doc(core.ATTEMPT,attempt,for_update=True)
    if a.status!="Claimed":
        return
    s=core.settings()
    if not (core.outbound_live(s) and not paused() and core.available(f) and f.current_attempt==attempt and f.state=="Dispatching"):
        return no_send(f,a,"Dispatch no longer eligible")
    if not flow_binding.matches(a, s):
        return no_send(f, a, "Calling route changed before delivery")
    core.put(a,status="Preparing")
    frappe.db.commit()
    notice=(f.source!="WhatsApp" or f.attempt_count>0 or whatsapp.notify(f))
    frappe.db.commit()
    s=core.settings()
    f=core.locked(ref)
    a=frappe.get_doc(core.ATTEMPT,attempt,for_update=True)
    if not notice:
        return no_send(f,a,"Call notice not confirmed")
    core.put(a,status="Submitting")
    if paused() or not api.validate_preflight(f,a,s):
        return no_send(f,a,"Final eligibility check declined")
    flow=flow_binding.is_flow(a)
    if flow:
        from . import calling_flows
        lead=frappe.get_doc("CRM Lead", f.lead, for_update=True)
        try:
            body=a.request_body or calling_flows.build_body(s, f, a, lead)
            if not flow_binding.same_destination(a, lead, json.loads(body)):
                return no_send(f,a,"Calling Flow destination changed")
        except (TypeError, ValueError):
            return no_send(f,a,"Invalid Calling Flow request")
    else:
        body=a.request_body or json.dumps(dict(event_id=a.name,attempt_id=a.name,lead_id=f.lead,
            number=a.number,level=a.level,summary=f.summary or "",consent_to_call=True,
            company=s.company),separators=(",",":"))
    core.put(a,request_body=body,attempts_sent=(a.attempts_sent or 0)+1)
    frappe.db.commit()
    if flow:
        result,data,header=calling_flows.send(s, body)
    else:
        result,data,header=send(s,"/v1/attempts",body)
    f=core.locked(ref)
    a=frappe.get_doc(core.ATTEMPT,attempt,for_update=True)
    # Before Call, or even an answer, may arrive before the webhook responds.
    # Merge the IDs while holding the same attempt lock. Never move backwards.
    if flow and result in ("accepted","queued"):
        try:
            identifiers=flow_binding.identifiers(a, s.company, data)
        except ValueError:
            core.audit("Calling Flow mismatch","Error",f.name,a.name,
                       error="Verify the workflow and call IDs before retrying.")
            if a.status=="Submitting":
                core.complete(f,a,"unknown")
            return
        core.put(a, request_body=None, **identifiers)
    if a.status!="Submitting":
        return
    if flow and a.get("dial_authorized_at") and result not in ("accepted","queued"):
        # Positive preflight is stronger evidence than a lost webhook reply.
        result="accepted"
    if result in ("accepted","queued") and (a.get("flow_execution_id") or a.call_id or data.get("call_id")):
        core.put(a,status="Queued",call_id=a.call_id or data.get("call_id") or None,request_body=None,
                 voice_revision=str(data.get("voice_revision") or a.voice_revision or "")[:140])
        if f.state in core.FINAL or f.paused or not core.outbound_live(core.settings()):
            core.audit("Cancel","Pending",f.name,a.name,due_at=now_datetime())
    elif result=="retry" and a.attempts_sent<=s.max_retries:
        delay=retry_seconds(header,a.attempts_sent)
        core.put(a,status="Retry",next_retry=now_datetime()+timedelta(seconds=delay))
        breaker(s,result,delay)
        return
    elif result in ("auth","blocked","retry"):
        no_send(f,a,"Voice delivery rejected the request: "+result)
    else:
        result="unknown"
        core.put(a,request_body=None)
        core.complete(f,a,"unknown")
    breaker(s,result)


def cancel(name):
    e=frappe.get_doc(core.EVENT,name,for_update=True)
    if e.status!="Pending":
        return
    a=frappe.get_doc(core.ATTEMPT,e.attempt,for_update=True)
    if a.status in ("Ended","Technical","Cancelled"):
        return core.put(e,status="Done")
    # Native Calling Flows do not expose a cancel endpoint. Revoking the
    # permit stops a queued call at preflight. Already-authorized calls
    # need an operator to check the provider; never fake a cancellation.
    if flow_binding.is_flow(a):
        if a.get("dial_authorized_at"):
            return core.put(e,status="Error",error="Dial already authorized. Verify carrier outcome.")
        core.put(a, cancel_requested=1)
        return core.put(e,status="Done",error="Before Call permission revoked. No carrier cancel sent.")
    s=core.settings()
    if not flow_binding.matches(a,s):
        return core.put(e,status="Error",error="Original coordinator changed. Check cancellation manually.")
    core.put(e,status="Processing",tries=(e.tries or 0)+1,
             due_at=now_datetime()+timedelta(minutes=2))
    frappe.db.commit()
    result,_,header=send(s,"/v1/cancel",json.dumps(dict(attempt_id=a.name,call_id=a.call_id or "",company=s.company)))
    if result=="accepted":
        core.put(e,status="Done")
    elif result=="retry" and e.tries<=s.max_retries:
        core.put(e,status="Pending",due_at=now_datetime()+timedelta(seconds=retry_seconds(header,e.tries)))
    else:
        core.put(e,status="Error",error="Verify pending cancellation with the legacy coordinator")


def pump():
    """Run in a dedicated local job. Only due items enqueue external work."""
    whatsapp.sweep()
    for name in frappe.get_all(core.EVENT,filters={"kind":"Cancel","status":"Pending",
            "due_at":["<=",now_datetime()]},pluck="name",limit=20):
        frappe.enqueue("ai_lead_funnel.dispatch.cancel",name=name,queue="short",
                       job_id="alf-cancel-"+name,deduplicate=True)
    tick()


def repair():
    s=core.settings()
    # Previously reserved browser agents need cleanup even after a pause.
    if getattr(s,"care_enabled",0) or frappe.db.exists("AI Care Session",{"hold_until":["is","set"]}):
        from . import care_transfer
        care_transfer.sweep()
    if (not s.enabled and not frappe.db.exists(core.EVENT,{"kind":"Cancel","status":["in",["Pending","Processing"]]})
            and not frappe.db.exists("AI Agent Reservation",{"active_key":["is","set"]})
            and not frappe.db.exists(core.ATTEMPT,{"status":["in",BUSY]})):
        return
    agents.sweep()
    now=now_datetime()
    for name in frappe.get_all(core.EVENT,filters={"kind":"Cancel","status":"Processing",
            "due_at":["<=",now]},pluck="name",limit=20):
        e=frappe.get_doc(core.EVENT,name,for_update=True)
        if e.status=="Processing" and e.due_at<=now:
            core.put(e,status="Pending" if e.tries<=s.max_retries else "Error",due_at=now)
    for row in frappe.get_all(core.ATTEMPT,filters={"status":["in",["Claimed","Preparing","Submitting","Queued","Connected"]],
            "modified":["<",now-timedelta(minutes=2)]},fields=["name","funnel","status"],limit=100):
        f=core.locked(row.funnel)
        a=frappe.get_doc(core.ATTEMPT,row.name,for_update=True)
        if row.status!=a.status:
            continue
        if a.status=="Claimed":
            if not core.outbound_live(s):
                no_send(f,a,"Dispatch no longer eligible")
                continue
            frappe.enqueue("ai_lead_funnel.dispatch.deliver",attempt=a.name,job_id="alf-send-"+a.name,
                           enqueue_after_commit=True,deduplicate=True)
        elif a.status=="Preparing":
            no_send(f,a,"Check interrupted WhatsApp notice")
        elif (a.status=="Submitting" or (a.modified<now-timedelta(hours=1) and f.state!="Transferred")
                or (flow_binding.is_flow(a) and a.status=="Queued" and not a.dial_authorized_at
                    and a.started_at<now-timedelta(minutes=5))):
            core.complete(f,a,"unknown")
    frappe.db.commit()
    pump()
