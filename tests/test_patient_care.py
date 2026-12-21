"""Offline signed DGX calls against the actual care gateway. All records are synthetic."""
from contextlib import nullcontext
from copy import deepcopy
from datetime import date, datetime, time, timedelta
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

    def as_dict(self):
        return self


class CareTest(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 17, 12)
        self.config = Row(company="D", care_company="ERP", enabled=1, paused=0, care_enabled=1,
                          business_did="+15550100000", care_service_user="svc", care_reviewer="reviewer",
                          care_trunk="laboratory", care_hours="Weekdays", care_playback_enabled=1,
                          care_repeat_enabled=1, shared_secret=True, get_password=lambda *a, **k: "fixture",
                          inbound_pipeline="test", browser_transfer_enabled=0, reservation_seconds=30,
                          ring_seconds=15)
        self.route = dict(company="D", call_id="call", sip_id="sip", room="room", trunk="laboratory",
                          did=self.config.business_did, number="+15550101111")
        self.counter = 0
        self.docs = {}
        self.add("Medical Department", "Kidney")
        self.patient = self.add("Patient", "P", status="Active", patient_name="Test Patient",
                                sr_medical_department="Kidney", mobile=self.route["number"],
                                vobiz_mobile_last10="5550101111")
        self.source = self.add("Patient Encounter", "E", company="ERP", patient="P", docstatus=0,
                               encounter_date=date(2026, 12, 16), encounter_time=time(9),
                               modified=self.now, sr_encounter_status="PRX Ready", sr_pe_instruction="Example",
                               appointment="prior", sr_pe_paid_amount=200, sr_pe_order_items=[{"item": "prior"}])
        self.versions = [Row(owner="doctor", data=json.dumps(
            {"changed": [["sr_encounter_status", "PRX Requested", "PRX Ready"]]}))]
        self.frappe, self.safety = Mock(), Mock()
        self.frappe.session = Row(user="Guest")
        self.frappe.flags = Row()
        self.frappe._dict = Row
        self.frappe.set_user.side_effect = lambda user: setattr(self.frappe.session, "user", user)
        self.frappe.get_single.return_value = self.config
        self.frappe.get_doc.side_effect = self.get_doc
        self.frappe.get_all.side_effect = self.get_all
        self.frappe.get_roles.side_effect = lambda u: ["Physician"] if u in ("doctor", "reviewer") else []
        self.frappe.get_meta.return_value.has_field.side_effect = lambda f: f != "company"
        self.frappe.has_permission.return_value = True
        self.frappe.db.get_value.side_effect = self.get_value
        self.frappe.db.set_value.side_effect = lambda dt, name, fields: self.docs[dt, name].update(fields)
        self.frappe.db.exists.side_effect = lambda dt, key: dt == "DocType" or (dt, str(key)) in self.docs
        self.frappe.db.sql.side_effect = self.sql
        self.frappe.db.rollback.side_effect = self.rollback
        self.frappe.cache.lock.side_effect = lambda *a, **kw: nullcontext()
        self.frappe.utils = Row(now_datetime=lambda: self.now, now=lambda: self.now.isoformat(),
                                get_datetime=lambda value: value, getdate=lambda value: value,
                                get_time=lambda value: value, cint=lambda value: int(value or 0))
        self.frappe.PermissionError = PermissionError
        self.frappe.DoesNotExistError = LookupError
        self.frappe.throw.side_effect = PermissionError
        self.frappe.whitelist.side_effect = lambda **kwargs: lambda fn: fn
        self.safety.get_blocked_reason.return_value = ""
        self.safety.get_working_hours_block_reason.return_value = ""
        self.lifecycle, self.vsc = Mock(), Mock()
        self.agent = Row(name="browser", user="agent", enabled=1, accept_calls=1, pipeline="Kidney",
                         queue_source="Patient", browser_softphone_enabled=1, browser_softphone_username="agent",
                         availability_status="Available")
        self.lifecycle.TERMINAL = {"Cancelled", "Completed", "Failed"}
        self.lifecycle.MappingLockBusy = BlockingIOError
        self.lifecycle.assert_available = Mock()
        self.lifecycle.lock_mapping.return_value = self.agent
        self.lifecycle.lock_call.side_effect = lambda name: (self.agent, self.docs["Vobiz Call Log", name])
        self.lifecycle.context.side_effect = lambda log: json.loads(log.request_json)
        self.lifecycle.has_browser_terminal_event.side_effect = lambda log: bool(self.lifecycle.context(log).get("browser_terminal_event"))
        self.lifecycle.finish_locked.side_effect = self.finish
        self.vsc.get_settings.return_value = Row(enable_cdr_sync=True)
        self.vsc.CALL_DEVICE_BROWSER_SOFTPHONE = self.vsc.get_call_device.return_value = "Browser Softphone"
        self.vsc.get_profile_endpoint_uri.return_value = "sip:agent@pbx.test"
        self.vsc.get_browser_softphone_registrar.return_value = "pbx.test"
        modules = {
            "frappe": self.frappe, "frappe.utils": self.frappe.utils,
            "vobiz_click_to_call.services.safety": self.safety,
            "vobiz_click_to_call.services.numbers": Row(normalize_phone_number=lambda n: n),
            "vobiz_click_to_call.api.inbound": Row(patient_route_mappings=lambda p: [self.agent]),
            "vobiz_click_to_call.api.call": Row(mark_mapping_busy=self.busy),
            "vobiz_click_to_call.api.console": Row(is_agent_console_online=lambda u: True),
            "vobiz_click_to_call.services.patient_routing": Row(patient_matches_mapping=lambda p, m: True),
            "vobiz_click_to_call.services.queue_sources": Row(queue_includes=lambda queue, target: queue == target),
            "vobiz_system_call.api": Row(lifecycle=self.lifecycle, settings=self.vsc),
            "vobiz_system_call.api.settings": self.vsc,
        }
        context = patch.dict(sys.modules, modules)
        context.start()
        self.addCleanup(context.stop)
        for name in ("care_identity", "core", "agents", "care_transfer", "care_clinical",
                     "care_actions", "care", "api", "vobiz_transfer"):
            key = "ai_lead_funnel." + name
            spec = spec_from_file_location(key, Path(ai_lead_funnel.__file__).with_name(name + ".py"))
            module = module_from_spec(spec)
            sys.modules[key] = module
            spec.loader.exec_module(module)
            setattr(self, name, module)
            context = patch.object(ai_lead_funnel, name, module, create=True)
            context.start()
            self.addCleanup(context.stop)
        for section, table, practitioner in self.care_clinical.SECTIONS:
            self.source[table] = [Row(drug_code=section, drug_name=section, dosage_form="Form",
                strength=1, strength_uom="Unit", dosage="Dose", period="Period",
                medication_request="old", sr_drug_instruction="Instruction", comment="Note")]
            self.source[practitioner] = "reviewer"

    def add(self, dt, name, **values):
        self.docs[dt, name] = row = Row(doctype=dt, name=name, creation=self.now, **values)
        return row

    def busy(self, name, log):
        self.agent.update(current_call_log=log, availability_status="Busy", accept_calls=0)

    def finish(self, mapping, log, event, status):
        if mapping.current_call_log == log.name:
            mapping.update(current_call_log=None, availability_status="Available", accept_calls=1)
        log.status = status

    def sql(self, query, params=None, **kwargs):
        if "information_schema.STATISTICS" in query:
            return list(self.care_identity.INDEXES)
        if "tabPatient Encounter" in query:
            return [self.source]
        raise AssertionError(query)

    def rollback(self):
        self.docs = self.prior
        self.source = self.docs["Patient Encounter", "E"]
        self.patient = self.docs["Patient", "P"]

    def get_doc(self, dt, name=None, **kwargs):
        if not isinstance(dt, dict):
            return self.docs[dt, name]
        row = Row(dt)

        def insert(**options):
            if row.doctype == "Patient Encounter" and getattr(self, "corrupt", False):
                row.drug_prescription[0]["dosage"] = "Mutated by hook"
            if row.doctype == "ToDo" and getattr(self, "deny_task", False):
                raise PermissionError()
            row.name = options.get("set_name") or "doc-" + str(len(self.docs))
            row.creation = self.now
            row.pop("insert")
            self.docs[row.doctype, row.name] = row
            return row
        row.insert = insert
        return row

    def get_all(self, dt, filters=None, pluck=None, **kwargs):
        if dt == "Version":
            return self.versions
        if dt == "Vobiz User Mapping":
            return [self.agent[pluck] if pluck else self.agent]
        rows = [r for (key, _), r in self.docs.items() if key == dt]
        for key, value in (filters or {}).items():
            if not isinstance(value, list):
                rows = [r for r in rows if r.get(key) == value]
            elif value[0] == "in":
                rows = [r for r in rows if r.get(key) in value[1]]
            elif value[0] == "is":
                rows = [r for r in rows if r.get(key)]
            elif value[0] == "<=":
                rows = [r for r in rows if r.get(key) and r[key] <= value[1]]
        return [r[pluck] for r in rows] if pluck else rows

    def get_value(self, dt, key, field="name", **kwargs):
        if dt == "User":
            return True
        if isinstance(key, dict):
            row = next(iter(self.get_all(dt, key)), None)
        else:
            row = self.docs.get((dt, key))
        return (row if isinstance(field, list) else row.get(field)) if row else None

    def event(self, action, **extra):
        self.counter += 1
        payload = dict(self.route, type="care_" + action, event_id=str(self.counter))
        if action != "route":
            payload.update(care_id=self.care_id, session="session")
        payload.update(extra)
        raw = json.dumps(payload).encode()
        timestamp = str(int(self.api.time.time()))
        self.frappe.request.get_data.return_value = raw
        self.frappe.request.headers = {
            "X-Funnel-Timestamp": timestamp, "X-Funnel-Signature": policy.signature(self.config.get_password("shared_secret"), timestamp, raw),
        }
        self.prior = {key: Row(deepcopy(dict(value))) for key, value in self.docs.items()}
        response = self.api.event()
        self.assertEqual(self.frappe.session.user, "Guest")
        return response

    def begin(self, reason=None, audience="existing_patient"):
        result = self.event("route")
        self.assertEqual(result.get("audience"), audience, result)
        self.care_id = result["care_id"]
        self.assertEqual(self.event("start"), {"status": "ok"})
        if reason:
            return self.event("reserve", reason=reason, refer_enabled=bool(self.config.browser_transfer_enabled))

    def preview(self, **extra):
        plan = self.event("plan")
        self.assertEqual(plan["count"], 3)
        args = dict(reason="repeat", customer_name="Test Patient", customer_address="Test Lane",
                    source_hash=plan["source_hash"])
        args.update(extra)
        return self.event("preview", **args)

    def confirm(self, preview, **extra):
        args = dict(confirmation_id="confirmation", confirmed=True, preview_id=preview["preview_id"])
        args.update(extra)
        return self.event("confirm", **args)

    def direct_site(self):
        self.frappe.local.site = "example.test"
        self.config.update(delivery_mode="Inbound transfers only", browser_transfer_enabled=1,
                           inbound_pipeline=None, care_enabled=0, care_service_user=None, care_reviewer=None,
                           care_company=None, care_hours=None, care_playback_enabled=0, care_repeat_enabled=0,
                           pilot_only=1, pilot_numbers=self.route["number"], shadow_mode=0)
        self.frappe.has_permission.side_effect = lambda dt, ptype, doc, user: (
            dt == "Patient" and ptype == "read" and user == self.agent.user)
        self.docs.pop(("Patient Encounter", "E"))
        self.allowed = [policy.fingerprint("sip:agent@pbx.test")]

    def direct_reserve(self):
        return self.event("reserve", reason="person", refer_enabled=True, allowed_endpoint_hashes=self.allowed)

    def test_transfer_readiness_needs_no_clinical_user_sales_pool_or_dial_authorization(self):
        self.direct_site()
        self.config.update(shared_secret="s" * 36, max_attempts=5, activated_at=self.now,
                           has_value_changed=lambda field: False)
        self.frappe.utils.get_system_timezone = Mock(side_effect=AssertionError("outbound schedule"))
        spec = spec_from_file_location("ai_lead_funnel.install", Path(ai_lead_funnel.__file__).with_name("install.py"))
        install = module_from_spec(spec)
        spec.loader.exec_module(install)
        with patch.object(install, "delivery_checks", side_effect=AssertionError("outbound check")), \
                patch.object(install, "assignment_checks", side_effect=AssertionError("sales assignment")):
            self.assertEqual(install.check(self.config), [])
            install.validate_settings(self.config)
            self.assertFalse(self.frappe.has_permission.called)
            for field, value in (("care_trunk", None), ("company", ""), ("business_did", "invalid"),
                                 ("shared_secret", ""), ("pilot_numbers", ""), ("browser_transfer_enabled", 0)):
                with self.subTest(field=field), patch.dict(self.config, {field: value}):
                    self.assertTrue(install.check(self.config))
        self.assertFalse(self.frappe.get_roles.called)

    def vobiz_site(self):
        self.direct_site()
        self.config.inbound_transfer_method = "Vobiz Transfer API"
        self.config.get_password = lambda *a, **k: "fixture-" * 5
        self.route["sip_id"] = "12345678-1234-4321-9234-123456789001"
        self.vsc.get_settings.return_value.webhook_base_url = "https://erp.example.test"
        endpoint = "sip:agent@registrar.vobiz.ai"
        self.vsc.get_browser_softphone_registrar.return_value = "registrar.vobiz.ai"
        self.vsc.get_profile_endpoint_uri.return_value = endpoint
        self.allowed = [policy.fingerprint(endpoint)]
        self.begin()
        return dict(reason="person", refer_enabled=True, allowed_endpoint_hashes=self.allowed,
                    transfer_method="vobiz_api")

    def test_signed_care_api_cannot_default_to_refer_or_claim_unverified_call(self):
        args = self.vobiz_site()
        self.assertEqual(self.direct_reserve().get("reason"), "method_mismatch")
        client = self.vobiz_transfer.client
        with patch.object(client, "resolve_inbound", side_effect=client.Unavailable("bridge_unresolved")):
            self.assertEqual(self.event("reserve", **args),
                             {"status": "unavailable", "reason": "bridge_unresolved"})
        self.assertEqual(self.agent.availability_status, "Available")
        self.assertFalse(self.agent.current_call_log)

    def test_signed_care_browser_handoff_single_dispatch_no_early_answer(self):
        args = self.vobiz_site()
        client = self.vobiz_transfer.client
        caller = "12345678-1234-4321-9234-123456789002"
        with patch.object(client, "resolve_inbound", return_value=caller), patch.object(
                client, "confirm_inbound") as confirm, patch.object(
                client, "transfer_caller", return_value=("transferred", "api_accepted")) as post:
            reserved = self.event("reserve", **args)
            self.assertEqual(reserved.get("transfer_method"), "vobiz_api", reserved)
            self.assertEqual(self.agent.availability_status, "Busy")
            hold = dict(reservation_id=reserved["reservation_id"], transfer_method="vobiz_api")
            self.assertEqual(self.event("vobiz_execute", **hold)["status"], "blocked")
            self.assertEqual(self.event("transferring", **hold, authorization="automatic")["status"], "ok")
            self.assertEqual(self.event("vobiz_execute", **hold, session="another")["status"], "blocked")
            self.assertEqual(self.event("vobiz_execute", **hold, did="+15550109999")["status"], "blocked")
            post.assert_not_called()
            self.assertEqual(self.event("vobiz_execute", **hold),
                             {"status": "transferred", "reason": "api_accepted"})
            self.assertNotEqual(self.event("vobiz_execute", **hold)["status"], "transferred")
            confirm.assert_called_once_with(caller, self.route["number"], self.route["did"], self.route["sip_id"])
            post.assert_called_once()
            self.assertIn("leg=caller", post.call_args.args[1])
            self.assertIn("leg=ai", post.call_args.args[2])
            self.assertNotIn("fixture", str(post.call_args))
            log = self.docs["Vobiz Call Log", self.agent.current_call_log]
            self.assertFalse(log.call_uuid)
            self.assertFalse(log.answer_time)
            self.assertEqual(self.event("transferred", reservation_id=reserved["reservation_id"])["status"], "ok")
            session = self.docs["AI Care Session", self.care_id]
            self.assertEqual(session.state, "Awaiting answer")
            data = json.loads(log.request_json)
            data.update(browser_session_answered=True)
            log.update(request_json=json.dumps(data), call_status="browser-audio-connected", modified=self.now)
            self.care_transfer._check_answer(session)
            self.assertEqual(session.state, "Transferred")

    def test_signed_automatic_transfer_reuses_the_live_reservation_without_spoken_confirmation(self):
        self.direct_site()
        self.begin()
        args = dict(reservation_id=self.direct_reserve()["reservation_id"], authorization="automatic")
        self.assertEqual(self.event("transferring", **args), {"status": "ok"})
        session = self.docs["AI Care Session", self.care_id]
        log = self.docs["Vobiz Call Log", session.call_log]
        self.assertEqual(session.state, "Transferring")
        self.assertEqual(json.loads(log.request_json)["ai_funnel_transfer_authorization"], "automatic")
        self.assertEqual(self.event("transferring", event_id=str(self.counter), **args), {"status": "blocked"})
        self.assertEqual(self.event("transferred", reservation_id=args["reservation_id"]), {"status": "ok"})
        self.assertEqual(session.state, "Awaiting answer")
        self.assertFalse(log.answer_time)

    def test_automatic_handoff_is_exclusive_and_never_authorizes_clinical_writes(self):
        self.config.browser_transfer_enabled = 1
        args = dict(reservation_id=self.begin("person")["reservation_id"])
        for extra in (dict(authorization="automatic", confirmed=True),
                      dict(authorization="automatic", confirmed=False),
                      dict(authorization=None, confirmed=True), dict(authorization="manual"),
                      dict(authorization=True), dict(authorization="automatic", session="foreign")):
            with self.subTest(extra=extra):
                self.assertEqual(self.event("transferring", **args, **extra), {"status": "blocked"})
        for action in ("opt_out", "confirm", "preview", "task", "decline"):
            self.assertEqual(self.event(action, authorization="automatic"), {"status": "blocked"})
        self.assertEqual(self.event("transferring", confirmed=True, **args), {"status": "ok"})
        log = self.docs["Vobiz Call Log", self.agent.current_call_log]
        self.assertEqual(json.loads(log.request_json)["ai_funnel_transfer_authorization"], "spoken")

    def test_automatic_handoff_still_checks_reservation_ownership_and_availability(self):
        self.direct_site()
        self.begin()
        reservation = self.direct_reserve()
        self.assertEqual(self.event("transferring", authorization="automatic",
                                    reservation_id="wrong"), {"status": "blocked"})
        self.agent.pipeline = "Other"
        self.assertEqual(self.event("transferring", authorization="automatic",
                                    reservation_id=reservation["reservation_id"]), {"status": "unavailable"})
        self.assertFalse(self.agent.current_call_log)

    def test_automatic_handoff_rejects_tampered_signature(self):
        self.direct_site()
        self.begin()
        reservation = self.direct_reserve()
        self.assertEqual(self.event("transferring", reservation_id=reservation["reservation_id"]),
                         {"status": "blocked"})
        body = json.loads(self.frappe.request.get_data.return_value)
        self.frappe.request.get_data.return_value = json.dumps({**body, "authorization": "automatic"}).encode()
        with self.assertRaises(PermissionError):
            self.api.event()
        self.assertEqual(self.docs["AI Care Session", self.care_id].state, "Reserved")

    def test_dedicated_site_uses_only_the_receiving_patient_agent(self):
        self.direct_site()
        self.begin()
        # Inactive clinical settings from a previous mode cannot affect routing.
        self.config.update(care_service_user=self.agent.user, care_reviewer="old", care_company="old")
        session = self.docs["AI Care Session", self.care_id]
        self.assertIsNone(session.reviewer)
        self.assertIsNone(session.care_company)
        self.assertEqual(self.event("reserve", reason="person", refer_enabled=True)["status"], "unavailable")
        reserved = self.direct_reserve()
        self.assertEqual(reserved["status"], "reserved")
        self.assertEqual(reserved["pipeline"], self.patient.sr_medical_department)
        args = dict(reservation_id=reserved["reservation_id"])
        self.assertEqual(self.event("transferring", **args)["status"], "blocked")
        self.assertEqual(self.event("transferring", confirmed=True, **args)["status"], "ok")
        self.assertEqual(self.event("transferred", **args)["status"], "ok")
        self.assertEqual(session.state, "Awaiting answer")
        self.assertEqual(self.event("end", reason="transferred")["status"], "ok")
        log = self.docs["Vobiz Call Log", self.agent.current_call_log]
        context = json.loads(log.request_json)
        context["browser_session_answered"] = True
        log.update(request_json=json.dumps(context), call_status="browser-audio-connected",
                   modified=self.now + timedelta(seconds=2))
        self.now += timedelta(seconds=40)
        self.care_transfer.sweep()
        self.assertEqual(session.state, "Transferred")
        self.assertTrue(self.frappe.has_permission.called)
        self.assertEqual({c.args[0] for c in self.frappe.has_permission.call_args_list}, {"Patient"})
        self.frappe.set_user.assert_not_called()
        self.frappe.get_roles.assert_not_called()
        self.assertFalse(self.get_all("CRM Lead"))
        self.frappe.db.rollback.assert_not_called()

    def test_site_transfer_never_grants_patient_tools_or_access_after_a_mode_change(self):
        self.direct_site()
        self.config.update(care_enabled=1, care_playback_enabled=1, care_repeat_enabled=1,
                           care_company="ERP", care_service_user="svc", care_reviewer="reviewer")
        self.begin()
        self.frappe.has_permission.return_value = False
        self.frappe.has_permission.side_effect = None
        self.assertEqual(self.direct_reserve()["status"], "unavailable")
        for action in ("prescription", "plan", "task", "shipping", "preview", "confirm"):
            self.assertEqual(self.event(action), {"status": "blocked"})
        self.assertFalse(self.get_all("Issue") or self.get_all("Patient Encounter"))
        self.frappe.has_permission.return_value = True
        self.config.delivery_mode = "Calling Flow"
        self.assertEqual(self.event("route"), {"status": "blocked"})
        self.assertEqual(self.event("prescription"), {"status": "blocked"})
        self.frappe.db.rollback.assert_not_called()

    def test_inbound_site_rejects_wrong_route_or_identity_and_respects_pause(self):
        self.direct_site()
        with self.assertRaises(PermissionError):
            self.event("route", company="wrong")
        for change in (dict(trunk="other"), dict(did="+15550101234"), dict(number="+15550101113")):
            self.assertEqual(self.event("route", **change), {"status": "blocked"})
        for field in ("paused", "shadow_mode"):
            self.config[field] = 1
            self.assertEqual(self.event("route"), {"status": "blocked"})
            self.config[field] = 0
        self.config.pilot_only = 0
        self.assertEqual(self.event("route", number="+15550101113"), {"status": "blocked"})
        self.config.inbound_pipeline = "Sales"
        self.assertEqual(self.event("route", number="+15550101113")["audience"], "new_enquiry")
        self.add("Patient", "shared", vobiz_mobile_last10=self.route["number"][-10:])
        self.assertEqual(self.event("route"), {"status": "blocked"})
        self.assertFalse(self.get_all("AI Care Session"))
        self.frappe.db.rollback.assert_not_called()

    def test_direct_site_rechecks_the_selected_agent_at_consent(self):
        self.direct_site()
        self.begin()
        reservation = self.direct_reserve()
        self.frappe.has_permission.side_effect = lambda *a, **kw: False
        result = self.event("transferring", reservation_id=reservation["reservation_id"], confirmed=True)
        self.assertEqual(result["status"], "unavailable")
        self.assertFalse(self.agent.current_call_log)
        self.frappe.db.rollback.assert_not_called()

    def test_only_unmatched_number_routes_to_sales(self):
        self.assertEqual(self.event("route", number="+15550102222"),
                         {"status": "ok", "audience": "new_enquiry"})
        self.assertFalse(self.care_identity.sales_allowed(self.config, self.route["number"]))
        self.config.care_enabled = 0
        self.assertFalse(self.care_identity.sales_allowed(self.config, self.route["number"]))
        self.assertTrue(self.care_identity.sales_allowed(self.config, "+15550102222"))
        self.assertEqual(self.event("route")["status"], "blocked")

    def test_signed_sales_only_route_does_not_need_clinical_access(self):
        self.config.update(care_enabled=0, care_reviewer=None, care_service_user=None,
                           pipelines="Clinic", care_trunk=None, phone_routes=[
                               Row(direction="Inbound", did=self.route["did"], trunk=self.route["trunk"],
                                   pipeline="Clinic")])
        self.assertEqual(self.event("route")["status"], "blocked")
        self.assertEqual(self.event("route", number="+15550102222", trunk="other")["status"], "blocked")
        self.assertEqual(self.event("route", number="+15550102222"),
                         {"status": "ok", "audience": "new_enquiry"})
        self.assertFalse(self.get_all("AI Care Session"))
        self.frappe.set_user.assert_not_called()

    def test_crm_only_site_and_failed_patient_lookup(self):
        self.config.care_enabled = 0
        self.frappe.db.exists.side_effect = lambda dt, key: False
        self.assertTrue(self.care_identity.sales_allowed(self.config, "+15550102222"))
        self.config.care_enabled = 1
        self.assertFalse(self.care_identity.sales_allowed(self.config, "+15550102222"))
        self.assertTrue(any("before enabling care" in err for err in self.care.readiness(self.config)))
        self.config.care_enabled = 0
        self.frappe.db.exists.side_effect = RuntimeError()
        self.assertFalse(self.care_identity.sales_allowed(self.config, "+15550102222"))

    def test_verified_patient_receives_only_the_department_routing_contract(self):
        result = self.event("route")
        self.assertEqual(result, dict(status="ok", audience="existing_patient", care_id=result["care_id"],
                                      customer_type="existing_patient", sr_medical_department="Kidney"))
        self.assertEqual(result, self.event("route"))
        self.assertNotIn("Kidney", str(self.get_all("AI Funnel Event")))
        self.assertLessEqual(len(self.get_all("AI Care Session")[0].binding), 140)
        for key in ("sr_medical_department", "sr_lead_pipeline", "customer_type", "patient"):
            self.assertEqual(self.event("route", **{key: "spoofed"}), {"status": "blocked"})

    def test_unverified_department_is_neutral_and_cannot_enter_sales(self):
        for i, value in enumerate((None, "", " ", "Kidney ", "Missing", "Kidney\n")):
            self.patient.sr_medical_department = value
            result = self.event("route", room=f"room-{i}", call_id=f"call-{i}", sip_id=f"sip-{i}")
            self.assertEqual(result, dict(status="ok", audience="neutral", care_id=result["care_id"]))
            self.assertFalse(self.care_identity.sales_allowed(self.config, self.route["number"]))

    def test_department_change_rejects_replay_and_releases_unconnected_agent(self):
        self.config.browser_transfer_enabled = 1
        res = self.begin("dosage")
        self.add("Medical Department", "Other")
        self.patient.sr_medical_department = "Other"
        self.assertEqual(self.event("route"), {"status": "blocked"})
        self.assertIsNone(self.agent.current_call_log)
        self.assertEqual(self.event("transferring", reservation_id=res["reservation_id"], confirmed=True),
                         {"status": "blocked"})
        self.assertEqual(self.event("prescription"), {"status": "blocked"})
        self.assertEqual(self.event("end", reason="ended"), {"status": "ok"})

    def test_permission_loss_before_greeting_blocks_session_and_routing_data(self):
        self.care_id = self.event("route")["care_id"]
        self.frappe.has_permission.side_effect = lambda dt, *a, **kw: dt != "Patient"
        self.assertEqual(self.event("start"), {"status": "blocked"})
        self.assertEqual(self.event("route"), {"status": "blocked"})

    def test_replay_and_authentication_are_bound_to_the_original_call(self):
        first = self.event("route")
        self.assertEqual(first, self.event("route"))
        self.care_id = first["care_id"]
        for key in ("room", "trunk", "did", "number", "call_id", "sip_id", "care_id"):
            self.assertEqual(self.event("start", **{key: "different"})["status"], "blocked")
        self.assertEqual(self.event("start", event_id="once")["status"], "ok")
        self.assertEqual(self.event("start", event_id="once", session="another")["status"], "blocked")
        self.assertEqual(self.event("reserve", reason="dosage", session="another")["status"], "blocked")
        self.assertEqual(self.event("plan", patient="P")["status"], "blocked")
        self.frappe.request.headers["X-Funnel-Signature"] = "0" * 64
        with self.assertRaises(PermissionError):
            self.api.event()

    def test_ambiguous_match_keeps_all_patient_records_private_but_allows_task(self):
        self.add("Patient", "P2", vobiz_phone_last10=self.patient.vobiz_mobile_last10)
        self.begin("identity", "neutral")
        self.assertEqual(self.event("prescription")["status"], "blocked")
        self.assertEqual(self.event("task", reason="identity")["status"], "ok")
        self.assertIsNone(self.get_all("Issue")[0].patient)

    def test_missing_indexes_wrong_company_and_stale_last_ten_are_neutral(self):
        self.source.company = "elsewhere"
        self.assertEqual(self.event("route")["audience"], "neutral")
        self.source.company = "ERP"
        self.patient.mobile = "+445550101111"
        self.assertEqual(self.care_identity.match(self.route["number"])[0], "neutral")
        self.frappe.db.sql.side_effect = lambda *a, **k: []
        self.assertFalse(self.care_identity.sales_allowed(self.config, "+15550102222"))

    def test_patient_changed_midcall_and_family_requests_block_clinical_actions(self):
        self.begin("family")
        self.event("reserve", reason="dosage", refer_enabled=False)
        self.assertEqual(self.event("prescription")["status"], "blocked")
        self.patient.status = "Disabled"
        self.assertEqual(self.event("reserve", reason="repeat", refer_enabled=False)["status"], "blocked")

    def test_human_first_then_approved_unsubmitted_medications_no_audit_disclosure(self):
        self.begin()
        self.assertEqual(self.event("prescription")["status"], "blocked")
        self.assertEqual(self.event("reserve", reason="dosage", refer_enabled=False)["status"], "unavailable")
        result = self.event("prescription")
        self.assertEqual([m["section"] for m in result["medicines"]], ["Ayurvedic", "Homeopathic", "Allopathic"])
        self.assertNotIn("Instruction", str(self.get_all("AI Funnel Event")))
        self.assertEqual(self.event("end", reason="ended")["status"], "ok")
        self.assertEqual(self.event("prescription")["status"], "blocked")

    def test_prior_approval_never_covers_pending_or_later_edits(self):
        self.source.sr_encounter_status = "PRX Print"
        self.versions.insert(0, Row(owner="logistics",
            data=json.dumps({"changed": [["sr_encounter_status", "PRX Ready", "PRX Print"]]})))
        self.assertTrue(self.care_clinical.approved(self.source))
        self.versions.insert(0, Row(owner="agent", data=json.dumps(
            {"row_changed": [["drug_prescription", 0, "row", [["medication_request", "", "link"]]]]})))
        self.assertTrue(self.care_clinical.approved(self.source))
        self.versions.pop(0)
        self.versions.insert(0, Row(owner="agent", data=json.dumps({"row_changed": [["drug_prescription"]]})))
        self.assertFalse(self.care_clinical.approved(self.source))
        self.versions.pop(0)
        self.versions[1].owner = "agent"
        self.assertFalse(self.care_clinical.approved(self.source))
        for state in ("Draft", "Cancelled", "PRX Hold", "PRX Requested"):
            self.source.sr_encounter_status = state
            self.assertFalse(self.care_clinical.approved(self.source))

    def test_incomplete_or_contradictory_directions_require_review(self):
        self.begin("dosage")
        row = self.source.drug_prescription[0]
        row.update(dosage_by_interval=1, interval=3, interval_uom="Hour")
        self.assertEqual(self.event("prescription")["status"], "review")
        row = self.source.drug_prescription[0]
        row.dosage = ""
        self.assertEqual(self.event("prescription")["medicines"][0]["interval"], "3")
        row.comment = "<speak>invalid</speak>"
        self.assertEqual(self.event("prescription")["status"], "review")

    def test_only_exact_repeat_after_yes_and_single_assigned_task(self):
        self.begin("repeat")
        preview = self.preview()
        self.assertEqual(self.preview()["preview_id"], preview["preview_id"])
        self.assertEqual(self.confirm(preview, confirmed=False)["status"], "review")
        self.assertEqual(self.confirm(preview)["status"], "ok")
        self.assertEqual(self.confirm(preview)["status"], "ok")
        source, draft = self.get_all("Patient Encounter")
        self.assertEqual((draft.docstatus, draft.sr_encounter_status, draft.sr_encounter_type,
                          draft.sr_encounter_place, draft.sr_encounter_source),
                         (0, "Draft", "Followup", "Online", "Vobiz"))
        self.assertEqual(self.care_clinical.digest(draft), self.care_clinical.digest(source))
        self.assertFalse(draft.appointment or draft.sr_pe_order_items or draft.sr_pe_paid_amount)
        self.assertNotIn("medication_request", draft.drug_prescription[0])
        self.assertEqual(self.get_all("ToDo")[0].reference_name, draft.name)
        self.assertEqual(self.get_all("ToDo")[0].allocated_to, "reviewer")
        self.assertEqual(self.get_all("AI Care Session")[0].review_status, "Pending")
        self.assertNotIn("Test Lane", str(self.get_all("AI Funnel Event")))
        self.assertFalse(self.get_all("CRM Lead") or self.get_all("Sales Invoice"))
        self.route.update(call_id="c2", room="r2", sip_id="s2")
        self.begin("repeat")
        self.assertEqual(self.event("plan")["status"], "review")

    def test_stale_source_wrong_name_and_modified_address_invalidate_consent(self):
        self.begin("repeat")
        preview = self.preview()
        changed = self.preview(customer_address="Corrected Lane")
        self.assertNotEqual(preview["preview_id"], changed["preview_id"])
        self.assertEqual(self.confirm(preview)["status"], "review")
        self.source.drug_prescription[0].dosage = "Changed"
        self.assertEqual(self.confirm(changed)["status"], "review")
        self.assertEqual(self.preview(customer_name="Different patient")["status"], "review")
        self.assertEqual(len(self.get_all("Patient Encounter")), 1)

    def test_repeat_and_opt_out_reject_non_boolean_consent(self):
        self.begin("repeat")
        preview = self.preview()
        for value in (None, 1, "yes", "true"):
            self.assertEqual(self.confirm(preview, confirmed=value)["status"], "review")
            self.assertEqual(self.event("opt_out", confirmed=value)["status"], "blocked")
        self.assertEqual(len(self.get_all("Patient Encounter")), 1)
        self.assertFalse(self.get_all("ToDo"))
        self.safety.block_number.assert_not_called()

    def test_expired_preview_cannot_issue_a_draft(self):
        self.begin("repeat")
        preview = self.preview()
        self.now += timedelta(seconds=61)
        self.assertEqual(self.confirm(preview)["status"], "review")
        self.assertEqual(len(self.get_all("Patient Encounter")), 1)

    def test_saved_mismatch_or_task_failure_rolls_back_entire_request(self):
        self.begin("repeat")
        preview = self.preview()
        self.corrupt = True
        self.assertEqual(self.confirm(preview)["status"], "review")
        self.assertEqual(len(self.get_all("Patient Encounter")), 1)
        self.corrupt, self.deny_task = False, True
        self.assertEqual(self.confirm(preview)["status"], "review")
        self.assertEqual(len(self.get_all("Patient Encounter")), 1)
        self.assertFalse(self.get_all("ToDo"))
        self.assertEqual(self.frappe.db.rollback.call_count, 2)

    def test_issue_dedup_and_callback_without_clinical_content_in_assignment(self):
        self.begin("person")
        args = dict(reason="person", callback_at="2026-12-18 13:00:00")
        self.assertEqual(self.event("task", **args), {"status": "ok", "care_hours": "Weekdays"})
        self.assertEqual(self.event("task", **args)["status"], "ok")
        self.assertEqual(len(self.get_all("Issue")), 1)
        self.assertEqual(len(self.get_all("ToDo")), 1)
        self.assertEqual(self.get_all("Issue")[0].patient, "P")
        self.assertNotIn("Test Patient", self.get_all("ToDo")[0].description)

    def test_shipping_limited_to_patient_and_company_without_tracking_or_address(self):
        self.begin("shipment")
        shipment = self.add("Shipment Tracking Shipment", "SHIP", patient="P", patient_encounter="E",
                            company="ERP", normalized_status="In_Transit", shipkia_estimated_delivery=date(2026, 12, 20),
                            address="Private", tracking="Private")
        self.assertEqual(self.event("shipping"), dict(
            status="ok", shipment_status="In Transit", expected_delivery="2026-12-20"))
        shipment.company = "Different"
        self.assertEqual(self.event("shipping")["status"], "review")

    def test_patient_mapping_requires_exact_department_even_if_router_accepts(self):
        self.config.browser_transfer_enabled = 1
        self.begin()
        for pipeline in (None, "", " ", "kidney", "Kidney ", "Other"):
            with self.subTest(pipeline=pipeline):
                self.agent.pipeline = pipeline
                self.assertEqual(self.event("reserve", reason="person", refer_enabled=True),
                                 {"status": "unavailable"})
        self.assertFalse(self.get_all("Vobiz Call Log"))
        self.lifecycle.assert_available.assert_not_called()

    def test_patient_mapping_rechecked_before_transfer(self):
        self.config.browser_transfer_enabled = 1
        reserved = self.begin("person")
        self.assertEqual(reserved["pipeline"], self.patient.sr_medical_department)
        self.assertEqual(self.event("reserve", reason="person", refer_enabled=True), reserved)
        self.agent.pipeline = "Other"
        self.assertEqual(self.event("transferring", reservation_id=reserved["reservation_id"], confirmed=True),
                         {"status": "unavailable"})
        self.assertIsNone(self.agent.current_call_log)
        self.assertFalse(self.get_all("CRM Lead"))

    def test_removed_department_blocks_a_previously_valid_reservation(self):
        self.config.browser_transfer_enabled = 1
        reserved = self.begin("person")
        del self.docs["Medical Department", "Kidney"]
        self.assertEqual(self.event("transferring", reservation_id=reserved["reservation_id"], confirmed=True),
                         {"status": "blocked"})
        self.assertIsNone(self.agent.current_call_log)

    def test_verified_browser_reservation_requires_consent_then_unknown_never_retries(self):
        self.config.browser_transfer_enabled = 1
        reserved = self.begin("dosage")
        self.assertEqual(reserved["endpoint"], "sip:agent@pbx.test")
        args = dict(reservation_id=reserved["reservation_id"])
        self.assertEqual(self.event("prescription")["status"], "blocked")
        self.assertEqual(self.event("transferring", **args)["status"], "blocked")
        self.assertEqual(self.event("transferring", confirmed="true", **args)["status"], "blocked")
        self.assertEqual(self.event("transferring", confirmed=1, **args)["status"], "blocked")
        self.assertEqual(self.event("transferring", confirmed=True, **args)["status"], "ok")
        self.assertEqual(self.event("transfer_unknown", **args)["status"], "ok")
        self.assertEqual(self.event("reserve", reason="dosage", refer_enabled=True)["status"], "blocked")
        self.assertTrue(self.agent.current_call_log)
        self.assertFalse(self.get_all("CRM Lead"))

    def test_multi_did_patient_leg_bound_to_signed_trunk_did_and_browser(self):
        self.config.update(browser_transfer_enabled=1, pipelines="test",
                           phone_routes=[Row(direction="Inbound", did="+15550107890",
                                             trunk="ST_in", pipeline="test")])
        self.assertEqual(self.event("route")["status"], "blocked")
        self.route.update(did="+15550107890", trunk="ST_in")
        self.begin()
        for allowed in (None, [], ["invalid"], [policy.fingerprint("sip:other@pbx.test")]):
            self.assertEqual(self.event("reserve", reason="person", refer_enabled=True,
                                        allowed_endpoint_hashes=allowed)["status"], "unavailable")
        self.assertIsNone(self.agent.current_call_log)
        reserved = self.event("reserve", reason="person", refer_enabled=True,
                              allowed_endpoint_hashes=[policy.fingerprint("sip:agent@pbx.test")])
        self.assertEqual(reserved["pipeline"], self.patient.sr_medical_department)
        log = self.docs["Vobiz Call Log", self.agent.current_call_log]
        self.assertEqual(log.did_number, self.route["did"])
        args = dict(reservation_id=reserved["reservation_id"], confirmed=True)
        self.assertEqual(self.event("transferring", trunk="ST_other", **args)["status"], "blocked")
        self.assertEqual(self.event("transferring", **args)["status"], "ok")
        self.assertEqual(self.event("transferred", reservation_id=args["reservation_id"])["status"], "ok")
        self.assertEqual(log.status, "Ringing")
        self.assertFalse(log.answer_time)
        session = self.docs["AI Care Session", self.care_id]
        self.assertEqual(session.state, "Awaiting answer")
        self.assertEqual(self.event("end", reason="transferred")["status"], "ok")
        context = json.loads(log.request_json)
        context["browser_session_answered"] = True
        log.update(request_json=json.dumps(context), call_status="browser-audio-connected",
                   modified=self.now + timedelta(seconds=3))
        self.now += timedelta(seconds=40)
        self.care_transfer.sweep()
        self.assertEqual(session.state, "Transferred")
        self.assertEqual(log.status, "Connected")
        self.assertEqual(log.answer_time, log.modified)
        self.assertFalse(self.get_all("CRM Lead"))

    def test_care_other_browser_cannot_complete_the_handoff(self):
        self.config.browser_transfer_enabled = 1
        reserved = self.begin("person")
        args = dict(reservation_id=reserved["reservation_id"])
        self.assertEqual(self.event("transferring", confirmed=True, **args)["status"], "ok")
        log = self.docs["Vobiz Call Log", self.agent.current_call_log]
        ctx = json.loads(log.request_json)
        ctx["browser_session_answered"] = True
        log.update(user="different", request_json=json.dumps(ctx), call_status="browser-audio-connected")
        self.assertEqual(self.event("transferred", **args)["status"], "ok")
        self.assertEqual(self.docs["AI Care Session", self.care_id].state, "Unknown")
        self.assertEqual(log.status, "Ringing")
        self.assertFalse(log.answer_time)

    def test_care_acked_without_human_answer_requires_reconciliation(self):
        self.config.browser_transfer_enabled = 1
        reserved = self.begin("dosage")
        args = dict(reservation_id=reserved["reservation_id"])
        self.assertEqual(self.event("transferring", confirmed=True, **args)["status"], "ok")
        self.assertEqual(self.event("transferred", **args)["status"], "ok")
        self.now += timedelta(minutes=1)
        self.care_transfer.sweep()
        self.assertEqual(self.docs["AI Care Session", self.care_id].state, "Unknown")
        log = self.docs["Vobiz Call Log", self.agent.current_call_log]
        self.assertEqual(log.status, "Ringing")
        self.assertFalse(log.answer_time)
        self.assertEqual(self.event("reserve", reason="person", refer_enabled=True)["status"], "blocked")

    def test_transfer_decline_releases_mapping_and_permits_approved_support(self):
        self.config.browser_transfer_enabled = 1
        result = self.begin("dosage")
        event_id = str(self.counter)
        self.assertEqual(self.event("decline", reservation_id=result["reservation_id"])["status"], "ok")
        self.assertEqual(self.event("reserve", reason="dosage", refer_enabled=True, event_id=event_id)["status"],
                         "blocked")
        self.assertIsNone(self.agent.current_call_log)
        self.assertEqual(self.event("prescription")["status"], "ok")

    def test_reserved_timeout_releases_agent_but_not_a_later_call(self):
        self.config.browser_transfer_enabled = 1
        self.begin("person")
        self.now += timedelta(seconds=40)
        self.agent.current_call_log = "unrelated-call"
        self.care_transfer.sweep()
        self.assertEqual(self.agent.current_call_log, "unrelated-call")
        self.assertEqual(self.get_all("AI Care Session")[0].assistance, "Unavailable")

    def test_opt_out_blocks_at_vobiz_even_after_pause(self):
        self.begin("person")
        self.config.paused = 1
        self.assertEqual(self.event("opt_out", confirmed=True)["status"], "ok")
        self.safety.block_number.assert_called_once_with(phone_number=self.route["number"], reason="Do Not Call")
        self.assertFalse(self.get_all("CRM Lead"))
