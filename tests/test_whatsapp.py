"""Offline WhatsApp boundary tests. No bench, carrier, model or live customer."""
import importlib.util
import json
import sys
import unittest
from contextlib import nullcontext
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import ai_lead_funnel


class Row(dict):
    __getattr__ = dict.get
    __setattr__ = dict.__setitem__


class WhatsAppTest(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 16, 11)
        self.settings = Row(enabled=1, paused=0, shadow_mode=0, wa_channels="Sales\nSales2",
                            wa_notice="I will call you now.", silence_seconds=60)
        self.hub = Row(enable_ai_autopilot=1, enable_autopilot_reply_batching=1,
                       autopilot_mode="Limited Auto Reply")
        self.channel = Row(channel_type="Interakt", is_active=1)
        self.chat = Row(name="C", channel_account="Sales", linked_reference_doctype="CRM Lead",
                        linked_crm_lead="L", contact="customer", status="Open")
        self.f = Row(name="F", conversation="C", lead="L", state="Screening", source="WhatsApp",
                     permission_to_call=1, paused=0, attempt_count=0, shadow=0, current_attempt="A")
        self.message = Row(name=123, conversation="C", direction="Inbound", sender_type="Customer",
                           content_type="Text", body="Hello", creation=self.now)
        self.docs = {("Chat Conversation", "C"): self.chat, ("AI Lead Funnel", "F"): self.f,
                     ("Chat Message", "123"): self.message}
        self.latest = self.message
        self.sent = None
        self.core, self.frappe, self.window, self.security = Mock(), Mock(), Mock(), Mock()
        self.core.settings.return_value = self.settings
        self.core.is_running.return_value = True
        self.core.enroll.return_value = self.f
        self.core.put.side_effect = lambda doc, **kwargs: doc.update(kwargs)
        self.frappe.get_single.return_value = self.hub
        self.frappe.flags.wa_chat_in_append_message = True
        self.frappe.get_doc.side_effect = self.get_doc
        self.frappe.db.get_value.side_effect = self.get_value
        self.frappe.db.set_value.side_effect = self.set_value
        self.frappe.db.exists.return_value = False
        self.frappe.utils.get_datetime.side_effect = lambda value: value
        self.frappe.utils.now_datetime.side_effect = lambda: self.now
        self.security.assert_ai_doctype_permission = Mock()
        self.security.safe_ai_get_doc.side_effect = self.get_doc
        self.security.safe_ai_get_all.return_value = [self.message]
        self.security.safe_ai_set_value.side_effect = self.set_value
        self.window.evaluate_send_permission.return_value = Row(can_send_free_form=True)
        self.policy = Mock()
        self.policy.provider_timeout.return_value = 20
        self.providers = Mock()
        self.providers.get_active_llm_provider_rows.return_value = [Row(name="chat")]
        events = {
            "frappe": self.frappe,
            "ai_lead_funnel.core": self.core,
            "wa_chat_hub.security": self.security,
            "wa_chat_hub.ai.providers": self.providers,
            "wa_chat_hub.policy": self.policy,
            "wa_chat_hub.messaging.windows": self.window,
            "wa_chat_hub.prompts": Row(get_conversation_crm_lead=lambda doc: doc.linked_crm_lead),
        }
        for ctx in (patch.dict(sys.modules, events), patch.object(ai_lead_funnel, "core", self.core, create=True)):
            ctx.start()
            self.addCleanup(ctx.stop)
        spec = importlib.util.spec_from_file_location("ai_lead_funnel.whatsapp", Path(ai_lead_funnel.__file__).with_name("whatsapp.py"))
        self.wa = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = self.wa
        spec.loader.exec_module(self.wa)
        self.wa._batch_lock = Mock(side_effect=lambda _: nullcontext())
        self.wa._send_notice = Mock(return_value=("Accepted", "provider-id"))
        self.wa._record_notice = Mock()

    def get_doc(self, dt, name=None, **kwargs):
        if isinstance(dt, dict):
            event = Row(dt)
            def insert(set_name, **kwargs):
                event.name = set_name
                self.docs.setdefault((event.doctype, set_name), event)
            event.insert = insert
            return event
        return self.docs[dt, name]

    def get_value(self, dt, name, fields, **kwargs):
        if dt == "Chat Channel Account":
            return self.channel
        if dt == "Chat Message":
            return self.latest if name["direction"] == "Inbound" else self.sent
        if dt == "AI Lead Funnel" and isinstance(name, dict):
            return "F"
        if isinstance(fields, list):
            return self.docs.get((dt, name))
        return self.docs[dt, name][fields]

    def set_value(self, dt, name, field, value=None, **kwargs):
        self.docs[dt, name].update(field if isinstance(field, dict) else {field: value})

    def result(self, message, decision="junk", earlier=(), **kwargs):
        data = dict(decision=decision, confidence=0.99, genuine_context=False, quote=message)
        data.update(kwargs)
        turns = [{"role": "customer", "text": text} for text in (*earlier, message)]
        return self.wa._parse_result(json.dumps(data), turns, self.now)

    def test_classification_requires_evidence_and_context(self):
        for text in ("I miss you", "I love you", "I want to sell my kidney"):
            self.assertEqual(self.result(text).kind, "junk")
        self.assertEqual(self.result("I miss you", earlier=("What is the treatment fee?",)).kind, "unclear")
        self.assertEqual(self.result("I miss you", genuine_context=True).kind, "unclear")
        self.assertEqual(self.result("I miss you", confidence=0.75).kind, "unclear")
        self.assertEqual(self.result("I can't afford treatment yet", "workable").kind, "workable")
        for bad in ({"quote": "invented"}, {"confidence": float("nan")}, {"confidence": True}, {"decision": "dial"}):
            with self.assertRaises(ValueError):
                self.result("Hello", **bad)

    def test_callback_requires_a_future_local_time(self):
        for bad in ("", "2026-12-19", "2025-05-01T11:00:00", "2026-12-18T11:00:00Z"):
            d = self.result("Call me later", "callback", callback_at=bad)
            self.assertEqual(d.kind, "unclear")
            self.assertFalse(d.wait)
        d = self.result("Call tomorrow at 11am", "callback", callback_at="2026-12-17T11:00:00")
        self.assertEqual(d.callback_at, self.now + timedelta(days=1))

    def test_channels_patient_and_manual_threads(self):
        for channel in ("Not enrolled", "", "Sale"):
            self.chat.channel_account = channel
            self.wa.after_message(self.message)
        self.assertEqual(len(self.docs), 3)
        self.chat.channel_account = "Sales"
        for fields in ({"linked_patient": "P"}, {"identity_status": "Ambiguous"}, {"party_type": "Patient"}):
            self.assertFalse(self.wa._lead_thread(Row(fields)))
        self.hub.enable_autopilot_reply_batching = 0
        self.assertTrue(self.wa.preflight(self.settings))
        self.hub.enable_autopilot_reply_batching = 1
        self.frappe.db.exists.return_value = True
        self.frappe.get_all.return_value = [Row(channel_account=None)]
        self.assertTrue(self.wa.preflight(self.settings))
        self.frappe.get_all.return_value = [Row(channel_account="Unrelated")]
        self.assertEqual(self.wa.preflight(self.settings), [])

    def test_service_user_permissions_and_provider_config_are_checked_offline(self):
        self.security.get_service_user.side_effect = PermissionError()
        self.security.has_ai_doctype_permission.side_effect = lambda dt, op: (dt, op) != ("CRM Lead", "write")
        errors = self.wa.preflight(self.settings)
        self.assertEqual(len(errors), 2)
        self.assertIn("service user", errors[0])
        self.assertIn("write permission for CRM Lead", errors[1])
        self.security.get_service_user.side_effect = None
        self.security.has_ai_doctype_permission.side_effect = None
        self.providers.get_active_llm_provider_rows.return_value = []
        self.policy.provider_timeout.return_value = 0
        errors = self.wa.preflight(self.settings)
        self.assertEqual(len(errors), 4)
        self.assertTrue(any("model and endpoint" in msg for msg in errors))
        self.assertTrue(any("timeout" in msg for msg in errors))
        self.providers.get_provider_secret.assert_not_called()
        self.security.assert_ai_doctype_permission.side_effect = PermissionError()
        with self.assertRaises(PermissionError):
            self.wa._screen("C", "123")
        self.core.enroll.assert_not_called()
        self.core.qualify.assert_not_called()

    def test_missing_link_retry_uses_only_identifiers(self):
        self.frappe.flags.wa_chat_in_append_message = False
        self.wa.after_message(self.message)
        self.assertEqual(len(self.docs), 3)
        self.frappe.flags.wa_chat_in_append_message = True
        self.chat.linked_crm_lead = None
        self.wa.after_message(self.message)
        self.wa.after_message(self.message)
        self.assertEqual(len(self.docs), 4)
        event = list(self.docs.values())[-1]
        self.assertEqual(json.loads(event.payload), {"message": "123", "conversation": "C"})
        self.now += timedelta(seconds=3)
        self.wa.screen_event(event.name)
        self.assertEqual(event.status, "Retry")
        self.assertEqual(event.error, "LookupError")
        self.core.qualify.assert_not_called()

    def test_voice_note_uses_configured_provider_without_tools_or_live_call(self):
        self.message.update(content_type="Audio", body="Audio", media_url="synthetic")
        bot = Mock()
        bot._load_providers.return_value = [object()]
        bot.call_provider.return_value = json.dumps({
            "decision": "workable", "quote": "Call me", "confidence": 0.99,
        })
        modules = {
            "wa_chat_hub.agent_router": Row(resolve_agent_route=lambda _: Row(llm_provider="configured")),
            "wa_chat_hub.ai.media_transcription": Row(transcribe_media=lambda *_: "Call me"),
            "wa_chat_hub.api": Row(ai_bot=bot),
        }
        with patch.dict(sys.modules, modules):
            decision, consent = self.wa._classify(self.chat, [self.message])
            self.assertEqual(decision.kind, "workable")
            self.assertTrue(consent)
            self.assertEqual(bot.call_provider.call_args.kwargs["allowed_tool_names"], [])
            prior = [Row(direction="Inbound", content_type="Text", body="x" * 1000),
                     Row(direction="Outbound", content_type="Text", body="y" * 900, delivery_status="Sent")]
            bot.call_provider.return_value = "```json\n" + bot.call_provider.return_value + "\n```"
            self.assertEqual(self.wa._classify(self.chat, prior + [self.message])[0].kind, "workable")
            history = bot.call_provider.call_args.args[2]
            self.assertEqual([(h.direction, h.body) for h in history], [(h.direction, h.body) for h in prior])
            latest_input = bot.call_provider.call_args.kwargs["latest_user_text"]
            self.assertLess(len(latest_input), 1200)
            self.assertEqual(json.loads(latest_input)["latest_customer"], "Call me")
            bot.call_provider.return_value = "unstructured text"
            with self.assertRaises(RuntimeError):
                self.wa._classify(self.chat, [self.message])
            self.message.update(content_type="Text", body="x" * 1300)
            with self.assertRaises(ValueError):
                self.wa._classify(self.chat, [self.message])
            self.message.body += " Do not call"
            self.assertEqual(self.wa._classify(self.chat, [self.message])[0].kind, "opt_out")

    def test_precreated_lead_funnel_is_attached_and_permission_can_be_given(self):
        self.f.update(wa_message=None, conversation=None, permission_to_call=0)
        def attach(lead, **kwargs):
            self.f.conversation = kwargs["conversation"]
            return self.f
        self.core.enroll.side_effect = attach
        self.message.body = "Please call me"
        self.wa._classify = Mock(return_value=(self.wa.Decision("workable", "Call requested"), True))
        self.wa._screen("C", "123")
        self.assertEqual(self.f.conversation, "C")
        self.assertEqual(self.f.permission_to_call, 1)
        self.assertEqual(self.core.qualify.call_args.args, ("F", "workable"))

    def test_greeting_waits_for_latest_successful_reply_only_once(self):
        self.wa._classify = Mock(return_value=(self.wa.Decision("unclear", "Greeting", wait=True), False))
        self.wa._screen("C", "123")
        self.assertEqual(self.f.wa_due_at, self.now + timedelta(seconds=60))
        self.sent = Row(name=124, creation=self.now + timedelta(seconds=12), sender_type="AI")
        self.now += timedelta(seconds=60)
        self.wa.expire_silence("F")
        self.assertEqual(self.f.wa_due_at, self.now + timedelta(seconds=12))
        self.assertEqual(self.core.qualify.call_count, 1)
        self.now += timedelta(seconds=12)
        self.wa.expire_silence("F")
        self.wa.expire_silence("F")
        self.assertEqual(self.core.qualify.call_args.args, ("F", "workable"))
        self.assertEqual(self.core.qualify.call_count, 2)
        self.assertIsNone(self.f.wa_due_at)

    def test_new_message_invalidates_timeout_and_claim(self):
        self.f.update(wa_due_at=self.now, wa_message="123", wa_screened_message="123")
        self.latest = Row(name=125)
        self.wa.expire_silence("F")
        self.assertFalse(self.wa.ready(self.f))
        self.core.qualify.assert_not_called()

    def test_followup_revalidates_channel_identity_and_missing_thread(self):
        self.f.update(wa_message="123", wa_screened_message="123", state="Waiting",
                      attempt_count=1, wa_notice_state="Accepted")
        self.assertTrue(self.wa.ready(self.f))
        for changed in ({"channel_account": "Unenrolled"}, {"linked_patient": "P"},
                        {"linked_reference_doctype": "Customer"}, {"identity_status": "Ambiguous"},
                        {"linked_crm_lead": "Different"}, {"status": "Closed"}, {"status": "Resolved"}):
            with self.subTest(changed=changed), patch.dict(self.chat, changed):
                self.assertFalse(self.wa.ready(self.f))
        self.channel.is_active = 0
        self.assertFalse(self.wa.ready(self.f))
        self.channel.is_active = 1
        self.settings.wa_channels = ""
        self.assertFalse(self.wa.ready(self.f))
        self.settings.wa_channels = "Sales"
        self.f.conversation = "deleted"
        self.assertFalse(self.wa.ready(self.f))
        self.f.source = "Phone"
        self.assertTrue(self.wa.ready(self.f))

    def test_followup_accepts_only_an_owned_pause_or_a_resumed_open_thread(self):
        self.f.update(wa_message="123", wa_screened_message="123", state="Waiting", attempt_count=1)
        self.chat.status = "Pending"
        self.f.wa_notice_state = "Accepted"
        self.assertFalse(self.wa.ready(self.f))
        self.f.wa_pending_since = self.now
        self.assertTrue(self.wa.ready(self.f))
        for status in ("Sending", "Unknown", "Failed", ""):
            self.f.wa_notice_state = status
            self.assertFalse(self.wa.ready(self.f))
        self.f.wa_notice_state = "Accepted"
        self.wa.resume(self.f)
        self.assertTrue(self.wa.ready(self.f))
        self.chat.status = "Pending"
        self.assertFalse(self.wa.ready(self.f))

    def test_transfer_only_skips_whatsapp_except_existing_lead_opt_out(self):
        self.settings.delivery_mode = "Inbound transfers only"
        self.wa._classify = Mock()
        self.wa.after_message(self.message)
        self.assertEqual(len(self.docs), 3)
        self.assertIsNone(self.wa._screen("C", "123"))
        self.wa._classify.assert_not_called()
        self.core.enroll.assert_not_called()
        self.f.update(state="Dispatching", wa_message="123", wa_screened_message="123")
        self.assertFalse(self.wa.notify(self.f))
        self.wa._send_notice.assert_not_called()
        self.assertEqual(self.chat.status, "Open")
        self.f.wa_screened_message = "older"
        self.message.body = "Stop"
        self.wa._screen("C", "123")
        self.assertEqual(self.core.qualify.call_args.args, ("F", "opt_out"))

    def test_opt_out_after_handoff_even_if_a_later_message_arrives(self):
        self.chat.status = "Pending"
        self.f.state = "Connected"
        self.latest = Row(name=126)
        for phrase in ("Don't call me", "Call mat karo", "मुझे कॉल मत करो", "Stop", "WhatsApp only"):
            self.assertTrue(self.wa._explicit_stop(phrase))
        self.assertFalse(self.wa._explicit_stop("Do not call now, please call tomorrow"))
        self.message.body = "Do not call"
        self.wa._screen("C", "123")
        self.assertEqual(self.core.qualify.call_args.args, ("F", "opt_out"))

    def test_explicit_stop_for_paused_closed_or_previously_live_leads(self):
        self.wa._classify = Mock()
        for state, paused, shadow in (("Review", 0, 0), ("Stopped", 0, 0), ("Screening", 1, 0),
                                      ("Waiting", 1, 1), ("Connected", 0, 1)):
            with self.subTest(state=state), patch.dict(self.f, state=state, paused=paused), patch.dict(
                    self.settings, paused=paused, shadow_mode=shadow):
                self.chat.status = "Open"
                self.message.body = "Hello"
                self.assertIsNone(self.wa._screen("C", "123"))
                self.message.body = "Stop"
                self.wa._screen("C", "123")
                self.wa._screen("C", "123")
                self.core.qualify.assert_called_once()
                self.assertEqual(self.core.qualify.call_args.args, ("F", "opt_out"))
                self.core.qualify.reset_mock()
        self.wa._classify.assert_not_called()
        self.wa._batch_lock.assert_not_called()
        self.wa._send_notice.assert_not_called()

    def test_shadow_does_not_pause_or_send(self):
        self.settings.shadow_mode = self.f.shadow = 1
        self.message.body = "Stop"
        self.wa._screen("C", "123")
        self.assertEqual(self.chat.status, "Open")
        self.assertFalse(self.wa.notify(self.f))
        self.wa._send_notice.assert_not_called()

    def test_claim_and_notification_are_replay_safe(self):
        self.f.update(state="Dispatching", wa_message="123", wa_screened_message="123")
        def send(*args):
            self.assertEqual(self.chat.status, "Pending")
            self.assertEqual(self.f.wa_notice_state, "Sending")
            self.assertIsNotNone(self.f.wa_pending_since)
            return "Accepted", "provider-id"
        self.wa._send_notice.side_effect = send
        self.assertTrue(self.wa.notify(self.f))
        self.assertTrue(self.wa.notify(self.f))
        self.wa._send_notice.assert_called_once_with("C", self.settings.wa_notice)
        self.wa._record_notice.assert_called_once()
        self.assertEqual(self.f.wa_notice_id, "provider-id")
        self.f.state = "Waiting"
        self.wa.resume(self.f)
        self.assertEqual(self.chat.status, "Open")

    def test_stale_dispatch_or_converted_lead_cannot_send(self):
        self.f.update(state="Dispatching", wa_message="123", wa_screened_message="123")
        stale = Row(self.f, current_attempt="prior")
        self.assertFalse(self.wa.notify(stale))
        self.core.available.return_value = False
        self.assertFalse(self.wa.notify(self.f))
        self.wa._send_notice.assert_not_called()

    def test_during_notice_send_cancellation_prevents_call(self):
        self.f.update(state="Dispatching", wa_message="123", wa_screened_message="123")
        def cancel(*args):
            self.f.state = "Stopped"
            return "Accepted", "provider-id"
        self.wa._send_notice.side_effect = cancel
        self.assertFalse(self.wa.notify(self.f))
        self.assertEqual(self.f.wa_notice_state, "Accepted")
        self.assertEqual(self.f.state, "Stopped")
        self.wa._record_notice.assert_called_once()

    def test_definite_failure_reopens_only_owned_thread(self):
        self.f.update(state="Dispatching", wa_message="123", wa_screened_message="123")
        self.wa._send_notice.return_value = "Failed", ""
        self.assertFalse(self.wa.notify(self.f))
        self.assertEqual(self.chat.status, "Open")
        self.assertIsNone(self.f.wa_pending_since)
        self.assertFalse(self.wa.notify(self.f))
        self.wa._send_notice.assert_called_once()
        self.wa._record_notice.assert_not_called()

    def test_stale_no_answer_cannot_reopen_new_or_manually_held_chat(self):
        self.f.update(state="Waiting", wa_pending_since=self.now, wa_notice_state="Accepted")
        self.chat.status = "Pending"
        stale = Row(self.f)
        for changed in ({"current_attempt": "other"}, {"state": "Dispatching"}, {"paused": 1},
                        {"wa_pending_since": self.now + timedelta(minutes=1)}, {"state": "Stopped"}):
            with self.subTest(changed=changed), patch.dict(self.f, changed):
                self.wa.resume(stale)
                self.assertEqual(self.chat.status, "Pending")
        self.chat.linked_crm_lead = "another"
        self.wa.resume(stale)
        self.assertEqual(self.chat.status, "Pending")

    def test_provider_uncertainty_prevents_retry_and_dial(self):
        self.f.update(state="Dispatching", wa_message="123", wa_screened_message="123")
        self.wa._send_notice.return_value = "Unknown", ""
        self.assertFalse(self.wa.notify(self.f))
        self.assertFalse(self.wa.notify(self.f))
        self.wa._send_notice.assert_called_once()
        self.assertEqual(self.f.wa_notice_state, "Unknown")
        self.assertEqual(self.wa._delivery_status({"delivery_status": "Sent", "sent": False}), "Failed")

    def test_manual_pending_and_closed_window_block_dial(self):
        self.f.update(state="Dispatching", wa_message="123", wa_screened_message="123")
        self.chat.status = "Pending"
        self.assertFalse(self.wa.notify(self.f))
        self.chat.status = "Open"
        self.window.evaluate_send_permission.return_value = Row(can_send_free_form=False)
        self.assertFalse(self.wa.notify(self.f))
        self.wa._send_notice.assert_not_called()
