"""Offline journey through ERP eligibility, delivery, signed events and completion.

The clock and all persistence, network and queue boundaries are local doubles.
The funnel, policy, dispatcher, WA notice protocol and event handler are real.
"""
from contextlib import nullcontext
from datetime import datetime, timedelta
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

import ai_lead_funnel
from ai_lead_funnel import policy


class Row(dict):
    __getattr__ = dict.get
    __setattr__ = dict.__setitem__


class MemoryERP:
    def __init__(self):
        self.docs = {}
        self.invoices = {}

    def get_doc(self, dt, name=None, **kwargs):
        if isinstance(dt, dict):
            row = Row(dt)
            def insert(**opts):
                row.name = opts.get("set_name") or row.name or "doc-" + str(len(self.docs))
                self.docs[row.doctype, row.name] = row
                return row
            row.insert = insert
            return row
        return self.docs[dt, name]

    @staticmethod
    def matches(row, filters):
        for key, value in filters.items():
            if not isinstance(value, list):
                if row.get(key) != value:
                    return False
                continue
            op, condition = value
            if op == "in":
                if row.get(key) not in condition:
                    return False
            elif op == "<=":
                if row.get(key) is None or row[key] > condition:
                    return False
            else:
                raise AssertionError(op)
        return True

    def get_all(self, dt, filters=None, **kwargs):
        return [r for (kind, _), r in self.docs.items()
                if kind == dt and self.matches(r, filters or {})]

    def get_value(self, dt, key, field="name", **kwargs):
        if isinstance(key, dict):
            row = next(iter(self.get_all(dt, key)), None)
        else:
            row = self.docs.get((dt, key))
        if not row:
            return None
        return row if isinstance(field, list) else row.get(field)

    def set_value(self, dt, name, field, value=None, **kwargs):
        row = self.docs[dt, name]
        row.update(field if isinstance(field, dict) else {field: value})

    def sql(self, query, params, **kwargs):
        if "tabSales Invoice" in query:
            return [(self.invoices[params[0]],)] if params[0] in self.invoices else []
        if "tabAI Lead Funnel" in query:
            return [r.name for r in self.get_all("AI Lead Funnel")
                    if r.state in {"Waiting", "Queued"} and r.permission_to_call and not r.paused
                    and not r.shadow and r.next_attempt and r.next_attempt <= params[0]]
        raise AssertionError("Unexpected SQL in journey")

    def count(self, dt, filters):
        return len(self.get_all(dt, filters))

    exists = get_value

    @staticmethod
    def commit():
        pass


