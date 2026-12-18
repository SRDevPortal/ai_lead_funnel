"""Rollback-only bench integration checks. No model/telephony credentials required."""
import json
import time
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request
from datetime import datetime,timedelta
from unittest.mock import patch
import frappe
from . import core, api, dispatch, policy


def run():
    frappe.only_for("System Manager")
    if frappe.local.site!="localhost":
        frappe.throw("Run the rollback-only check on the local development site.")
    s=core.settings()
    assert s.paused and not s.enabled, "Requires paused, unactivated installation"
    assert s.max_attempts==5 and str(s.window_start).startswith("10:") and str(s.window_end).startswith("20:")
    first=datetime(2026,12,16,23,30)
    checks=[]
    unique="FNL-QA-"+frappe.generate_hash(length=10)
    def no_io(*args,**kwargs):
        raise AssertionError("Unexpected provider request or commit")
    def synthetic(idx):
        lead=frappe.new_doc("CRM Lead")
        lead.update(dict(name=unique+str(idx),first_name="Synthetic QA",mobile_no="+1202555017"+str(idx),
            status="New",sr_lead_pipeline="ALF QA",lead_owner=None,alf_enabled=1))
        # Bypass completely unrelated CRM after-insert, assignment, ad and notification hooks.
        lead.db_insert()
        f=core.enroll(lead.name,"Phone")
        assert f and f.permission_to_call
        return f
    def signal(a,kind,**kw):
        return api.handle(dict(type=kind,attempt_id=a.name,call_id=a.call_id,**kw),s)
    def signed(payload):
        secret=frappe.generate_hash(length=48)
        stamp=str(int(time.time()))
        raw=json.dumps(payload,separators=(",",":")).encode("utf-8")
        env=EnvironBuilder(method="POST",data=raw,content_type="application/json",headers={
            "X-Funnel-Timestamp":stamp,"X-Funnel-Signature":policy.signature(secret,stamp,raw)})
        original=getattr(frappe.local,"request",None)
        try:
            frappe.local.request=Request(env.get_environ())
            with patch.object(s,"shared_secret","****"),patch.object(s,"get_password",return_value=secret), \
                    patch.object(frappe.db,"commit",return_value=None):
                return api.event(**payload)
        finally:
            frappe.local.request=original
            env.close()
    def claim(f):
        a=api.make_attempt(f,s,core.number_for(frappe.get_doc("CRM Lead",f.lead)),call_id="test-"+f.name)
        core.put(a,status="Queued")
        return a
    try:
        s.update(dict(enabled=1,paused=0,shadow_mode=0,company="synthetic",delivery_mode="Legacy coordinator",pilot_only=1,
            pilot_numbers="\n".join("+1202555017"+str(i) for i in range(1,8)),
            inbound_callback_permission=1,business_did="+12025550167",pipelines="ALF QA",
            inbound_pipeline="ALF QA",phone_routes=[],browser_transfer_enabled=0))
        with patch.object(frappe.db,"commit",side_effect=no_io),patch("requests.Session.request",side_effect=no_io), \
                patch.object(frappe,"enqueue"),patch.object(core,"settings",return_value=s), \
                patch.object(core,"now_datetime",return_value=first) as clock, \
                patch.object(api,"now_datetime",return_value=first) as api_clock, \
                patch.object(dispatch,"now_datetime",return_value=first):
            f=synthetic(1)
            core.qualify(f.name,"workable",summary="Test")
            f=core.locked(f.name)
            assert dispatch.eligible(f,s,first)
            a=claim(f)
            assert api.validate_preflight(f,a,s)
            assert signal(a,"answered")==api.OK
            assert signal(a,"reserve")=={"status":"unavailable"}
            assert signal(a,"ended",outcome="connected")==api.OK
            assert signal(a,"ended",outcome="connected")==api.DENIED
            checks.append("first at 23:30 + dedup + verified answer")
            for i in range(2,6):
                f=core.locked(f.name)
                assert f.state=="Waiting" and f.attempt_count==i-1
                due=datetime(2026,12,15+i,10)
                assert f.next_attempt==due,(f.next_attempt,due)
                clock.return_value=api_clock.return_value=due
                assert not dispatch.eligible(f,s,due-timedelta(seconds=1))
                assert dispatch.eligible(f,s,due)
                a=claim(f)
                assert signal(a,"ended",outcome="no_answer")==api.OK
            f=core.locked(f.name)
            assert f.attempt_count==5 and f.state=="Review" and f.review_task
            assert frappe.db.get_value("CRM Lead",f.lead,"status")=="Human review needed"
            assert not dispatch.eligible(f,s,datetime(2026,12,26,15))
            checks.append("five dates, review task, no sixth call")
            f=synthetic(2)
            core.qualify(f.name,"opt_out",evidence="test")
            f=core.locked(f.name)
            assert f.state=="Stopped" and frappe.db.get_value("CRM Lead",f.lead,"vobiz_do_not_call")
            assert frappe.db.get_value("CRM Lead",f.lead,"status")=="Junk"
            checks.append("opt-out, suppression and Junk")
            f=synthetic(3)
            core.qualify(f.name,"workable")
            a=claim(core.locked(f.name))
            frappe.db.set_value("CRM Lead",f.lead,"converted",1)
            assert not api.validate_preflight(core.locked(f.name),a,s)
            assert core.locked(f.name).state=="Stopped"
            checks.append("late conversion veto")
            f=synthetic(4)
            core.qualify(f.name,"workable")
            a=claim(core.locked(f.name))
            signal(a,"ended",outcome="technical")
            f=core.locked(f.name)
            assert f.attempt_count==0 and f.state=="Queued"
            checks.append("pre-dial failure consumes no level")
            f=synthetic(5)
            core.qualify(f.name,"workable")
            a=claim(core.locked(f.name))
            assert signal(a,"unknown")==api.OK
            assert core.locked(f.name).state=="Unknown"
            checks.append("unknown outcome quarantined")
            api.resolve_unknown(f.name,"no_answer",a.name,"offline-qa")
            assert core.locked(f.name).state=="Waiting"
            checks.append("operator reconciliation")
            f=synthetic(6)
            core.qualify(f.name,"workable")
            a=claim(core.locked(f.name))
            payload=dict(type="answered",company=s.company,event_id=unique,attempt_id=a.name,
                         call_id=a.call_id,voice_revision="qa-1")
            assert signed(payload)==api.OK
            assert signed(payload)==api.OK
            assert core.locked(f.name).attempt_count==1
            assert frappe.db.get_value(core.ATTEMPT,a.name,"voice_revision")=="qa-1"
            assert signed(dict(payload,type="ended",event_id=unique+"-end",outcome="connected"))==api.OK
            assert core.locked(f.name).state=="Waiting"
            checks.append("signed event, Redis lock, replay and revision")

            # Exercise a real row lock, a synthetic 202 and a signed permission
            # request. No network, provider or durable business record.
            s.update(dict(delivery_mode="Calling Flow",flow_guard_confirmed=1,
                calling_flow_url="https://voice.example.org/api/company-workflows/synthetic/sales/live"))
            f=synthetic(7)
            core.qualify(f.name,"workable",summary="Synthetic call")
            f=core.locked(f.name)
            a=api.make_attempt(f,s,core.number_for(frappe.get_doc("CRM Lead",f.lead)))
            execution=frappe.generate_hash(length=32).encode().hex()[:32]
            with patch.object(frappe.db,"commit",return_value=None), patch(
                    "ai_lead_funnel.calling_flows.send",return_value=("queued",{"execution_id":execution},None)) as send:
                dispatch.deliver(a.name)
                request=json.loads(send.call_args.args[1])
                assert request["sr_lead_pipeline"]=="ALF QA" and request["attempt_id"]==a.name
            a=frappe.get_doc(core.ATTEMPT,a.name)
            assert not a.call_id and a.flow_execution_id==execution and not a.counted
            bound=dict(company=s.company,attempt_id=a.name,call_id="call_"+execution)
            gate=dict(bound,type="preflight",lead_id=f.lead,from_number=s.business_did,
                      number=a.number,sr_lead_pipeline="ALF QA",event_id=unique+"-gate")
            assert signed(dict(gate,sr_lead_pipeline="Other"))==api.DENIED
            assert signed(gate)["status"]=="ok"
            assert signed(dict(bound,type="ended",event_id=unique+"-outcome",outcome="busy",dialed=True))==api.OK
            assert core.locked(f.name).attempt_count==1
            checks.append("Calling Flow execution, pipeline gate and verified dial")
    finally:
        frappe.db.rollback()
    assert not frappe.db.exists("CRM Lead",unique+"1")
    return dict(checks=checks,rollback=True,external_calls=0)
