"""Offline XML callback and durable transfer contracts with isolated Frappe doubles."""
from datetime import datetime, timedelta
from importlib import import_module
import json
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qsl, urlsplit
from xml.etree import ElementTree as ET

APP = Path(__file__).resolve().parents[1] / "ai_lead_funnel"
CALLER, DID = "+15550100001", "+15550100002"
A = "11111111-1111-4111-8111-111111111111"
B = "22222222-2222-4222-8222-222222222222"
OTHER = "33333333-3333-4333-8333-333333333333"
BROWSER = "sip:desk01@registrar.vobiz.ai"
BASE = "https://clinic.example.org"


class Row(dict):
    __getattr__ = dict.get
    __setattr__ = dict.__setitem__

    def as_dict(self):
        return dict(self)


class TransferCallbacks(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 21, 10, 30)
        self.cfg = Row(inbound_transfer_method="Vobiz Transfer API", enabled=1, shadow_mode=0,
                       browser_transfer_enabled=1, pilot_only=1, pilot_numbers=CALLER, business_did=DID,
                       get_password=Mock(return_value="fixture-key-" * 4))
        self.log = Row(name="AIF-1 & A", user="desk", direction="Incoming", status="Ringing",
                       customer_number=CALLER, did_number=DID, agent_number=BROWSER,
                       request_json=json.dumps({"ai_funnel_refer_at": str(self.now), "ai_funnel_ring_seconds": 15}))
        self.mapping = Row(name="MAP", current_call_log=self.log.name, user=self.log.user,
                           enabled=1, browser_softphone_enabled=1, availability_status="Busy")
        self.frappe = Mock()
        self.frappe.local.site = "clinic.example.org"
        self.frappe.whitelist.return_value = lambda fn: fn
        self.frappe.utils.now_datetime.side_effect = lambda: self.now
        self.frappe.utils.get_datetime.side_effect = datetime.fromisoformat
        self.frappe.db.get_value.side_effect = lambda _, ref, *args, **kwargs: (
            Row(name=self.log.name, request_json=self.log.request_json) if ref == self.log.name else None)
        self.lifecycle, self.vsc, self.webrtc = Mock(), Mock(), Mock()
        self.lifecycle.TERMINAL = {"Completed", "Cancelled"}
        self.lifecycle.context.side_effect = lambda log: json.loads(log.request_json)
        self.lifecycle.lock_call.return_value = self.mapping, self.log
        self.lifecycle.presence.return_value = "tab"
        self.lifecycle.is_browser_call.return_value = True
        self.lifecycle.has_browser_terminal_event.return_value = False
        self.vsc.get_settings.return_value = {"webhook_base_url": BASE}
        self.vsc.get_profile_endpoint_uri.return_value = BROWSER
        self.webrtc._xml_response.side_effect = lambda xml: (200, xml)
        self.webrtc._plain_response.side_effect = lambda message, code: (code, message)
        self.webrtc._hangup_xml.return_value = "<Response><Hangup /></Response>"
        self.webrtc._empty_xml.return_value = "<Response />"
        self.webrtc._dial_callback_state.side_effect = lambda log, params: params["DialStatus"]
        self.webrtc._dial_user_xml.return_value = (
            f'<Response><Dial timeout="30" callerId="{DID[1:]}"><User>{BROWSER}</User></Dial></Response>')
        # Give the module its own relative imports so unrelated suites never see
        # our Frappe stubs, even when tests are discovered in a different order.
        package = ModuleType("_callback_test")
        package.__path__ = [str(APP)]
        package.agents = SimpleNamespace(queue_for_log=Mock(), LOG="Vobiz Call Log", unique_browser=Mock(return_value=True),
                                         _enabled=lambda cfg: bool(cfg.enabled and cfg.browser_transfer_enabled))
        package.core = SimpleNamespace(settings=lambda: self.cfg)
        api = SimpleNamespace(lifecycle=self.lifecycle, settings=self.vsc, webrtc=self.webrtc)
        modules = patch.dict(sys.modules, {package.__name__: package, "frappe": self.frappe,
                                         "vobiz_system_call.api": api})
        modules.start()
        self.addCleanup(modules.stop)
        self.app = import_module(package.__name__ + ".vobiz_transfer")
        self.client = self.app.client
        self.client.resolve_inbound = Mock(return_value=A)
        self.client.configured = Mock(return_value=True)
        self.client.confirm_inbound = Mock(return_value=None)
        self.client.transfer_caller = Mock(return_value=("transferred", "api_accepted"))
        self.frappe.whitelist.assert_called_once_with(allow_guest=True, methods=["POST"])

    def data(self):
        return json.loads(self.log.request_json)

    def bind(self):
        info = self.app.prepare(B, CALLER, DID)
        self.app.bind(self.log, self.mapping, info)

    def execute(self):
        return self.app.execute(self.cfg, self.mapping, self.log)

    def issue(self):
        self.bind()
        self.assertEqual(self.execute(), {"status": "transferred", "reason": "api_accepted"})
        uuid, self.caller, self.exit = self.client.transfer_caller.call_args.args
        self.assertEqual(uuid, A)

    def fetch(self, url, payload, **overrides):
        params = dict(parse_qsl(urlsplit(url).query))
        params.update(overrides)
        self.webrtc._request_params.return_value = payload
        return self.app.instructions(**params)

    def denied(self, result):
        status, body = result
        self.assertEqual(status, 403)
        for sensitive in (A, B, CALLER, DID, BROWSER, "fixture-key", "private", "grant="):
            self.assertNotIn(sensitive, body)

    def dial(self):
        status, body = self.fetch(self.caller, {"CallUUID": A})
        self.assertEqual(status, 200)
        return ET.fromstring(body).find("Dial").get("action")

    def test_legacy_default_and_outbound_keep_sip_refer(self):
        self.assertTrue(self.app.matches({}, {}))
        self.assertFalse(self.app.matches({"inbound_transfer_method": "unknown"}, {}))
        self.assertFalse(self.app.matches(self.cfg, {}))
        api = {"transfer_method": "vobiz_api"}
        self.assertTrue(self.app.matches(self.cfg, api))
        self.assertFalse(self.app.matches(self.cfg, api, inbound=False))
        self.assertTrue(self.app.matches(self.cfg, {}, inbound=False))
        self.assertFalse(self.app.matches(self.cfg, {"transfer_method": "unknown"}))

    def test_preflight_requires_explicit_trusted_https_origin(self):
        self.assertEqual(self.app.preflight(), [])
        for base in ("", "http://clinic.example.org", "https://127.0.0.1", BASE + "?private",
                     "https://user@clinic.example.org", "https://dev.local", BASE + "/app"):
            self.vsc.get_settings.return_value["webhook_base_url"] = base
            self.assertTrue(self.app.preflight())
            with self.assertRaises(self.client.Unavailable):
                self.app.prepare(B, CALLER, DID)
        self.vsc.get_settings.return_value["webhook_base_url"] = BASE
        self.client.configured.return_value = False
        self.assertTrue(self.app.preflight())
        self.client.resolve_inbound.assert_not_called()
        self.client.transfer_caller.assert_not_called()

    def test_reject_non_distinct_legs_before_reservation(self):
        self.client.resolve_inbound.return_value = B
        with self.assertRaisesRegex(self.client.Unavailable, "bridge_unresolved"):
            self.app.prepare(B, CALLER, DID)
        self.frappe.db.set_value.assert_not_called()
        self.client.transfer_caller.assert_not_called()

    def test_claim_committed_before_callbacks_and_no_repeat_post(self):
        def commit():
            saved = self.frappe.db.set_value.call_args.args
            self.assertEqual(saved[:2], ("Vobiz Call Log", self.log.name))
            raw = saved[2]["request_json"] if isinstance(saved[2], dict) else saved[3]
            self.assertEqual(json.loads(raw)[self.app.KEY]["phase"], "issued")
            self.client.transfer_caller.assert_not_called()

        def post(uuid, caller, exit_url, *, receipt):
            receipt["api_id"] = OTHER
            self.frappe.db.commit.assert_called_once()
            self.assertEqual(self.data()[self.app.KEY]["phase"], "issued")
            # Vobiz can request XML before its transfer API returns.
            self.assertEqual(self.fetch(exit_url, {"CallUUID": B})[0], 200)
            self.assertEqual(self.fetch(caller, {"CallUUID": A})[0], 200)
            return "transfer_unknown", "api_unknown"

        self.frappe.db.commit.side_effect = commit
        self.client.transfer_caller.side_effect = post
        self.bind()
        self.assertEqual(self.execute()["status"], "transfer_unknown")
        self.assertEqual(self.execute()["status"], "transfer_unknown")
        self.client.transfer_caller.assert_called_once()
        self.client.confirm_inbound.assert_called_once_with(A, CALLER, DID, B)
        self.frappe.logger.return_value.info.assert_called_once_with(
            "Vobiz transfer %s %s %s", self.log.name, OTHER, "api_unknown")
        self.assertTrue(self.data()[self.app.KEY]["dialed"])
        self.lifecycle.finish_locked.assert_not_called()

    def test_no_post_on_failed_claim_or_failed_live_check(self):
        self.bind()
        self.client.confirm_inbound.side_effect = self.client.Unavailable("call_not_live")
        self.assertEqual(self.execute(), {"status": "transfer_failed", "reason": "call_not_live"})
        self.frappe.db.commit.assert_not_called()
        self.client.confirm_inbound.side_effect = None
        self.frappe.db.commit.side_effect = RuntimeError("storage unavailable")
        with self.assertRaises(RuntimeError):
            self.execute()
        self.client.transfer_caller.assert_not_called()

    def test_declined_request_remains_single_use(self):
        self.bind()
        self.client.transfer_caller.return_value = "transfer_failed", "api_rejected"
        self.assertEqual(self.execute(), {"status": "transfer_failed", "reason": "api_rejected"})
        self.assertEqual(self.execute()["status"], "transfer_unknown")
        self.client.transfer_caller.assert_called_once()

    def test_changed_binding_or_unavailable_mapping_blocks_before_post(self):
        self.bind()
        for target, key, value in (
                (self.log, "agent_number", "sip:other@registrar.vobiz.ai"),
                (self.log, "customer_number", "+15550100003"), (self.log, "status", "Cancelled"),
                (self.mapping, "current_call_log", "different"), (self.mapping, "user", "other"),
                (self.mapping, "enabled", 0), (self.mapping, "availability_status", "Available"),
                (self.cfg, "inbound_transfer_method", "SIP REFER"), (self.cfg, "browser_transfer_enabled", 0),
                (self.vsc.get_settings.return_value, "webhook_base_url", "https://other.example.org")):
            with self.subTest(key=key), patch.dict(target, {key: value}):
                self.assertEqual(self.execute()["status"], "transfer_failed")
        self.client.confirm_inbound.assert_not_called()
        self.client.transfer_caller.assert_not_called()

    def test_xml_uses_held_browser_only_no_recording_and_escaped_action(self):
        self.issue()
        for url in (self.caller, self.exit):
            self.assertTrue(url.startswith(BASE + self.app.WEBHOOK + "?"))
            self.assertNotIn("fixture-key", url)
            self.assertNotIn(CALLER[1:], url)
            self.assertNotIn(BROWSER, url)
        self.assertNotEqual(self.caller, self.exit)
        payload = {"CallUUID": A, "To": "sip:spoof@registrar.vobiz.ai"}
        status, xml = self.fetch(self.caller, payload)
        self.assertEqual(status, 200)
        self.assertIn("&amp;", xml)
        self.assertNotIn("spoof", xml)
        root = ET.fromstring(xml)
        self.assertEqual([node.tag for node in root.iter()], ["Response", "Dial", "User"])
        dial = root.find("Dial")
        self.assertEqual(dial[0].text, BROWSER)
        self.assertEqual(dial.get("callerId"), DID[1:])
        self.assertEqual(dial.get("timeout"), "15")
        self.assertEqual(dial.get("method"), "POST")
        self.assertNotIn("callbackUrl", dial.attrib)
        action = urlsplit(dial.get("action"))
        self.assertEqual(action.path, self.app.WEBHOOK)
        self.assertEqual(dict(parse_qsl(action.query))["ref"], self.log.name)
        self.assertEqual(dict(parse_qsl(action.query))["leg"], "done")
        self.webrtc._dial_user_xml.assert_called_once_with(BROWSER, DID)
        self.assertNotIn("browser_session_answered", self.data())

    def test_signatures_isolate_roles_sites_and_refs_before_lock(self):
        self.issue()
        for override in ({"leg": "ai"}, {"leg": "done"}, {"leg": "unknown"}, {"ref": "different"},
                         {"ref": ["like", "%"]}, {"grant": "0" * 64}, {"grant": None}):
            self.denied(self.fetch(self.caller, {"CallUUID": A}, **override))
        self.frappe.local.site = "other.example.org"
        self.denied(self.fetch(self.caller, {"CallUUID": A}))
        self.lifecycle.lock_call.assert_not_called()

    def test_ai_exit_and_caller_dial_once_for_the_exact_legs(self):
        self.issue()
        for url, wrong in ((self.exit, A), (self.caller, B)):
            for supplied in ({}, {"CallUUID": wrong}, {"CallUUID": OTHER}):
                self.denied(self.fetch(url, supplied))
        self.dial()
        self.denied(self.fetch(self.caller, {"CallUUID": A}))
        status, xml = self.fetch(self.exit, {"CallUUID": B})
        self.assertEqual(status, 200)
        self.assertEqual([n.tag for n in ET.fromstring(xml).iter()], ["Response", "Hangup"])
        self.denied(self.fetch(self.exit, {"CallUUID": B}))
        self.webrtc._dial_user_xml.assert_called_once()

    def test_callback_rechecks_authority_under_lock(self):
        self.issue()

        def invalidate(_):
            self.cfg.get_password.return_value = "other-secret-" * 4
            return self.mapping, self.log

        self.lifecycle.lock_call.side_effect = invalidate
        self.denied(self.fetch(self.caller, {"CallUUID": A}))
        self.lifecycle.lock_call.assert_called_once()
        self.webrtc._dial_user_xml.assert_not_called()

    def test_reject_expired_future_or_revoked_call_without_dial(self):
        self.issue()
        original = self.now
        for delta in (-1, 31):
            self.now = original + timedelta(seconds=delta)
            self.denied(self.fetch(self.caller, {"CallUUID": A}))
            self.denied(self.fetch(self.exit, {"CallUUID": B}))
        self.now = original
        self.mapping.current_call_log = "another"
        self.denied(self.fetch(self.caller, {"CallUUID": A}))
        self.webrtc._dial_user_xml.assert_not_called()

    def test_ring_timeout_and_reservation_revalidation(self):
        self.issue()
        original = self.data()
        for bad in (1, 61, "15", True, None):
            self.log.request_json = json.dumps(dict(original, ai_funnel_ring_seconds=bad))
            self.denied(self.fetch(self.caller, {"CallUUID": A}))
        for flag in ("agent_cancelled", "browser_session_answered"):
            self.log.request_json = json.dumps(dict(original, **{flag: True}))
            self.denied(self.fetch(self.caller, {"CallUUID": A}))
        self.log.request_json = json.dumps(original)
        self.lifecycle.presence.return_value = None
        self.denied(self.fetch(self.caller, {"CallUUID": A}))
        self.webrtc._dial_user_xml.assert_not_called()

    def test_callback_exception_rolls_back_and_masks_provider_data(self):
        self.issue()
        self.lifecycle.lock_call.side_effect = RuntimeError("private " + BROWSER)
        self.denied(self.fetch(self.caller, {"CallUUID": A}))
        self.frappe.db.rollback.assert_called_once()
        self.webrtc._dial_user_xml.assert_not_called()

    def test_masked_invalid_response_and_secret_errors(self):
        self.issue()
        valid = self.webrtc._dial_user_xml.return_value
        for bad in (valid.replace("<Dial ", '<Dial record="true" '), valid.replace(DID[1:], "123"),
                    valid.replace("<User>", "<User><Number>123</Number>"),
                    valid.replace("<Response>", '<Response action="private">'), "<private", "<Response><Dial callerId='1'><Number>private</Number></Dial></Response>",
                    f"<Response><Record/><Dial callerId='1'><User>{BROWSER}</User></Dial></Response>"):
            self.webrtc._dial_user_xml.return_value = bad
            self.denied(self.fetch(self.caller, {"CallUUID": A}))
        self.cfg.get_password.return_value = None
        self.denied(self.fetch(self.caller, {"CallUUID": A}))
        self.assertFalse(self.data()[self.app.KEY].get("dialed"))

    def test_final_callback_requires_caller_and_only_closes_once(self):
        self.issue()
        done = self.dial()
        self.now += timedelta(minutes=10)
        for payload in ({}, {"DialALegUUID": B}, {"CallUUID": OTHER}):
            self.denied(self.fetch(done, dict(payload, DialStatus="completed")))
        self.lifecycle.finish_locked.assert_not_called()
        payload = {"DialALegUUID": A, "DialStatus": "no-answer"}
        self.assertEqual(self.fetch(done, payload)[0], 200)
        self.fetch(done, dict(payload, DialStatus="completed"))
        self.lifecycle.finish_locked.assert_called_once_with(
            self.mapping, self.log, "vobiz-browser-ended", status="No Answer", confirmed_end=True)
        self.now += timedelta(days=1)
        self.denied(self.fetch(done, payload))

    def test_sales_end_schedules_release_once(self):
        self.issue()
        self.log.request_json = json.dumps(dict(self.data(), ai_lead_funnel_attempt="LEAD-1"))
        done = self.dial()
        for _ in range(2):
            self.assertEqual(self.fetch(done, {"CallUUID": A, "DialStatus": "completed"})[0], 200)
        self.app.agents.queue_for_log.assert_called_once_with(self.log.name)

    def test_provider_completion_does_not_manufacture_an_answer(self):
        self.issue()
        done = self.dial()
        self.assertEqual(self.fetch(done, {"CallUUID": A, "DialStatus": "completed"})[0], 200)
        self.assertEqual(self.lifecycle.finish_locked.call_args.kwargs["status"], "Cancelled")

    def test_browser_answer_is_required_to_mark_completed(self):
        self.issue()
        done = self.dial()
        self.log.request_json = json.dumps(dict(self.data(), browser_session_answered=True))
        self.assertEqual(self.fetch(done, {"DialALegUUID": A, "DialStatus": "completed"})[0], 200)
        self.assertEqual(self.lifecycle.finish_locked.call_args.kwargs["status"], "Completed")


if __name__ == "__main__":
    unittest.main()