class JourneyTest(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 16, 11, 0)
        self.cfg = Row(enabled=1, paused=0, shadow_mode=0, max_attempts=5, max_retries=2,
                       max_concurrent=3, calls_per_second=2, failure_threshold=4, timeout_seconds=5,
                       company="test-company", dgx_url="https://voice.invalid", business_did="+15550101001",
                       pipelines="Test", wa_channels="Sales", wa_notice="Calling now", wa_callback_permission=1,
                       inbound_callback_permission=1, window_start="10:00", window_end="20:00",
                       shared_secret=True, get_password=lambda *args, **kw: "offline-fixture")
        self.db = MemoryERP()
        self.frappe, self.transport, self.safety, self.agents = Mock(), Mock(), Mock(), Mock()
        self.safety.get_blocked_reason.return_value = ""
        self.frappe.db = self.db
        self.frappe.get_doc = self.db.get_doc
        self.frappe.get_all = self.db.get_all
        self.frappe.get_single.side_effect = lambda dt: self.cfg if dt == "AI Funnel Settings" else Row(
            enable_ai_autopilot=1, autopilot_mode="Limited Auto Reply", enable_autopilot_reply_batching=1)
        self.frappe.generate_hash.side_effect = lambda **kwargs: "audit-" + str(len(self.db.docs))
        self.frappe.cache.get_value.return_value = None
        self.frappe.cache.incr.return_value = 1
        self.frappe.cache.lock.side_effect = lambda *a, **k: nullcontext()
        self.frappe.whitelist.side_effect = lambda **kwargs: lambda func: func
        self.frappe.throw.side_effect = PermissionError
        self.frappe.utils = Row(now_datetime=lambda: self.now, cint=lambda v: int(v or 0),
                                get_datetime=lambda d: datetime.fromisoformat(d) if isinstance(d, str) else d)
        self.transport.post.side_effect = self.accept_request
        self.security = Mock()
        self.security.safe_ai_set_value.side_effect = self.db.set_value
        modules = {
            "frappe": self.frappe, "frappe.utils": self.frappe.utils,
            "redis.exceptions": Row(LockNotOwnedError=RuntimeError), "requests": self.transport,
            "vobiz_click_to_call.services.safety": self.safety,
            "vobiz_click_to_call.services.numbers": Row(normalize_phone_number=lambda n: n),
            "vobiz_system_call.api.webrtc": Row(_incoming_patient=lambda number: (None, False)),
            "wa_chat_hub.security": self.security,
            "wa_chat_hub.ai.providers": Row(CHAT_CAPABILITY="chat",get_active_llm_provider_rows=lambda _:[{}]),
            "wa_chat_hub.policy": Row(provider_endpoint=lambda *_:"https://llm.invalid",provider_timeout=lambda *_:10),
            "wa_chat_hub.prompts": Row(get_conversation_crm_lead=lambda chat: chat.linked_crm_lead),
            "wa_chat_hub.messaging.windows": Row(evaluate_send_permission=lambda *_: Row(can_send_free_form=True)),
        }
        context = patch.dict(sys.modules, modules)
        context.start()
        self.addCleanup(context.stop)
        for name in ("agents", "core", "api", "whatsapp", "dispatch"):
            key = "ai_lead_funnel." + name
            if name == "agents":
                module = self.agents
            else:
                spec = spec_from_file_location(key, Path(ai_lead_funnel.__file__).with_name(name + ".py"))
                module = module_from_spec(spec)
                sys.modules[key] = module
                spec.loader.exec_module(module)
                setattr(self, name, module)
            context = patch.object(ai_lead_funnel, name, module, create=True)
            context.start()
            self.addCleanup(context.stop)
        self.whatsapp._batch_lock = Mock(side_effect=lambda _: nullcontext())
        self.whatsapp._send_notice = Mock(return_value=("Accepted", "provider-1"))
        self.whatsapp._record_notice = Mock()
        self.lead = self.db.get_doc(dict(doctype="CRM Lead", name="L", status="New",
                                         mobile_no="+15550101002", sr_lead_pipeline="Test")).insert()
        self.chat = self.db.get_doc(dict(doctype="Chat Conversation", name="C", status="Open",
                                         linked_crm_lead="L", channel_account="Sales")).insert()
        self.db.get_doc(dict(doctype="Chat Channel Account", name="Sales", is_active=1, channel_type="Interakt")).insert()
        self.db.get_doc(dict(doctype="Chat Message", name="123", direction="Inbound",
                             conversation="C", sender_type="Customer")).insert()
        self.f = self.core.enroll("L", conversation="C")
        self.core.put(self.f, wa_message="123", wa_screened_message="123")

    def accept_request(self, url, data, headers, **kwargs):
        self.assertEqual(url, "https://voice.invalid/v1/attempts")
        self.assertEqual(headers["X-Funnel-Signature"],
                         policy.signature("offline-fixture", headers["X-Funnel-Timestamp"], data))
        body = json.loads(data)
        return Row(status_code=200, json=lambda: {"status": "queued", "call_id": "call-" + body["attempt_id"]})

    def event(self, kind, attempt, event_id=None, **args):
        raw = json.dumps(dict(type=kind, event_id=event_id or kind + attempt.name,
                              attempt_id=attempt.name, call_id=attempt.call_id, company=self.cfg.company,
                              **args)).encode()
        timestamp = str(int(self.api.time.time()))
        self.frappe.request.get_data.return_value = raw
        self.frappe.request.headers = {"X-Funnel-Timestamp": timestamp,
                                        "X-Funnel-Signature": policy.signature("offline-fixture", timestamp, raw)}
        return self.api.event()

    def next_attempt(self):
        name = self.dispatch.claim(self.cfg, self.now)
        self.assertIsNotNone(name)
        self.dispatch.deliver(name)
        return self.db.get_doc(self.core.ATTEMPT, name)

    def test_five_distinct_days_then_one_review_and_no_sixth_attempt(self):
        self.core.qualify(self.f.name, "workable")
        days = []
        for level, outcome in enumerate(["no_answer", "busy", "connected", "rejected", "voicemail"], 1):
            a = self.next_attempt()
            days.append(a.date_started)
            self.assertEqual(a.level, level)
            self.dispatch.deliver(a.name)
            self.assertEqual(self.event("preflight", a), self.api.OK)
            if outcome == "connected":
                self.assertEqual(self.event("answered", a), self.api.OK)
                self.assertEqual(self.event("answered", a), self.api.OK)
            self.assertEqual(self.event("ended", a, outcome=outcome), self.api.OK)
            self.assertEqual(self.event("ended", a, outcome=outcome), self.api.OK)
            self.assertEqual(self.f.attempt_count, level)
            self.assertIsNone(self.dispatch.claim(self.cfg, self.now))
            if level < 5:
                self.assertEqual(self.f.state, "Waiting")
                self.assertEqual(self.f.next_attempt.date(), self.now.date() + timedelta(days=1))
                self.now = self.f.next_attempt
        self.assertEqual(len(set(days)), 5)
        self.assertEqual(self.f.state, "Review")
        self.assertEqual(self.lead.status, "Human review needed")
        self.assertEqual(self.db.count("ToDo", {"status": "Open"}), 1)
        self.now += timedelta(days=2)
        self.core.qualify(self.f.name, "workable")
        self.assertIsNone(self.dispatch.claim(self.cfg, self.now))
        self.assertEqual(self.transport.post.call_count, 5)
        self.whatsapp._send_notice.assert_called_once()

    def test_midnight_and_missed_day_do_not_consume_a_level(self):
        self.now = self.now.replace(hour=23, minute=59)
        self.core.qualify(self.f.name, "workable")
        first = self.next_attempt()
        self.now += timedelta(minutes=2)
        self.event("ended", first, outcome="busy")
        self.assertEqual(self.f.next_attempt, datetime(2026, 12, 17, 10))
        self.assertIsNone(self.dispatch.claim(self.cfg, self.now))
        self.now = datetime(2026, 12, 19, 11)
        second = self.next_attempt()
        self.assertEqual(second.level, 2)
        self.assertEqual(self.f.attempt_count, 1)
        self.assertIsNone(self.api.make_attempt(self.f, self.cfg, second.number))

    def test_opt_out_before_dispatch_invalidates_queued_attempt(self):
        self.core.qualify(self.f.name, "workable")
        name = self.dispatch.claim(self.cfg, self.now)
        self.core.qualify(self.f.name, "opt_out", evidence="123")
        self.dispatch.deliver(name)
        self.assertEqual(self.lead.vobiz_do_not_call, 1)
        self.assertEqual(self.f.stop_reason, "Do Not Call")
        self.assertEqual(self.f.attempt_count, 0)
        self.safety.block_number.assert_called_once()
        self.whatsapp._send_notice.assert_not_called()
        self.transport.post.assert_not_called()

    def test_transfer_only_accepts_matching_sales_route_without_callbacks(self):
        self.core.sales_allowed = Mock(return_value=True)  # Confirmed non-patient.
        self.cfg.update(delivery_mode="Inbound transfers only", care_trunk="ST_in",
                        inbound_pipeline="Test", pipelines="", browser_transfer_enabled=1)
        request = dict(type="inbound", number=self.lead.mobile_no, did=self.cfg.business_did,
                       call_id="incoming", trunk="ST_in")
        for mismatched in (dict(trunk=None), dict(trunk="other"), dict(did="+15550109999")):
            self.assertEqual(self.api.handle({**request, **mismatched}, self.cfg), self.api.DENIED)
        with patch.dict(self.lead, sr_lead_pipeline="Other"):
            self.assertEqual(self.api.handle(request, self.cfg), self.api.DENIED)
        result = self.api.handle(request, self.cfg)
        a = self.db.get_doc(self.core.ATTEMPT, result["attempt_id"])
        route = dict(direction="inbound", did=a.did, trunk=a.trunk)
        self.assertEqual(self.event("answered", a, **route), self.api.OK)
        self.assertEqual(self.event("callback", a, callback_at="2026-12-17 11:00:00"), self.api.DENIED)
        self.agents.reserve.return_value = {"status": "unavailable"}
        digest = policy.fingerprint("sip:browser@pbx.test")
        self.assertEqual(self.event("reserve", a, **route, allowed_endpoint_hashes=[digest]),
                         {"status": "unavailable"})
        self.assertEqual(self.agents.reserve.call_args.kwargs["allowed"], {digest})
        self.assertEqual(self.event("ended", a, outcome="connected"), self.api.OK)
        self.assertEqual(self.f.state, "Hold")
        self.assertIsNone(self.f.next_attempt)
        self.assertIsNone(self.f.callback_at)
        self.assertIsNone(self.dispatch.claim(self.cfg, self.now + timedelta(days=2)))
        self.transport.post.assert_not_called()

    def test_transfer_only_does_not_auto_enroll_or_grant_calling_permission(self):
        self.core.sales_allowed = Mock(return_value=True)
        self.cfg.update(delivery_mode="Inbound transfers only", inbound_pipeline="Test")
        lead = self.db.get_doc(dict(doctype="CRM Lead", name="New", status="New", mobile_no="+15550101004",
                                    sr_lead_pipeline="Test", lead_owner="owner")).insert()
        self.core.before_lead(lead)
        self.assertEqual(lead.lead_owner, "owner")
        self.assertFalse(lead.alf_enabled)
        self.assertIsNone(self.core.enroll(lead.name))
        lead.lead_owner = None
        f = self.core.enroll(lead.name, "Phone")
        self.assertFalse(f.permission_to_call)
        self.assertIsNone(self.api.make_attempt(f, self.cfg, lead.mobile_no))
        self.core.qualify(f.name, "workable")
        self.assertIsNone(f.next_attempt)
        self.frappe.enqueue.assert_not_called()

    def test_transfer_only_blocks_previously_queued_work_and_retries(self):
        self.enable_flow()
        claim = self.dispatch.claim(self.cfg, self.now)
        a = self.db.get_doc(self.core.ATTEMPT, claim)
        self.cfg.delivery_mode = "Inbound transfers only"
        with patch.dict(a, status="Retry", next_retry=self.now):
            self.assertIsNone(self.dispatch.claim(self.cfg, self.now))
        with patch.dict(a, status="Queued"):
            self.assertEqual(self.permit(a), self.api.DENIED)
        self.dispatch.tick()
        self.dispatch.deliver(claim)
        self.assertEqual(a.status, "Cancelled")
        self.whatsapp._send_notice.assert_not_called()
        self.flow_post.assert_not_called()
        self.transport.post.assert_not_called()

    def test_transfer_only_revokes_legacy_preflight_but_keeps_opt_out(self):
        self.core.qualify(self.f.name, "workable")
        a = self.next_attempt()
        self.cfg.delivery_mode = "Inbound transfers only"
        self.assertEqual(self.event("preflight", a), self.api.DENIED)
        self.assertEqual(self.event("opt_out", a), self.api.OK)
        self.safety.block_number.assert_called_once()

    def test_inbound_connection_supersedes_pending_whatsapp_callback(self):
        self.cfg.inbound_pipeline = "Test"
        self.core.qualify(self.f.name, "workable")
        request = dict(type="inbound", number=self.lead.mobile_no, did=self.cfg.business_did, call_id="incoming-1")
        result = self.api.handle(request, self.cfg)
        self.assertEqual(result["status"], "ok")
        a = self.db.get_doc(self.core.ATTEMPT, result["attempt_id"])
        self.assertEqual(a.direction, "Inbound")
        self.assertEqual(self.api.handle(request, self.cfg), self.api.DENIED)
        self.event("answered", a)
        self.event("ended", a, outcome="connected")
        self.assertEqual(self.f.attempt_count, 1)
        self.assertEqual(self.f.level, 2)
        self.assertIsNone(self.dispatch.claim(self.cfg, self.now))
        self.whatsapp._send_notice.assert_not_called()
        self.transport.post.assert_not_called()

    def test_new_unprocessed_opt_out_blocks_day_two(self):
        self.core.qualify(self.f.name, "workable")
        a = self.next_attempt()
        self.event("ended", a, outcome="no_answer")
        self.now = self.f.next_attempt
        # The new turn is committed. The async classifier has not run yet.
        self.whatsapp._latest = Mock(return_value="124")
        self.assertIsNone(self.dispatch.claim(self.cfg, self.now))
        self.core.qualify(self.f.name, "opt_out", evidence="124")
        self.assertEqual(self.f.state, "Stopped")
        self.transport.post.assert_called_once()

    def test_signed_opt_out_and_conflicting_replay(self):
        self.core.qualify(self.f.name, "workable")
        a = self.next_attempt()
        self.assertEqual(self.event("opt_out", a), self.api.OK)
        self.assertEqual(self.event("opt_out", a), self.api.OK)
        self.safety.block_number.assert_called_once()
        with self.assertRaises(PermissionError):
            self.event("opt_out", a, evidence="conflicting replay")
        self.assertEqual(self.event("preflight", a), self.api.DENIED)
        self.assertEqual(self.f.state, "Stopped")

    def test_invoice_after_claim_prevents_notice_and_dial(self):
        self.core.qualify(self.f.name, "workable")
        name = self.dispatch.claim(self.cfg, self.now)
        self.db.invoices[self.lead.name] = "SI-1"
        self.dispatch.deliver(name)
        self.assertEqual(self.f.invoice, "SI-1")
        self.assertEqual(self.f.state, "Stopped")
        self.whatsapp._send_notice.assert_not_called()
        self.transport.post.assert_not_called()

    def test_technical_failure_reuses_level_without_repeating_notice(self):
        self.core.qualify(self.f.name, "workable")
        first = self.next_attempt()
        self.event("ended", first, outcome="technical")
        self.assertIsNone(first.day_key)
        self.assertEqual(self.f.attempt_count, 0)
        self.now = self.f.next_attempt
        retry = self.next_attempt()
        self.assertEqual(retry.level, 1)
        self.assertNotEqual(retry.name, first.name)
        self.whatsapp._send_notice.assert_called_once()
        self.assertEqual(self.transport.post.call_count, 2)

    def test_late_invoice_closes_review_even_after_attempt_five(self):
        self.core.review(self.f)
        self.core.recheck(self.f.name)
        self.assertEqual(self.f.state, "Review")
        self.db.invoices[self.lead.name] = "SI-2"
        self.core.recheck(self.f.name)
        self.assertEqual(self.f.state, "Stopped")
        self.assertEqual(self.f.invoice, "SI-2")
        self.assertEqual(self.db.get_value("ToDo", self.f.review_task, "status"), "Closed")

    def test_inbound_replaces_only_the_local_outbound_claim(self):
        self.cfg.inbound_pipeline = "Test"
        self.core.qualify(self.f.name, "workable")
        original = self.dispatch.claim(self.cfg, self.now)
        request = dict(type="inbound", number=self.lead.mobile_no, did=self.cfg.business_did, call_id="incoming-2")
        result = self.api.handle(request, self.cfg)
        self.assertEqual(result["status"], "ok")
        self.dispatch.deliver(original)
        self.assertEqual(self.db.get_value(self.core.ATTEMPT, original, "status"), "Cancelled")
        self.assertEqual(self.f.current_attempt, result["attempt_id"])
        self.transport.post.assert_not_called()

    def test_new_phone_lead_uses_scoped_identity_and_restores_guest_on_error(self):
        self.cfg.inbound_user = "fixture-account"
        self.frappe.session.user = "Guest"
        authority = Mock()
        authority.authorized_creator.return_value = False
        with patch.object(ai_lead_funnel, "install", authority, create=True), \
                patch.dict(sys.modules, {"ai_lead_funnel.install":authority}), \
                patch.object(self.api, "_insert_phone_lead") as insert:
            self.assertIsNone(self.api.create_phone_lead(self.lead.mobile_no, self.cfg))
            self.frappe.set_user.assert_not_called()
            insert.assert_not_called()
            authority.authorized_creator.return_value = True
            insert.side_effect = PermissionError("protected field")
            with self.assertRaises(PermissionError):
                self.api.create_phone_lead(self.lead.mobile_no, self.cfg)
            self.assertEqual([c.args[0] for c in self.frappe.set_user.call_args_list],
                             ["fixture-account", "Guest"])

    def test_no_voice_promise_outside_window_or_for_today(self):
        self.core.qualify(self.f.name, "workable")
        a = self.next_attempt()
        self.event("answered", a)
        for idx, at in enumerate(("2026-12-16 11:30:00", "2026-12-17 09:59:59", "2026-12-17 20:00:00")):
            result = self.event("callback", a, event_id="promise-"+str(idx), callback_at=at)
            self.assertEqual(result, self.api.DENIED)
        self.assertEqual(self.event("callback", a, callback_at="2026-12-17 10:00:00"), self.api.OK)

    def test_changed_pipeline_prevents_last_dial_gate(self):
        self.core.qualify(self.f.name, "workable")
        a = self.next_attempt()
        self.lead.sr_lead_pipeline = "Other"
        self.assertEqual(self.event("preflight", a), self.api.DENIED)

    def test_pilot_limit_blocks_intake_and_rechecks_already_queued_numbers(self):
        self.cfg.pilot_only = 1
        self.cfg.pilot_numbers = self.lead.mobile_no
        self.cfg.inbound_pipeline = "Test"
        self.core.qualify(self.f.name, "workable")
        a = self.next_attempt()
        self.assertEqual(self.event("preflight", a), self.api.OK)
        self.cfg.pilot_numbers = ""
        self.assertEqual(self.event("preflight", a), self.api.DENIED)
        self.assertIsNone(self.core.enroll(self.lead.name,"Phone"))
        self.assertEqual(self.api.handle(dict(type="inbound",did=self.cfg.business_did,
            number=self.lead.mobile_no, call_id="pilot"),self.cfg),self.api.DENIED)
        self.assertEqual(self.event("opt_out",a),self.api.OK)
        self.safety.block_number.assert_called_once()

    def test_outside_pilot_does_not_change_ownership_or_send_notice(self):
        self.cfg.pilot_only = 1
        self.cfg.pilot_numbers = "+15550101888"
        self.lead.lead_owner = "original"
        self.core.before_lead(self.lead)
        self.assertEqual(self.lead.lead_owner,"original")
        self.core.qualify(self.f.name, "workable")
        self.assertIsNone(self.dispatch.claim(self.cfg,self.now))
        self.transport.post.assert_not_called()
        self.whatsapp._send_notice.assert_not_called()

    def test_late_signed_opt_out_wins_after_emergency_disable(self):
        self.core.qualify(self.f.name, "workable")
        a = self.next_attempt()
        self.cfg.enabled = 0
        self.cfg.paused = 1
        self.assertEqual(self.event("opt_out", a), self.api.OK)
        self.assertEqual(self.lead.status, "Junk")
        self.safety.block_number.assert_called_once()

    def test_opt_out_after_sale_preserves_invoice_and_conversion(self):
        self.core.qualify(self.f.name, "workable")
        a = self.next_attempt()
        self.lead.status = "Order Placed"
        self.db.invoices[self.lead.name] = "SI-3"
        self.core.recheck(self.f.name)
        self.assertEqual(self.event("opt_out", a), self.api.OK)
        self.assertEqual(self.lead.status, "Order Placed")
        self.assertEqual(self.f.qualification, "Junk")
        self.assertEqual(self.f.invoice, "SI-3")
        self.assertEqual(self.lead.vobiz_do_not_call, 1)
        self.assertEqual(self.f.junk_reason, "Do Not Call")
        self.safety.block_number.assert_called_once()

    def test_customer_answer_cannot_authorize_a_browser_hangup(self):
        self.core.qualify(self.f.name, "workable")
        a = self.next_attempt()
        self.event("answered", a, provider_uuid="12345678-1234-1234-1234-123456789012")
        self.assertFalse(a.provider_uuid)

    def test_unknown_resolution_requires_matching_attempt_and_evidence(self):
        self.core.qualify(self.f.name, "workable")
        a = self.next_attempt()
        self.event("answered", a)
        self.event("unknown", a)
        for outcome, name, evidence in (("connected", "stale", "record-1"),
                                        ("connected", a.name, ""), ("technical", a.name, "record-1")):
            with self.assertRaises(PermissionError):
                self.api.resolve_unknown(self.f.name, outcome, name, evidence)
        self.api.resolve_unknown(self.f.name, "connected", a.name, "record-1")
        self.assertEqual(self.f.attempt_count, 1)
        self.assertEqual(self.f.state, "Waiting")

    def test_unknown_send_is_not_retried(self):
        self.core.qualify(self.f.name, "workable")
        self.transport.post.side_effect = None
        self.transport.post.return_value = Row(status_code=502)
        a = self.next_attempt()
        self.assertEqual(a.status, "Unknown")
        self.assertEqual(self.f.state, "Unknown")
        self.now += timedelta(days=1)
        self.assertIsNone(self.dispatch.claim(self.cfg, self.now))
        self.dispatch.deliver(a.name)
        self.transport.post.assert_called_once()
        self.assertEqual(self.f.attempt_count, 0)

    def test_pause_during_call_records_completion_without_dialing_until_resumed(self):
        self.core.qualify(self.f.name, "workable")
        a = self.next_attempt()
        self.event("answered", a)
        self.api.pause_lead(self.f.name, paused=1)
        self.event("ended", a, outcome="connected")
        self.assertEqual(a.status, "Ended")
        self.assertEqual(self.f.state, "Waiting")
        self.assertEqual(self.f.attempt_count, 1)
        self.now = self.f.next_attempt
        self.assertIsNone(self.dispatch.claim(self.cfg, self.now))
        self.api.pause_lead(self.f.name, paused=0)
        next_attempt = self.next_attempt()
        self.assertEqual(next_attempt.level, 2)

    def test_duplicate_disposition_does_not_replace_the_promised_date(self):
        self.core.qualify(self.f.name, "workable")
        a = self.next_attempt()
        self.event("answered", a)
        self.core.put(a, transfer_status="Transferred", agent="human")
        self.core.put(self.f, state="Transferred")
        promised = self.now + timedelta(days=2)
        self.core.human_outcome(self.f.name, a.name, "human", "Interested", promised)
        self.core.human_outcome(self.f.name, a.name, "human", "Follow up", self.now + timedelta(days=4))
        self.assertEqual(self.f.callback_at, promised)
        self.assertEqual(self.f.next_attempt, promised)
        self.assertEqual(self.f.attempt_count, 1)

    def test_late_human_disposition_cannot_steal_next_attempt(self):
        self.core.qualify(self.f.name, "workable")
        first = self.next_attempt()
        self.event("answered", first)
        # The browser bridge is a separate adapter. Simulate its confirmed connection.
        self.core.put(first, transfer_status="Transferred", agent="human")
        self.core.put(self.f, state="Transferred")
        self.core.human_outcome(self.f.name, first.name, "human", "Interested")
        self.now = self.f.next_attempt
        second = self.next_attempt()
        self.event("answered", second)
        promised = (self.now + timedelta(days=2)).isoformat()
        self.event("callback", second, callback_at=promised)
        self.core.human_outcome(self.f.name, first.name, "human", "Follow up")
        self.assertEqual(self.f.current_attempt, second.name)
        self.assertEqual(self.f.state, "Connected")
        self.assertEqual(self.f.attempt_count, 2)
        self.assertEqual(self.f.callback_at.isoformat(), promised)
        self.event("ended", second, outcome="connected")
        self.assertEqual(self.f.next_attempt, datetime.fromisoformat(promised))

    def test_fifth_human_conversion_prevents_review(self):
        self.core.qualify(self.f.name, "workable")
        self.core.put(self.f, attempt_count=4, level=5, last_attempt=self.now - timedelta(days=1))
        a = self.next_attempt()
        self.event("answered", a)
        self.core.put(a, transfer_status="Transferred", agent="human")
        self.core.put(self.f, state="Transferred")
        self.lead.status = "Order Placed"
        self.core.human_outcome(self.f.name, a.name, "human", "Closed")
        self.assertEqual(self.f.state, "Stopped")
        self.assertEqual(self.f.attempt_count, 5)
        self.assertEqual(self.lead.status, "Order Placed")
        self.assertFalse(self.f.review_task)

    def enable_flow(self):
        self.cfg.update(delivery_mode="Calling Flow", flow_guard_confirmed=1,
                        calling_flow_url="https://calls.example.com/api/company-workflows/test-company/lead/live")
        self.core.qualify(self.f.name, "workable", summary="Fictional intake")
        self.flow_post = Mock(return_value=("queued", {"execution_id": "c" * 32}, None))
        adapter = patch("ai_lead_funnel.calling_flows.send", self.flow_post)
        adapter.start()
        self.addCleanup(adapter.stop)

    def permit(self, a, **changes):
        body = dict(type="preflight", company=self.cfg.company, attempt_id=a.name, lead_id=self.lead.name,
                    from_number=a.did, number=a.number, sr_lead_pipeline="Test", call_id="call_"+"a"*32)
        body.update(changes)
        return self.api.handle(body, self.cfg)

    def test_multi_did_blocks_wrong_trunk_direction_and_route_rebinding(self):
        self.enable_flow()
        first, second = "+15550103001", "+15550103002"
        self.cfg.phone_routes = [
            Row(direction="Inbound", did=first, trunk="ST_in", pipeline="Test"),
            Row(direction="Outbound", did=first, trunk="ST_1", pipeline="Test"),
            Row(direction="Outbound", did=second, trunk="ST_2", pipeline="Test"),
        ]
        self.assertFalse(policy.in_cohort(self.cfg, second))
        a = self.next_attempt()
        self.assertIsNone(a.did)
        for data in [dict(from_number=first, trunk="ST_in"), dict(from_number=second, trunk="ST_1"),
                     dict(from_number=first), dict(from_number=second, trunk="ST_2", did=first)]:
            self.assertEqual(self.permit(a, **data), self.api.DENIED)
        self.assertFalse(a.call_id)
        self.assertEqual(self.permit(a, from_number=second, trunk="ST_2")["status"], "ok")
        self.assertEqual((a.did, a.trunk), (second, "ST_2"))
        self.assertEqual(self.permit(a, from_number=first, trunk="ST_1"), self.api.DENIED)
        self.assertEqual(self.event("answered", a, did=first, trunk="ST_1", direction="outbound"),
                         self.api.DENIED)
        route = dict(did=second, trunk="ST_2", direction="outbound")
        self.assertEqual(self.event("answered", a, "answered-right", **route), self.api.OK)
        self.cfg.browser_transfer_enabled = 1
        self.agents.reserve.return_value = {"status": "unavailable"}
        self.assertEqual(self.event("reserve", a, did=second, trunk="ST_2", direction="inbound"),
                         self.api.DENIED)
        self.agents.reserve.assert_not_called()
        hashes = [policy.fingerprint(f"sip:user-{i}@pbx.test") for i in range(250)]
        self.assertEqual(self.event("reserve", a, "reserve-right", **route, allowed_endpoint_hashes=hashes),
                         {"status": "unavailable"})
        self.assertEqual(self.agents.reserve.call_args.kwargs["allowed"], set(hashes))
        self.cfg.phone_routes.pop()
        self.assertEqual(self.event("transferring", a, **route), self.api.DENIED)
        self.agents.transfer_event.assert_not_called()

    def test_replayed_sales_grant_cannot_trigger_second_refer(self):
        self.enable_flow()
        a = self.next_attempt()
        self.assertEqual(self.permit(a)["status"], "ok")
        self.assertEqual(self.event("answered", a), self.api.OK)
        self.cfg.browser_transfer_enabled = 1
        self.agents.transfer_event.return_value = True
        self.assertEqual(self.event("transferring", a, reservation_id="res"), self.api.OK)
        self.assertEqual(self.event("transferring", a, reservation_id="res"), self.api.DENIED)
        self.agents.transfer_event.assert_called_once()

    def test_multi_did_cannot_redirect_queued_callback(self):
        self.enable_flow()
        self.cfg.phone_routes = [Row(direction="Outbound", did="+15550103002", trunk="ST_out", pipeline="Test")]
        a = self.next_attempt()
        self.cfg.phone_routes[0].trunk = "new"
        self.assertEqual(self.permit(a, from_number="+15550103002", trunk="new"), self.api.DENIED)
        self.assertFalse(a.call_id)

    def test_multi_did_routes_inbound_attempt_without_default_number(self):
        self.enable_flow()
        self.cfg.business_did = None
        self.cfg.phone_routes = [Row(direction="Inbound", did="+15550103012", trunk="ST_in", pipeline="Test")]
        payload = dict(type="inbound", number=self.lead.mobile_no, did="+15550103012", trunk="ST_in",
                       call_id="incoming-3")
        for wrong in (dict(trunk="ST_2"), dict(did="+15550103011"), dict(trunk=None)):
            self.assertEqual(self.api.handle({**payload, **wrong}, self.cfg), self.api.DENIED)
        result = self.api.handle(payload, self.cfg)
        self.assertEqual(result["status"], "ok")
        a = self.db.get_doc(self.core.ATTEMPT, result["attempt_id"])
        self.assertEqual((a.did, a.trunk), (payload["did"], payload["trunk"]))
        self.assertEqual(self.event("answered", a), self.api.DENIED)
        self.assertEqual(self.event("answered", a, "second", did=a.did, trunk=a.trunk, direction="inbound"),
                         self.api.OK)
        self.assertEqual(self.api.handle(payload, self.cfg), self.api.DENIED)

    def test_workflow_receipt_then_verified_call(self):
        self.enable_flow()
        a = self.next_attempt()
        body = json.loads(self.flow_post.call_args.args[1])
        self.assertEqual(body["sr_lead_pipeline"], "Test")
        self.assertEqual(body["customer_type"], "new_lead")
        self.assertNotIn("agent_id", body)
        self.assertNotIn("department", body)
        self.assertFalse(a.call_id)
        self.assertEqual(a.flow_execution_id, "c"*32)
        self.assertEqual(self.f.attempt_count, 0)
        self.assertEqual(self.permit(a, execution_id="0"*32), self.api.DENIED)
        self.assertEqual(self.permit(a)["call_summary"], "Fictional intake")
        self.assertEqual(self.permit(a, call_id="call_"+"b"*32), self.api.DENIED)
        self.assertEqual(self.event("ended", a, "no-proof", outcome="no_answer"), self.api.DENIED)
        self.assertEqual(self.f.attempt_count, 0)
        self.assertEqual(self.event("dialed", a), self.api.OK)
        self.assertEqual(self.event("ended", a, outcome="no_answer"), self.api.OK)
        self.assertEqual(self.event("ended", a, outcome="no_answer"), self.api.OK)
        self.assertEqual(self.f.attempt_count, 1)
        self.assertEqual(self.f.state, "Waiting")
        self.assertEqual(self.f.next_attempt, datetime(2026, 12, 17, 10))
        self.transport.post.assert_not_called()

    def test_before_call_must_match_record_and_current_route(self):
        self.enable_flow()
        a = self.next_attempt()
        for change in (dict(call_id="invalid"), dict(from_number=a.number), dict(lead_id="other"),
                       dict(sr_lead_pipeline="Another"), dict(number=a.did)):
            self.assertEqual(self.permit(a, **change), self.api.DENIED)
        self.cfg.pipelines += "\nSecond"
        self.lead.sr_lead_pipeline = "Second"
        self.assertEqual(self.permit(a), self.api.DENIED)
        self.lead.sr_lead_pipeline = "Test"
        self.cfg.flow_guard_confirmed = 0
        self.assertEqual(self.permit(a), self.api.DENIED)
        self.cfg.flow_guard_confirmed = 1
        self.cfg.calling_flow_url += "-other"
        self.assertEqual(self.permit(a), self.api.DENIED)
        self.assertFalse(a.call_id)
        self.assertFalse(a.dial_authorized_at)

    def test_native_http_credential_only_permits_preflight(self):
        self.enable_flow()
        a = self.next_attempt()
        self.cfg.preflight_key = "****"
        self.cfg.get_password = lambda *args, **kw: "t" * 40
        body = dict(company=self.cfg.company, attempt_id=a.name, lead_id=self.lead.name,
                    from_number=a.did, number=a.number, sr_lead_pipeline="Test", call_id="call_"+"b"*32)
        self.frappe.PermissionError = PermissionError
        self.frappe.request.headers = {}
        self.frappe.request.get_data.return_value = json.dumps(body).encode()
        with self.assertRaises(PermissionError):
            self.api.flow_preflight()
        self.frappe.request.headers["X-Funnel-Preflight-Key"] = "t"*40
        self.assertEqual(self.api.flow_preflight()["status"], "ok")
        self.frappe.request.get_data.return_value = json.dumps(dict(body, type="answered")).encode()
        self.assertEqual(self.api.flow_preflight(), self.api.DENIED)
        self.assertFalse(a.answered_at)
        self.frappe.request.get_data.return_value = json.dumps(body).encode()
        self.now += timedelta(minutes=6)
        self.assertEqual(self.api.flow_preflight(), self.api.DENIED)

    def test_fast_before_call_and_answer_precede_202(self):
        self.enable_flow()
        def fast(settings, raw):
            a=self.db.get_doc(self.core.ATTEMPT, json.loads(raw)["attempt_id"])
            self.assertEqual(self.permit(a)["status"], "ok")
            self.assertEqual(self.event("answered", a, execution_id="a"*32), self.api.OK)
            return "queued", {"execution_id":"a"*32}, None
        self.flow_post.side_effect=fast
        a = self.next_attempt()
        self.assertEqual(a.flow_execution_id, "a"*32)
        self.assertEqual(a.status, "Connected")
        self.assertEqual(self.f.attempt_count, 1)
        self.assertIsNone(a.request_body)
        self.assertEqual(self.event("ended", a, outcome="connected"), self.api.OK)
        self.assertEqual(self.f.attempt_count, 1)

    def test_pause_revokes_permit_even_after_resume_and_does_not_contact_legacy(self):
        self.enable_flow()
        a = self.next_attempt()
        self.api.pause_lead(self.f.name)
        pending = next(e for e in self.db.get_all(self.core.EVENT) if e.kind=="Cancel")
        self.dispatch.cancel(pending.name)
        self.api.pause_lead(self.f.name, 0)
        self.assertEqual(self.permit(a), self.api.DENIED)
        self.transport.post.assert_not_called()
        self.assertEqual(self.f.attempt_count, 0)

    def test_definitive_pre_dial_rejection_does_not_count(self):
        self.enable_flow()
        a=self.next_attempt()
        self.assertEqual(self.api.handle(dict(type="flow_blocked", attempt_id=a.name,
                         execution_id="d"*32),self.cfg), self.api.DENIED)
        self.assertEqual(self.api.handle(dict(type="flow_blocked", attempt_id=a.name,
                         execution_id="c"*32),self.cfg), self.api.OK)
        self.assertEqual(a.status, "Cancelled")
        self.assertIsNone(a.day_key)
        self.assertEqual(self.f.attempt_count, 0)

    def test_ambiguous_submission_never_falls_back(self):
        self.enable_flow()
        self.flow_post.return_value = ("unknown", {}, None)
        a=self.next_attempt()
        self.assertEqual(a.status, "Unknown")
        self.assertEqual(self.f.state, "Unknown")
        self.dispatch.deliver(a.name)
        self.flow_post.assert_called_once()
        self.transport.post.assert_not_called()
        self.assertEqual(self.f.attempt_count, 0)

    def test_approved_retry_cannot_switch_destinations(self):
        self.enable_flow()
        self.cfg.cooldown_minutes = 5
        self.flow_post.return_value = ("retry", {}, "10")
        a=self.next_attempt()
        self.assertEqual(a.status, "Retry")
        self.now += timedelta(seconds=11)
        self.cfg.delivery_mode = "Legacy coordinator"
        self.dispatch.deliver(self.dispatch.claim(self.cfg,self.now))
        self.assertEqual(a.status,"Cancelled")
        self.flow_post.assert_called_once()
        self.transport.post.assert_not_called()

    def test_signed_rejection_before_receipt_replays_after_receipt(self):
        self.enable_flow()
        def race(_,raw):
            a=self.db.get_doc(self.core.ATTEMPT,json.loads(raw)["attempt_id"])
            event=dict(company=self.cfg.company,type="flow_blocked",attempt_id=a.name,
                       event_id="blocked",execution_id="b"*32)
            self.assertEqual(self.api.handle(event,self.cfg),{"status":"retry"})
            return "queued", {"execution_id":"b"*32}, None
        self.flow_post.side_effect=race
        a=self.next_attempt()
        self.assertEqual(self.api.handle(dict(type="flow_blocked",attempt_id=a.name,
                         execution_id="b"*32),self.cfg),self.api.OK)
        self.assertFalse(a.counted)

    def test_synchronous_call_reference_only_can_be_blocked(self):
        self.enable_flow()
        self.flow_post.return_value=("accepted",{"call_id":"call_"+"e"*32},None)
        a=self.next_attempt()
        self.assertEqual(self.event("flow_blocked",a),self.api.OK)
        self.assertFalse(a.counted)
        self.assertEqual(a.status,"Cancelled")

    def test_technical_must_prove_no_dial_and_manual_fix_respects_verified_dial(self):
        self.enable_flow()
        a=self.next_attempt()
        self.assertEqual(self.permit(a)["status"],"ok")
        self.assertEqual(self.event("ended",a,outcome="technical",dialed=True),self.api.DENIED)
        self.assertEqual(self.event("ended",a,"no-proof",outcome="technical"),self.api.DENIED)
        self.assertEqual(self.event("dialed",a),self.api.OK)
        self.assertEqual(self.event("ended",a,"contradiction",outcome="technical",dialed=False),self.api.DENIED)
        self.assertEqual(self.event("unknown",a),self.api.OK)
        with self.assertRaises(PermissionError):
            self.api.resolve_unknown(self.f.name,"technical",a.name,"carrier-record")
        self.assertTrue(a.day_key)
        self.assertEqual(a.status,"Unknown")
