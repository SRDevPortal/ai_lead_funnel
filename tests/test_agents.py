"""Offline integration contracts for the ERP browser handoff. No live bench or provider."""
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

    def as_dict(self):
        return self


class HandoffTest(unittest.TestCase):
    def setUp(self):
        self.time = datetime(2026, 12, 16, 11)
        self.config = Row(enabled=1, paused=0, browser_transfer_enabled=1, shadow_mode=0,
                          assignment_rule="POOL", prefer_previous=1, reservation_seconds=30,
                          ring_seconds=15, business_did="+15550101010")
        self.funnel = Row(doctype="AI Lead Funnel", name="F", current_attempt="A", lead="L",
                          state="Connected", previous_agent="agent-b")
        self.attempt = Row(doctype="AI Lead Attempt", name="A", call_id="DGX-1", answered_at=self.time,
                           lead="L", funnel="F", number="+15550101011")
        self.lead = Row(name="L", doctype="CRM Lead", status="Follow up", sr_lead_pipeline="Clinic")
        self.rule = Row(name="POOL", doctype="New Assignement System Rule", pipeline="Clinic")
        self.docs = {(row.doctype, row.name): row for row in (
            self.funnel, self.attempt, self.lead, self.rule)}
        self.users = {u: Row(name="M-" + u, user=u, enabled=1, accept_calls=1, queue_source="CRM Lead",
                             browser_softphone_enabled=1, browser_softphone_username=u,
                             pipeline="Clinic", availability_status="Available")
                      for u in ("agent-a", "agent-b")}
        self.frappe, self.core, self.vsc, self.lifecycle = Mock(), Mock(), Mock(), Mock()
        self.service, self.console, self.human = Mock(), Mock(), Mock()
        self.frappe.get_doc.side_effect = self.get_doc
        self.frappe.db.exists.side_effect = lambda dt, _: dt == self.rule.doctype
        self.frappe.db.get_value.side_effect = self.get_value
        self.frappe.db.set_value.side_effect = lambda dt, name, values, *args: self.docs[dt, name].update(
            {values: args[0]} if args else values)
        self.frappe.get_all.return_value = list(self.users.values())
        self.frappe.PermissionError = PermissionError
        self.frappe.throw.side_effect = PermissionError
        self.frappe.utils.now_datetime.side_effect = lambda: self.time
        self.frappe.utils.now.side_effect = lambda: self.time.isoformat()
        self.frappe.utils.get_datetime.side_effect = lambda t: datetime.fromisoformat(t) if isinstance(t, str) else t
        self.core.settings.return_value = self.config
        self.core.recheck.return_value = True
        self.vsc.get_settings.return_value = Row(enable_cdr_sync=1)
        self.vsc.CALL_DEVICE_BROWSER_SOFTPHONE = "Browser Softphone"
        self.vsc.get_browser_softphone_registrar.return_value = "pbx.test"
        self.vsc.get_call_device.return_value = "Browser Softphone"
        self.vsc.get_profile_endpoint_uri.side_effect = lambda mapping, cfg: f"sip:{mapping.user}@pbx.test"
        self.lifecycle.MappingLockBusy = BlockingIOError
        self.lifecycle.assert_available = Mock()
        self.lifecycle.TERMINAL = {"Completed", "Cancelled", "No Answer", "Failed"}
        self.lifecycle.context.side_effect = lambda log: json.loads(log.request_json)
        self.lifecycle.provider_datetime.side_effect = lambda t: datetime.fromisoformat(t) if t else None
        self.lifecycle.has_browser_terminal_event.side_effect = lambda log: (
            json.loads(log.request_json).get("browser_terminal_event") == "onCallTerminated")
        self.lifecycle.healthy_browser_call.return_value = False
        self.lifecycle.lock_mapping.side_effect = lambda user, **kwargs: self.users[user]
        self.lifecycle.lock_call.side_effect = self.lock_call
        self.lifecycle.finish_locked.side_effect = self.finish
        self.human.mark_mapping_busy.side_effect = self.busy
        self.service.assign_lead.side_effect = self.assign_lead
        self.service.evaluate_assignment_readiness.return_value = (True, False, None)
        self.eligibility = Mock()
        self.provider, self.recovery = Mock(), Mock()
        self.recovery.attempt.side_effect = lambda *args, **kwargs: nullcontext(True)
        self.eligibility.get_candidate_agents.return_value = [Row(agent=u) for u in self.users]
        modules = {
            "frappe": self.frappe, "ai_lead_funnel.core": self.core,
            "vobiz_system_call.api": Row(lifecycle=self.lifecycle, settings=self.vsc),
            "vobiz_system_call.api.settings": self.vsc,
            "new_assignement_system.engine.eligibility": self.eligibility,
            "new_assignement_system.engine.service": self.service,
            "vobiz_click_to_call.api.console": self.console,
            "vobiz_click_to_call.api.call": self.human,
            "vobiz_click_to_call.services": Row(recovery_policy=self.recovery),
            "vobiz_click_to_call.services.client": Row(VobizClient=self.provider),
            "vobiz_click_to_call.services.queue_sources": Row(queue_includes=lambda q, source: q == source),
            "vobiz_click_to_call.services.safety": Row(get_working_hours_block_reason=lambda m: m.hours_block),
        }
        for context in (patch.dict(sys.modules, modules), patch.object(ai_lead_funnel, "core", self.core, create=True)):
            context.start()
            self.addCleanup(context.stop)
        path = Path(ai_lead_funnel.__file__).with_name("agents.py")
        spec = importlib.util.spec_from_file_location("ai_lead_funnel.agents", path)
        self.agents = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.agents)

    def get_doc(self, dt, name=None, **kwargs):
        if isinstance(dt, dict):
            row = Row(dt)
            row.name = row.call_key or "RES"
            self.docs[row.doctype, row.name] = row
            row.insert = lambda **kwargs: row
            return row
        return self.docs[dt, name]

    def get_value(self, dt, name, field, **kwargs):
        if isinstance(name, dict):
            name = "RES"
        row = self.docs[dt, name]
        return row if isinstance(field, list) else row.get(field)

    def lock_call(self, name):
        log = self.docs["Vobiz Call Log", name]
        return self.users[log.user], log

    def busy(self, mapping, log):
        user = next(u for u in self.users.values() if u.name == mapping)
        user.update(availability_status="Busy", current_call_log=log, accept_calls=0)

    @staticmethod
    def finish(mapping, log, event, status):
        if mapping.current_call_log == log.name:
            mapping.current_call_log = None
        log.status = status

    def assign_lead(self, lead, agent, **kwargs):
        self.assertEqual(self.lead.name, lead)
        self.lead.lead_owner = agent
        return {"status": "ok"}

    def browser_answer(self):
        _, log = self.lock_call(self.attempt.call_log)
        data = json.loads(log.request_json)
        data["browser_session_answered"] = True
        # Vobiz keeps the incoming leg Ringing and does not set answer_time.
        log.update(request_json=json.dumps(data), event="onCallAnswered",
                   call_status="browser-audio-connected", modified=self.time.isoformat())
        return log

    def reserve(self):
        return self.agents.reserve(self.funnel, self.attempt, self.config)

    def event(self, event, reservation="RES"):
        return self.agents.transfer_event(self.funnel, self.attempt,
                                          {"type": event, "reservation_id": reservation})

    def test_block_non_live_and_outdated_calls(self):
        for row, key, value in [(self.attempt, "answered_at", None), (self.attempt, "ended_at", self.time),
                                (self.funnel, "current_attempt", "other"), (self.funnel, "state", "Junk"),
                                (self.config, "paused", 1), (self.config, "shadow_mode", 1)]:
            with self.subTest(key=key):
                original = row.get(key)
                row[key] = value
                self.assertEqual(self.reserve(), {"status": "blocked"})
                row[key] = original
        self.core.recheck.return_value = False
        self.assertEqual(self.reserve(), {"status": "blocked"})
        self.human.mark_mapping_busy.assert_not_called()

    def test_unresolved_dedupe_prevents_unassignable_transfer(self):
        self.service.evaluate_assignment_readiness.return_value = (False,False,"Waiting for CRM")
        self.assertEqual(self.reserve()["status"], "unavailable")
        self.eligibility.get_candidate_agents.assert_not_called()
        self.lifecycle.lock_mapping.assert_not_called()

    def test_browser_only_and_no_adjacent_pipeline(self):
        for key, bad in [("browser_softphone_enabled", 0), ("enabled", 0), ("accept_calls", 0),
                         ("hours_block", "off shift"), ("current_call_log", "other"),
                         ("pipeline", "unrelated"), ("queue_source", "Patient")]:
            with self.subTest(key=key):
                originals = [m.get(key) for m in self.users.values()]
                for m in self.users.values():
                    m[key] = bad
                self.assertEqual(self.reserve()["status"], "unavailable")
                for m, value in zip(self.users.values(), originals):
                    m[key] = value
        self.vsc.get_call_device.return_value = "Mobile Bridge"
        self.assertEqual(self.reserve()["status"], "unavailable")
        self.vsc.get_call_device.return_value = "Browser Softphone"
        self.console.is_agent_console_online.return_value = False
        self.assertEqual(self.reserve()["status"], "unavailable")
        self.console.is_agent_console_online.return_value = True
        self.lifecycle.presence.return_value = None
        self.assertEqual(self.reserve()["status"], "unavailable")
        self.human.mark_mapping_busy.assert_not_called()

    def test_previous_agent_preferred_and_idempotent(self):
        self.attempt.sip_id = "original-dialog@voice.test"
        first = self.reserve()
        self.assertEqual(first, {"status": "reserved", "reservation_id": "RES",
                                 "endpoint": "sip:agent-b@pbx.test", "pipeline": "Clinic", "ring_seconds": 15})
        self.assertEqual(first, self.reserve())
        self.human.mark_mapping_busy.assert_called_once()
        _, log = self.lock_call(self.attempt.call_log)
        self.assertEqual(log.did_number, self.config.business_did)
        self.assertIsNone(log.call_uuid)
        self.assertIsNone(log.sip_call_id)
        self.assertEqual(log.reference_name, "L")
        self.assertEqual(log.direction, "Incoming")
        self.assertNotIn("conference", log.request_json)
        self.service.assign_lead.assert_not_called()

    def test_route_scopes_candidates_before_claiming_available_agent(self):
        import hashlib
        self.attempt.update(direction="Inbound", did="+15550101121", trunk="ST_TEST",
                            sr_lead_pipeline="Clinic")
        self.config.update(assignment_rule=None, pipelines="Clinic",
                           phone_routes=[dict(direction="Inbound", did=self.attempt.did, trunk="ST_TEST",
                                              pipeline="Clinic", assignment_rule="POOL")])
        allowed = {hashlib.sha256(b"sip:agent-a@pbx.test").hexdigest()}
        self.assertEqual(self.agents.reserve(self.funnel, self.attempt, self.config, allowed=set())["status"],
                         "unavailable")
        self.human.mark_mapping_busy.assert_not_called()
        r = self.agents.reserve(self.funnel, self.attempt, self.config, allowed=allowed)
        self.assertEqual(r["endpoint"], "sip:agent-a@pbx.test")
        self.lifecycle.lock_mapping.assert_called_once_with("agent-a", nowait=True)
        self.assertEqual(self.lock_call(self.attempt.call_log)[1].did_number, self.attempt.did)
        self.assertIsNone(self.users["agent-b"].current_call_log)
        self.config.phone_routes[0]["trunk"] = "another"
        self.assertFalse(self.event("transferring"))
        self.assertIsNone(self.users["agent-a"].current_call_log)
        self.service.assign_lead.assert_not_called()

    def test_pipeline_change_between_answer_and_reservation_blocks_transfer(self):
        self.attempt.sr_lead_pipeline = "New department"
        self.assertEqual(self.reserve()["status"], "unavailable")
        self.human.mark_mapping_busy.assert_not_called()

    def test_answered_browser_cannot_be_released_by_failure_event(self):
        self.reserve()
        self.assertTrue(self.event("transferring"))
        self.browser_answer()
        self.assertTrue(self.event("transfer_failed"))
        self.assertEqual(self.attempt.transfer_status, "Unknown")
        self.assertEqual(self.users["agent-b"].current_call_log, self.attempt.call_log)
        self.service.assign_lead.assert_not_called()

    def test_mapping_contention_falls_back_without_mobile_dial(self):
        self.lifecycle.lock_mapping.side_effect = [BlockingIOError(), self.users["agent-a"]]
        self.assertEqual(self.reserve()["endpoint"], "sip:agent-a@pbx.test")
        self.assertEqual(self.lifecycle.lock_mapping.call_count, 2)

    def test_two_enabled_users_holding_same_sip_login_never_get_reserved(self):
        self.frappe.db.exists.side_effect = lambda dt, _: dt in {"Vobiz User Mapping", self.rule.doctype}
        self.assertEqual(self.reserve()["status"], "unavailable")
        self.human.mark_mapping_busy.assert_not_called()

    def test_other_browser_agent_does_not_receive_ownership(self):
        self.reserve()
        self.event("transferring")
        log = self.browser_answer()
        log.user = "agent-a"
        with self.assertRaises(PermissionError):
            self.event("transferred")
        self.service.assign_lead.assert_not_called()

    def test_endpoint_must_be_a_sip_address(self):
        self.vsc.get_profile_endpoint_uri.side_effect = None
        for uri in ("tel:+15550101012", "sip:15550101012@pbx.test", "sip:agent-b@untrusted.test"):
            self.vsc.get_profile_endpoint_uri.return_value = uri
            self.assertEqual(self.reserve()["status"], "unavailable")
        self.human.mark_mapping_busy.assert_not_called()

    def test_expired_and_mismatched_bridges_rejected(self):
        self.reserve()
        self.assertFalse(self.event("transferred"))
        self.assertFalse(self.event("transferring", "wrong"))
        self.time += timedelta(seconds=31)
        self.assertFalse(self.event("transferring"))
        self.assertEqual(self.attempt.transfer_status, "Expired")
        self.assertIsNone(self.users["agent-b"].current_call_log)
        self.service.assign_lead.assert_not_called()

    def test_stop_before_transfer_releases_unused_hold(self):
        self.reserve()
        self.core.recheck.return_value = False
        self.assertFalse(self.event("transferring"))
        self.assertIsNone(self.users["agent-b"].current_call_log)
        self.service.assign_lead.assert_not_called()

    def test_failure_does_not_release_newer_mapping(self):
        self.reserve()
        self.assertTrue(self.event("transferring"))
        self.users["agent-b"].current_call_log = "newer-call"
        self.assertTrue(self.event("transfer_failed"))
        self.assertEqual(self.users["agent-b"].current_call_log, "newer-call")
        self.assertFalse(self.event("transferred"))
        self.service.assign_lead.assert_not_called()

    def test_ambiguous_transfer_stays_reserved_until_verified(self):
        self.reserve()
        self.assertTrue(self.event("transferring"))
        self.assertTrue(self.event("transfer_unknown"))
        self.time += timedelta(minutes=5)
        self.agents.reconcile("RES")
        self.agents.cancel_pending(self.funnel, self.attempt)
        self.assertEqual(self.users["agent-b"].current_call_log, self.attempt.call_log)
        self.service.assign_lead.assert_not_called()
        self.assertTrue(self.event("transferred"))
        self.service.assign_lead.assert_not_called()
        self.browser_answer()
        self.assertTrue(self.event("transferred"))
        self.assertTrue(self.event("transferred"))
        self.service.assign_lead.assert_called_once()

    def test_only_confirmed_agents_post_commit_disposition_finalizes(self):
        self.reserve()
        self.assertTrue(self.event("transferring"))
        self.browser_answer()
        self.assertTrue(self.event("transferred"))
        self.funnel.state = "Transferred"
        _, log = self.lock_call(self.attempt.call_log)
        log.update(disposition_by="different", disposition_at=self.time, disposition="Callback",
                   follow_up_datetime=self.time + timedelta(days=2))
        self.agents.on_call_change(log)
        self.frappe.db.after_commit.add.assert_called_once()
        self.core.human_outcome.assert_not_called()
        self.agents.finish_call(self.funnel, self.attempt)
        self.agents.reconcile("RES")
        self.core.human_outcome.assert_not_called()
        log.disposition_by = log.user
        self.agents.reconcile("RES")
        self.core.human_outcome.assert_called_once_with("F", "A", "agent-b", "Callback",
                                                       callback_at=log.follow_up_datetime)
        self.attempt.disposition = "Callback"
        self.core.recheck.reset_mock()
        self.agents.reconcile("RES")
        self.core.human_outcome.assert_called_once()
        self.core.recheck.assert_called_once_with("F")

    def test_blank_pipeline_cannot_be_a_wildcard(self):
        self.rule.pipeline = ""
        for bad in (None, "", " ", "Clinic ", " clinic", "clinic", "Clinics"):
            with self.subTest(mapping=bad):
                for mapping in self.users.values():
                    mapping.pipeline = bad
                self.assertEqual(self.reserve()["status"], "unavailable")
        for bad in (None, "", " ", " Clinic"):
            with self.subTest(lead=bad):
                self.lead.sr_lead_pipeline = bad
                for mapping in self.users.values():
                    mapping.pipeline = bad
                self.assertEqual(self.reserve()["status"], "unavailable")
        self.human.mark_mapping_busy.assert_not_called()

    def test_previous_agent_from_wrong_pipeline_is_skipped(self):
        self.users["agent-b"].pipeline = "Other"
        self.assertEqual(self.reserve()["endpoint"], "sip:agent-a@pbx.test")
        self.assertEqual(self.docs["AI Agent Reservation", "RES"].lead_pipeline, "Clinic")
        self.assertEqual(self.frappe.get_all.call_args.kwargs["filters"]["pipeline"], "Clinic")

    def test_changed_lead_and_mapping_cannot_move_reservation_to_another_pipeline(self):
        self.rule.pipeline = ""
        self.reserve()
        self.lead.sr_lead_pipeline = self.users["agent-b"].pipeline = "Other"
        self.assertFalse(self.event("transferring"))
        self.assertEqual(self.attempt.transfer_status, "Expired")
        self.service.assign_lead.assert_not_called()

    def test_blank_mapping_during_reservation_recheck_releases_hold(self):
        self.reserve()
        self.users["agent-b"].pipeline = ""
        self.assertEqual(self.reserve()["status"], "unavailable")
        self.assertEqual(self.attempt.transfer_status, "Expired")
        self.assertFalse(self.event("transferring"))

    def test_browser_answer_before_refer_cannot_be_reused(self):
        self.reserve()
        self.browser_answer()
        self.assertFalse(self.event("transferring"))
        self.assertFalse(self.event("transferred"))
        self.service.assign_lead.assert_not_called()

    def test_vobiz_api_inbound_sales_keeps_original_reservation_until_answer(self):
        self.attempt.update(direction="Inbound", sip_id="11111111-1234-4321-9234-123456789001")
        self.config.inbound_transfer_method = "Vobiz Transfer API"
        self.config.get_password = lambda *args, **kwargs: "fixture-" * 5
        self.frappe.local.site = "erp.example.test"
        self.vsc.get_settings.return_value.webhook_base_url = "https://erp.example.test"
        self.vsc.get_browser_softphone_registrar.return_value = "registrar.vobiz.ai"
        self.vsc.get_profile_endpoint_uri.side_effect = lambda row, _: f"sip:{row.user}@registrar.vobiz.ai"
        self.lead.lead_owner = "previous"
        path = Path(ai_lead_funnel.__file__).with_name("vobiz_transfer.py")
        spec = importlib.util.spec_from_file_location("ai_lead_funnel.vobiz_transfer", path)
        transport = importlib.util.module_from_spec(spec)
        with patch.object(ai_lead_funnel, "agents", self.agents, create=True), patch.object(
                ai_lead_funnel, "vobiz_transfer", transport, create=True):
            spec.loader.exec_module(transport)
            with patch.object(transport.client, "resolve_inbound", return_value="11111111-1234-4321-9234-123456789002"), patch.object(
                    transport.client, "confirm_inbound"), patch.object(
                    transport.client, "transfer_caller", return_value=("transferred", "api_accepted")) as post:
                result = self.agents.reserve(self.funnel, self.attempt, self.config, via_api=True)
                self.assertEqual(result.get("transfer_method"), "vobiz_api", result)
                request = dict(reservation_id=result["reservation_id"], transfer_method="vobiz_api")
                execute = lambda: self.agents.execute_vobiz(self.funnel, self.attempt, self.config, request)
                self.assertEqual(execute()["status"], "blocked")
                self.assertTrue(self.event("transferring"))
                with patch.dict(request, reservation_id="other"):
                    self.assertEqual(execute()["status"], "blocked")
                post.assert_not_called()
                self.assertEqual(execute()["status"], "transferred")
                self.assertNotEqual(execute()["status"], "transferred")
                post.assert_called_once()
                self.assertTrue(self.event("transferred"))
                self.service.assign_lead.assert_not_called()
                self.funnel.state = "Transferred"
                self.browser_answer()
                self.agents.reconcile("RES")
                self.assertEqual(self.lead.lead_owner, self.attempt.agent)
                self.service.assign_lead.assert_called_once()
                mapping, log = self.lock_call(self.attempt.call_log)
                res = self.docs[self.agents.RESERVATION, "RES"]
                context = json.loads(log.request_json)
                info = context["ai_vobiz"]
                # No browser CDR UUID. Only the signed Dial action can end the hold.
                info.update(dialed=True)
                log.update(status="Completed", call_status="vobiz-browser-ended",
                           request_json=json.dumps(context))
                mapping.current_call_log = None
                self.agents.reconcile("RES")
                self.assertEqual(res.active_key, mapping.user)
                info.update(ended=True)
                log.request_json = json.dumps(context)
                with patch.dict(self.attempt, sip_id="wrong"):
                    self.agents.reconcile("RES")
                    self.assertEqual(res.active_key, mapping.user)
                mapping.current_call_log = "next-call"
                self.agents.reconcile("RES")
                self.assertIsNone(res.active_key)
                self.assertEqual(res.status, "Released")
                self.assertEqual(mapping.current_call_log, "next-call")
                self.assertFalse(self.attempt.provider_uuid)
                self.service.assign_lead.assert_called_once()

    def test_transfer_ack_alone_never_fabricates_audio_or_assigns(self):
        self.lead.lead_owner = "previous"
        self.funnel.previous_agent = "previous"
        self.reserve()
        self.assertTrue(self.event("transferring"))
        self.assertTrue(self.event("transferred"))
        _, log = self.lock_call(self.attempt.call_log)
        self.assertEqual(log.status, "Ringing")
        self.assertEqual(log.call_status, "browserCallStarted")
        self.assertIsNone(log.answer_time)
        self.assertEqual(self.docs["AI Agent Reservation", "RES"].ownership_status, "Awaiting connection")
        # A status string and an answer timestamp alone are insufficient.
        log.update(status="Connected", call_status="browser-audio-connected", answer_time=self.time)
        self.agents.reconcile("RES")
        self.assertEqual(self.lead.lead_owner, "previous")
        self.assertEqual(self.funnel.previous_agent, "previous")
        self.service.assign_lead.assert_not_called()

    def test_late_browser_answer_assigns_once_even_if_owner_is_later_changed(self):
        self.lead.lead_owner = "other"
        self.reserve()
        self.event("transferring")
        self.event("transferred")
        self.funnel.state = "Transferred"
        self.service.assign_lead.assert_not_called()
        self.time += timedelta(seconds=3)
        log = self.browser_answer()
        self.agents.on_call_change(log)
        self.frappe.db.after_commit.add.assert_called_once()
        self.agents.reconcile("RES")
        self.assertEqual(log.status, "Connected")
        self.assertEqual(self.lead.lead_owner, self.attempt.agent)
        self.assertEqual(self.docs["AI Agent Reservation", "RES"].ownership_status, "Assigned")
        self.lead.lead_owner = "subsequent-manual-assignment"
        self.agents.reconcile("RES")
        self.assertTrue(self.event("transferred"))
        self.assertEqual(self.lead.lead_owner, "subsequent-manual-assignment")
        self.service.assign_lead.assert_called_once()

    def test_browser_answer_first_still_requires_successful_transfer(self):
        self.reserve()
        self.event("transferring")
        self.browser_answer()
        self.agents.reconcile("RES")
        self.service.assign_lead.assert_not_called()
        self.assertTrue(self.event("transfer_failed"))
        self.assertFalse(self.event("transferred"))
        self.service.assign_lead.assert_not_called()

    def test_late_proof_after_closed_lead_cannot_change_owner(self):
        self.reserve()
        self.event("transferring")
        self.event("transferred")
        self.browser_answer()
        self.core.recheck.return_value = False
        self.agents.reconcile("RES")
        self.assertEqual(self.docs["AI Agent Reservation", "RES"].ownership_status, "Skipped")
        self.service.assign_lead.assert_not_called()

    def test_pipeline_changed_after_refer_blocks_ownership(self):
        self.reserve()
        self.event("transferring")
        self.browser_answer()
        self.users["agent-b"].pipeline = "Other"
        self.assertTrue(self.event("transferred"))
        self.assertEqual(self.docs["AI Agent Reservation", "RES"].ownership_status, "Review needed")
        self.service.assign_lead.assert_not_called()
        self.core.audit.assert_called_once()

    def test_browser_proof_for_other_attempt_or_endpoint_is_rejected(self):
        self.reserve()
        self.event("transferring")
        log = self.browser_answer()
        original = log.request_json
        log.request_json = json.dumps(dict(json.loads(original), ai_lead_funnel_attempt="another"))
        with self.assertRaises(PermissionError):
            self.event("transferred")
        log.request_json = original
        log.agent_number = "sip:other@pbx.test"
        self.event("transferred")
        self.service.assign_lead.assert_not_called()
        self.assertEqual(self.docs["AI Agent Reservation", "RES"].ownership_status, "Review needed")

    def test_existing_owner_requires_proof_but_no_repeat_assignment(self):
        self.lead.lead_owner = "agent-b"
        self.reserve()
        self.event("transferring")
        self.browser_answer()
        self.event("transferred")
        self.assertEqual(self.docs["AI Agent Reservation", "RES"].ownership_status, "Assigned")
        self.service.assign_lead.assert_not_called()

    def test_assignment_skip_is_durable_and_does_not_force_owner(self):
        self.lead.lead_owner = "old"
        self.service.assign_lead.side_effect = None
        self.service.assign_lead.return_value = {"status": "skipped", "reason": "fresh_lead_limit_reached"}
        self.reserve()
        self.event("transferring")
        self.browser_answer()
        self.assertTrue(self.event("transferred"))
        self.agents.reconcile("RES")
        self.assertEqual(self.lead.lead_owner, "old")
        self.assertEqual(self.docs["AI Agent Reservation", "RES"].ownership_status, "Review needed")
        self.core.audit.assert_called_once()
        self.service.assign_lead.assert_called_once()

    def test_assignment_exception_rolls_back_only_assignment_and_records_review(self):
        self.reserve()
        self.event("transferring")
        self.browser_answer()
        self.service.assign_lead.side_effect = RuntimeError("private exception")
        self.assertTrue(self.event("transferred"))
        self.frappe.db.savepoint.assert_called_once_with("aif_ownership")
        self.frappe.db.rollback.assert_called_once_with(save_point="aif_ownership")
        res = self.docs["AI Agent Reservation", "RES"]
        self.assertEqual(res.status, "Transferred")
        self.assertEqual(res.ownership_status, "Review needed")
        self.assertNotIn("private exception", res.ownership_note)
        self.core.audit.assert_called_once()

    def synced_leg(self):
        self.reserve()
        self.event("transferring")
        uuid = "75fce721-3938-49ee-9ca9-6d622df26216"
        self.assertTrue(self.agents.bind_provider(self.funnel, self.attempt, uuid))
        _, log = self.lock_call(self.attempt.call_log)
        cdr = dict(uuid=uuid, status="completed", caller_id_number=log.did_number,
                   destination_number=log.agent_number, start_time=self.time.isoformat(),
                   answer_time=(self.time+timedelta(seconds=3)).isoformat(),
                   end_time=(self.time+timedelta(minutes=2)).isoformat())
        self.time += timedelta(minutes=2)
        return log, cdr

    def test_verified_provider_answer_before_ack_is_sufficient_without_sdk(self):
        log, cdr = self.synced_leg()
        log.update(cdr_sync_status="Synced", cdr_json=json.dumps({"matched_cdr": cdr}),
                   status="Completed", end_time=self.time)
        self.users[log.user].current_call_log = None
        self.service.assign_lead.assert_not_called()
        self.assertTrue(self.event("transferred"))
        self.agents.reconcile("RES")
        self.service.assign_lead.assert_called_once()
        self.assertEqual(self.lead.lead_owner, self.attempt.agent)
        self.assertEqual(self.docs["AI Agent Reservation", "RES"].ownership_note, "Verified provider CDR")

    def test_verified_provider_answer_after_ack_without_sdk(self):
        log, cdr = self.synced_leg()
        self.assertTrue(self.event("transferred"))
        self.service.assign_lead.assert_not_called()
        log.update(cdr_sync_status="Synced", cdr_json=json.dumps({"matched_cdr": cdr}),
                   status="Completed", end_time=self.time)
        self.agents.reconcile("RES")
        self.service.assign_lead.assert_called_once()
        self.assertEqual(self.lead.lead_owner, self.attempt.agent)
        self.provider.assert_not_called()

    def test_late_synced_cdr_after_authenticated_end_is_reconciled(self):
        log, cdr = self.synced_leg()
        self.assertTrue(self.event("transferred"))
        self.agents.finish_call(self.funnel, self.attempt)
        self.agents.reconcile("RES")
        res = self.docs["AI Agent Reservation", "RES"]
        self.assertEqual(res.ownership_status, "Awaiting connection")
        self.service.assign_lead.assert_not_called()
        log.update(cdr_sync_status="Synced", cdr_json=json.dumps({"matched_cdr": cdr}),
                   status="Completed", end_time=self.time)
        self.agents.reconcile("RES")
        self.agents.reconcile("RES")
        self.service.assign_lead.assert_called_once()
        self.lifecycle.finish_locked.assert_called_once()
        self.assertEqual(res.ownership_status, "Assigned")

    def test_late_transfer_ack_after_provider_release_never_reclaims_mapping(self):
        log, cdr = self.synced_leg()
        self.assertTrue(self.event("transfer_unknown"))
        self.funnel.state = "Unknown"
        log.update(cdr_sync_status="Synced", cdr_json=json.dumps({"matched_cdr": cdr}),
                   status="Completed", end_time=self.time)
        self.agents.reconcile("RES")
        res = self.docs["AI Agent Reservation", "RES"]
        self.assertEqual(res.status, "Released")
        self.service.assign_lead.assert_not_called()
        self.assertTrue(self.event("transferred"))
        self.assertEqual(res.status, "Released")
        self.assertIsNone(res.active_key)
        self.agents.reconcile("RES")
        self.service.assign_lead.assert_called_once()
        self.lifecycle.finish_locked.assert_called_once()
        self.assertEqual(self.lead.lead_owner, self.attempt.agent)

    def test_late_browser_answer_cannot_override_a_newer_agent_call(self):
        self.reserve()
        self.assertTrue(self.event("transferring"))
        self.assertTrue(self.event("transferred"))
        log = self.browser_answer()
        self.users[log.user].current_call_log = "another"
        self.agents.reconcile("RES")
        self.assertEqual(self.users[log.user].current_call_log, "another")
        self.service.assign_lead.assert_not_called()
        self.assertEqual(self.docs["AI Agent Reservation", "RES"].ownership_status, "Review needed")

    def test_unverified_or_wrong_provider_evidence_never_assigns(self):
        log, cdr = self.synced_leg()
        log.update(cdr_sync_status="Synced", status="Completed", end_time=self.time)
        ctx = self.lifecycle.context(log)
        res = self.docs["AI Agent Reservation", "RES"]
        for change in [{"destination_number": "sip:other@pbx.test"}, {"uuid": "original-dialog"},
                       {"caller_id_number": self.attempt.number}, {"status": "failed"},
                       {"answer_time": None}, {"answer_time": cdr["end_time"]}]:
            with self.subTest(fields=change):
                log.cdr_json = json.dumps({"matched_cdr": dict(cdr, **change)})
                self.assertIsNone(self.agents._provider_answer(self.attempt, res, log, ctx))
        self.assertTrue(self.event("transferred"))
        self.agents.reconcile("RES")
        self.service.assign_lead.assert_not_called()

    def test_expired_unused_reservation_recovers_once(self):
        self.reserve()
        self.time += timedelta(minutes=2)
        self.agents.reconcile("RES")
        self.agents.reconcile("RES")
        self.lifecycle.finish_locked.assert_called_once()
        self.assertIsNone(self.docs["AI Agent Reservation", "RES"].active_key)

    def test_provider_binding_never_promotes_an_unrelated_id(self):
        self.reserve()
        self.assertTrue(self.event("transferring"))
        bind = lambda value: self.agents.bind_provider(self.funnel, self.attempt, value)
        self.assertFalse(bind(self.attempt.call_id))
        self.attempt.sip_id = "51d15131-7713-4715-827e-611efe9c954e"
        self.assertFalse(bind(self.attempt.sip_id))
        uuid = "52c18afe-d876-4195-a414-68ea34d59023"
        self.assertTrue(bind(uuid))
        self.assertTrue(bind(uuid))
        self.assertFalse(bind("c99764ef-e294-4dec-bfc7-47d1a59efdfa"))
        self.assertEqual(self.attempt.provider_uuid, uuid)
        _, log = self.lock_call(self.attempt.call_log)
        self.assertEqual(log.call_uuid, uuid)
        self.lifecycle.enqueue_reconcile.assert_called_once_with(log.name)

    def test_missing_refer_result_parks_without_periodic_provider_polling(self):
        self.reserve()
        self.assertTrue(self.event("transferring"))
        self.time += timedelta(minutes=3)
        self.agents.reconcile("RES")
        self.agents.reconcile("RES")
        row = self.docs["AI Agent Reservation", "RES"]
        self.assertEqual(row.status, "Unknown")
        self.assertIsNone(row.expires_at)
        self.assertEqual(row.active_key, "agent-b")
        self.core.complete.assert_called_once_with(self.funnel, self.attempt, "unknown")
        self.lifecycle.enqueue_reconcile.assert_not_called()
        self.lifecycle.finish_locked.assert_not_called()
        _, log = self.lock_call(self.attempt.call_log)
        # A native terminal status by itself cannot establish a browser-leg match.
        log.status = "Completed"
        self.agents.reconcile("RES")
        self.assertEqual(row.active_key, "agent-b")
        log.call_uuid = self.attempt.provider_uuid = "52c18afe-d876-4195-a414-68ea34d59023"
        self.agents.reconcile("RES")
        self.assertIsNone(row.active_key)
        self.assertEqual(self.attempt.transfer_status, "Unknown")
        self.core.human_outcome.assert_not_called()

    def ended_browser(self):
        self.reserve()
        self.assertTrue(self.event("transferring"))
        started = self.time
        self.time += timedelta(seconds=4)
        self.browser_answer()
        self.assertTrue(self.event("transferred"))
        self.funnel.state = "Transferred"
        _, log = self.lock_call(self.attempt.call_log)
        self.time += timedelta(minutes=2)
        log.recording_call_uuid = "52c18afe-d876-4195-a414-68ea34d59023"
        data = json.loads(log.request_json)
        data.update(browser_session_answered=True, browser_terminal_event="onCallTerminated",
                    browser_terminal_at=self.time.isoformat())
        log.update(request_json=json.dumps(data), call_status="browser-ended-pending-provider")
        self.cdr = dict(uuid=log.recording_call_uuid, status="completed", caller_id_number=log.did_number,
                        destination_number=log.agent_number, start_time=started.isoformat(),
                        answer_time=log.answer_time, end_time=self.time.isoformat())
        self.time += timedelta(seconds=31)
        self.provider.return_value.retrieve_cdr.return_value = {"data": self.cdr}
        return log

    def test_exact_final_browser_cdr_can_release_and_accept_disposition(self):
        log = self.ended_browser()
        self.cdr["recording_url"] = "unused"
        log.update(disposition_by=log.user, disposition_at=self.time, disposition="Follow up")

        def get_record(uuid):
            self.frappe.db.commit.assert_called_once()
            self.assertEqual(self.docs["AI Agent Reservation", "RES"].release_reason, self.agents.END_UNVERIFIED)
            return {"data": self.cdr}

        self.provider.return_value.retrieve_cdr.side_effect = get_record
        self.agents.check_browser_end("RES")
        self.agents.check_browser_end("RES")
        self.provider.return_value.retrieve_cdr.assert_called_once_with(log.recording_call_uuid)
        self.provider.return_value.search_cdrs.assert_not_called()
        self.lifecycle.enqueue_reconcile.assert_not_called()
        self.assertEqual(self.attempt.provider_uuid, log.recording_call_uuid)
        self.assertEqual(log.call_uuid, self.attempt.provider_uuid)
        self.assertEqual(log.duration, 120)
        self.assertNotIn("recording_url", log.cdr_json)
        self.assertIsNone(self.users["agent-b"].current_call_log)
        self.core.audit.assert_called_once()
        self.agents.reconcile("RES")
        self.core.human_outcome.assert_called_once_with("F", "A", "agent-b", "Follow up", callback_at=None)

    def test_unrelated_or_incomplete_cdr_is_never_promoted(self):
        self.ended_browser()
        candidate = self.agents._browser_candidate(
            *self.agents._lock_chain("RES"), self.config, self.vsc.get_settings())
        self.assertIsNotNone(candidate)
        for fields in [
            {"uuid": "a7355d9f-752d-405d-be48-8f2e822f19fb", "b_leg_uuid": self.cdr["uuid"]},
            {"caller_id_number": self.attempt.number}, {"destination_number": "sip:agent-a@pbx.test"},
            {"from": self.attempt.number}, {"to": "sip:agent-b@unrelated.test"},
            {"destination_number": "sip:agent-b@other.test"}, {"status": "connected"},
            {"status": "failed"}, {"call_status": "in-progress"}, {"answer_time": None},
            {"answer_time": self.cdr["end_time"]},
            {"start_time": (self.time - timedelta(days=1)).isoformat()}, {"end_time": self.time.isoformat()},
        ]:
            with self.subTest(fields=fields):
                self.assertIsNone(self.agents._verified_cdr(candidate, {"data": dict(self.cdr, **fields)}))
        self.assertIsNone(self.agents._verified_cdr(candidate, {"data": [self.cdr, self.cdr]}))
        self.cdr["destination_number"] = self.attempt.number
        self.agents.check_browser_end("RES")
        self.agents.reconcile("RES")
        self.agents.check_browser_end("RES")
        self.provider.return_value.retrieve_cdr.assert_called_once()
        self.assertIsNone(self.attempt.provider_uuid)
        self.assertEqual(self.users["agent-b"].current_call_log, self.attempt.call_log)
        self.lifecycle.finish_locked.assert_not_called()

    def test_provider_result_discarded_if_another_mapping_takes_over(self):
        log = self.ended_browser()

        def takeover(uuid):
            self.users["agent-b"].current_call_log = "newer"
            return self.cdr

        self.provider.return_value.retrieve_cdr.side_effect = takeover
        self.agents.check_browser_end("RES")
        self.provider.return_value.retrieve_cdr.assert_called_once()
        self.lifecycle.finish_locked.assert_not_called()
        self.assertIsNone(log.call_uuid)
        self.assertEqual(self.users["agent-b"].current_call_log, "newer")

    def test_disabled_or_unverified_identity_suppresses_lookup(self):
        log = self.ended_browser()
        res = self.docs["AI Agent Reservation", "RES"]
        for row, key, value in [(self.config, "paused", 1), (self.config, "shadow_mode", 1),
                                (self.config, "browser_transfer_enabled", 0), (self.funnel, "current_attempt", "new"),
                                (self.attempt, "transfer_status", "Unknown"), (log, "recording_call_uuid", "sdk"),
                                (log, "did_number", self.attempt.number), (log, "request_json", "{}")]:
            with self.subTest(key=key):
                original = row.get(key)
                row[key] = value
                res.release_reason = None
                self.agents.check_browser_end("RES")
                row[key] = original
        self.provider.assert_not_called()
        self.lifecycle.finish_locked.assert_not_called()

    def test_shared_cooldown_and_transport_failures_stay_pending_without_retries(self):
        self.ended_browser()
        self.recovery.attempt.side_effect = lambda *args, **kwargs: nullcontext(False)
        self.agents.check_browser_end("RES")
        self.provider.assert_not_called()
        self.docs["AI Agent Reservation", "RES"].release_reason = None
        self.recovery.attempt.side_effect = lambda *args, **kwargs: nullcontext(True)
        self.provider.return_value.retrieve_cdr.side_effect = TimeoutError()
        self.agents.check_browser_end("RES")
        self.agents.check_browser_end("RES")
        self.provider.return_value.retrieve_cdr.assert_called_once()
        self.lifecycle.finish_locked.assert_not_called()

    def test_sweep_only_enqueues_native_end_check_after_commit(self):
        self.frappe.db.sql.side_effect = [[], ["RES"]]
        self.agents.sweep()
        self.provider.assert_not_called()
        self.frappe.enqueue.assert_not_called()
        self.frappe.db.after_commit.add.call_args.args[0]()
        self.frappe.enqueue.assert_called_once_with(
            "ai_lead_funnel.agents.check_browser_end", reservation="RES", queue="default",
            job_id="aif-agent-check_browser_end-RES", deduplicate=True)

    def test_manager_cannot_release_a_healthy_browser_or_reverse_a_transfer(self):
        self.reserve()
        self.event("transferring")
        self.event("transferred")
        self.lifecycle.healthy_browser_call.return_value = True
        with self.assertRaises(PermissionError):
            self.agents.verify_ended(self.funnel, self.attempt, "human_completed")
        self.lifecycle.healthy_browser_call.return_value = False
        with self.assertRaises(PermissionError):
            self.agents.verify_ended(self.funnel, self.attempt, "transfer_failed")
        self.lifecycle.finish_locked.assert_not_called()
        self.agents.verify_ended(self.funnel, self.attempt, "human_completed")
        self.lifecycle.finish_locked.assert_called_once()

    def test_manager_can_resolve_unknown_without_affecting_a_newer_reservation(self):
        self.reserve()
        self.event("transferring")
        self.event("transfer_unknown")
        self.lifecycle.healthy_browser_call.return_value = False
        self.users["agent-b"].current_call_log = "newer"
        self.agents.verify_ended(self.funnel, self.attempt, "transfer_failed")
        self.assertEqual(self.attempt.transfer_status, "Failed")
        self.assertEqual(self.users["agent-b"].current_call_log, "newer")

    def test_previous_vobiz_locks_non_blocking_before_legacy_signature(self):
        legacy = Mock(spec=["lock_mapping"])
        self.frappe.get_all.return_value = ["M-agent-a"]
        self.frappe.db.get_value.side_effect = [None, "M-agent-a"]
        self.assertIsNone(self.agents._try_lock_mapping(legacy, "agent-a"))
        legacy.lock_mapping.assert_not_called()
        self.agents._try_lock_mapping(legacy, "agent-a")
        self.frappe.db.get_value.assert_called_with(
            "Vobiz User Mapping", "M-agent-a", "name", for_update=True, skip_locked=True)
        legacy.lock_mapping.assert_called_once_with("agent-a")
