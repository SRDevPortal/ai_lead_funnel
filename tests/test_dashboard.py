"""Exercise the real cohort queries on isolated synthetic data."""
from datetime import datetime
import importlib.util
import json
from pathlib import Path
import re
import sqlite3
import sys
import unittest
from unittest.mock import Mock, patch

import ai_lead_funnel


class Row(dict):
    __getattr__ = dict.get


class DashboardTest(unittest.TestCase):
    def setUp(self):
        self.frappe, self.core, self.agents = Mock(), Mock(), Mock()
        self.frappe.whitelist.side_effect = lambda **kwargs: lambda fn: fn
        self.frappe.throw.side_effect = ValueError
        self.frappe.utils.now_datetime.return_value = datetime(2026, 12, 16, 11)
        self.frappe.get_single.return_value = Row(enabled=0, paused=1, shadow_mode=1)
        self.frappe.has_permission.return_value = True
        self.invoice_rule = Mock(return_value="")
        for ctx in (
            patch.dict(sys.modules, {"frappe": self.frappe,
                                     "frappe.desk.reportview": Row(get_match_cond=self.invoice_rule)}),
            patch.object(ai_lead_funnel, "core", self.core, create=True),
            patch.object(ai_lead_funnel, "agents", self.agents, create=True),
        ):
            ctx.start()
            self.addCleanup(ctx.stop)
        spec = importlib.util.spec_from_file_location(
            "ai_lead_funnel.dashboard", Path(ai_lead_funnel.__file__).with_name("dashboard.py"))
        self.app = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.app)
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        self.frappe.db.sql.side_effect = self.sql
        self.db.executescript("""
          CREATE TABLE `tabAI Lead Funnel`(name, lead, level, state, source, stop_reason, paused,
              previous_agent, next_attempt, current_attempt, modified, creation, shadow, sr_lead_pipeline, origin_campaign);
          CREATE TABLE `tabAI Lead Attempt`(name, funnel, counted, answered_at, transfer_status,
              call_log, reservation, voice_revision, status);
          CREATE TABLE `tabAI Agent Reservation`(name, attempt, status);
          CREATE TABLE `tabPatient Encounter`(name, sr_source_crm_lead);
          CREATE TABLE `tabSales Invoice`(name, source_encounter, docstatus, is_return, currency, net_total);
          INSERT INTO `tabAI Lead Funnel` VALUES
           ('A','A1',2,'Stopped','WhatsApp','Sales Invoice',0,'u',NULL,'Y',4,'2026-12-15',0,'Care','Autumn'),
           ('B','B1',1,'Stopped','Phone','Junk',0,NULL,NULL,NULL,5,'2026-12-16',0,'Care','Winter'),
           ('C','C1',5,'Review','Phone',NULL,0,NULL,NULL,NULL,6,'2026-12-16 23:59:59',0,'Care','Winter'),
           ('D','D1',1,'Screening','WhatsApp',NULL,0,NULL,NULL,NULL,1,'2026-12-15',1,'Care','Winter'),
           ('E','E1',1,'Connected','Phone',NULL,1,NULL,NULL,NULL,1,'2026-12-17',0,'Care','Winter');
          INSERT INTO `tabAI Lead Attempt` VALUES
           ('X','A',1,NULL,NULL,NULL,NULL,'1','Ended'),('Y','A',1,12,'Transferred','L','R','2','Ended'),
           ('Z','C',0,NULL,NULL,NULL,NULL,'2','Technical');
          INSERT INTO `tabAI Agent Reservation` VALUES ('R','Y','Released');
          ALTER TABLE `tabAI Agent Reservation` ADD COLUMN ownership_status TEXT;
          ALTER TABLE `tabAI Lead Funnel` ADD COLUMN junk_reason TEXT;
          INSERT INTO `tabPatient Encounter` VALUES ('PE','A1'),('OTHER','unrelated');
          INSERT INTO `tabSales Invoice` VALUES
           ('s1','PE',1,0,'INR',150),('s2','PE',1,0,'USD',30),('s3','PE',0,0,'INR',80),
           ('s4','PE',1,1,'INR',-100),('s5','PE',2,0,'INR',40),('s6','OTHER',1,0,'INR',80);
        """)

    def sql(self, query, params, as_dict):
        self.assertTrue(as_dict)
        query = re.sub(r"%\((\w+)\)s", r":\1", query).replace("IF(", "IIF(")
        values = {k: str(v) if k in ("start", "until") else v for k, v in params.items()}
        return [Row(row) for row in self.db.execute(query, values).fetchall()]

    def test_cohort_and_sales_are_not_multiplied_by_attempts(self):
        data = self.app.snapshot()
        self.assertEqual(data["mode"], "Disabled")
        self.assertEqual(data["totals"]["all"], 3)
        self.assertEqual(data["totals"]["human_sales"], 1)
        self.assertEqual(data["totals"]["junk"], 1)
        self.assertEqual(data["totals"]["level-5"], 1)
        self.assertEqual(data["calls"], {"answered": 1, "attempted": 2, "transferred": 1, "assigned": 0})
        self.assertEqual([(r.currency, r.total) for r in data["revenue"]], [("INR", 150), ("USD", 30)])
        self.invoice_rule.assert_called_once_with("Sales Invoice")
        self.assertTrue(all("number" not in r and "summary" not in r for r in data["rows"]))

    def test_carrier_report_without_answer_does_not_count_a_human(self):
        self.db.execute("UPDATE `tabAI Agent Reservation` SET ownership_status='Awaiting connection'")
        result = self.app.snapshot(group="attention")
        self.assertIn("A", [r.name for r in result["rows"]])
        self.assertEqual(result["calls"]["assigned"], 0)
        self.db.execute("UPDATE `tabAI Agent Reservation` SET ownership_status='Assigned'")
        self.assertEqual(self.app.snapshot()["calls"]["assigned"], 1)

    def test_filter_and_drilldown_preserve_scope(self):
        result = self.app.snapshot({"previous_agent": "u", "voice_revision": "2",
                                    "sr_lead_pipeline": "Care", "origin_campaign": "Autumn"}, "level-2")
        self.assertEqual(result["calls"]["attempted"], 1)
        self.assertEqual([r.name for r in result["rows"]], ["A"])
        self.assertEqual([r.name for r in self.app.snapshot(group="attention")["rows"]], ["C"])
        self.assertEqual(self.app.snapshot({"mode": "Shadow"})["totals"]["all"], 1)
        self.assertEqual(self.app.snapshot({"from_date": "2026-12-16"})["totals"]["all"], 2)
        self.assertEqual(self.app.snapshot({"sr_lead_pipeline": "' OR 1=1 --"})["totals"]["all"], 0)
        with self.assertRaises(ValueError):
            self.app.snapshot(group="__all__ OR 1=1")
        with self.assertRaises(ValueError):
            self.app.snapshot({"from_date": "2021-01-01"})

    def test_withdrawal_does_not_remove_converted_sale(self):
        self.db.execute("UPDATE `tabAI Lead Funnel` SET junk_reason='Do Not Call' WHERE name='A'")
        data = self.app.snapshot(group="opt_out")
        self.assertEqual(data["totals"]["opt_out"], 1)
        self.assertEqual(data["totals"]["human_sales"], 1)
        self.assertEqual([row.name for row in data["rows"]], ["A"])

    def test_invoice_access_is_separate(self):
        self.frappe.has_permission.return_value = False
        self.assertIsNone(self.app.snapshot()["revenue"])
        self.invoice_rule.assert_not_called()
        self.frappe.has_permission.return_value = True
        self.invoice_rule.return_value = " AND `tabSales Invoice`.currency='INR'"
        self.assertEqual(len(self.app.snapshot()["revenue"]), 1)

    def test_role_guard_precedes_database_access(self):
        self.frappe.only_for.side_effect = PermissionError
        for fn, args in [(self.app.snapshot, ()), (self.app.halt, ("disable",)),
                         (self.app.resolve_handoff, ("A", "Y", "transfer_failed", "proof-1"))]:
            with self.assertRaises(PermissionError):
                fn(*args)
            self.frappe.only_for.assert_called_with("System Manager")
        self.frappe.db.sql.assert_not_called()
        self.frappe.db.set_single_value.assert_not_called()
        self.core.locked.assert_not_called()

    def test_emergency_cannot_enable_or_resume(self):
        self.app.halt("pause")
        self.frappe.db.set_single_value.assert_called_with("AI Funnel Settings", {"paused": 1})
        self.app.halt("disable")
        self.frappe.db.set_single_value.assert_called_with("AI Funnel Settings", {"paused": 1, "enabled": 0})
        self.assertEqual(self.core.audit.call_count, 2)
        with self.assertRaises(ValueError):
            self.app.halt("resume")

    def test_workspace_and_reports_are_created_once(self):
        self.frappe.db.exists.return_value = False
        self.app.setup()
        docs = [call.args[0] for call in self.frappe.get_doc.call_args_list]
        self.assertEqual([doc["doctype"] for doc in docs], ["Report", "Report", "Workspace", "Workspace"])
        self.assertTrue(all(doc["roles"] == [{"role": "System Manager"}] for doc in docs if doc is not docs[2]))
        self.assertEqual(docs[2]["roles"], [{"role": "Physician"}])
        self.assertEqual(docs[2]["shortcuts"][0]["link_to"], self.app.CARE_PAGE)
        self.assertNotEqual(docs[-1]["label"], self.app.FUNNEL)
        self.assertEqual(docs[-1]["shortcuts"][0]["link_to"], self.app.PAGE)
        self.assertEqual(len(json.loads(docs[-1]["content"])), 10)
        self.frappe.db.exists.return_value = True
        self.app.setup()
        self.assertEqual(self.frappe.get_doc.call_count, 4)

    def test_adds_care_workspace_to_existing_install_without_replacing_sales(self):
        self.frappe.db.exists.side_effect = lambda dt, key: key != self.app.CARE_WORKSPACE
        self.app.setup()
        self.frappe.get_doc.assert_called_once()
        self.assertEqual(self.frappe.get_doc.call_args.args[0]["title"], self.app.CARE_WORKSPACE)

    def test_sales_dashboard_only_receives_care_configuration_flags(self):
        self.frappe.get_single.return_value.update(care_company="Example company", care_reviewer="example",
                                                 care_playback_enabled=1, care_repeat_enabled=0)
        self.assertEqual(self.app.snapshot()["care"], dict(enabled=False, playback=False, repeats=False))
        self.frappe.get_single.return_value.care_enabled = 1
        self.assertEqual(self.app.snapshot()["care"], dict(enabled=True, playback=True, repeats=False))

    def test_inbound_dashboard_does_not_promise_clinical_actions(self):
        self.frappe.get_single.return_value.update(
            delivery_mode="Inbound transfers only", browser_transfer_enabled=1, care_enabled=1,
            care_playback_enabled=1, care_repeat_enabled=1,
        )
        data = self.app.snapshot()
        self.assertTrue(data["inbound_only"])
        self.assertEqual(data["care"], dict(enabled=True, playback=False, repeats=False))

    def test_manual_verification_rejects_stale_attempt_or_empty_proof(self):
        self.core.locked.return_value = Row(current_attempt="new")
        for attempt, proof in [("old", "proof-1"), ("new", "")]:
            with self.assertRaises(ValueError):
                self.app.resolve_handoff("F", attempt, "human_completed", proof)
        self.agents.finish_call.assert_not_called()

    def test_metadata_import_restores_flags_on_error(self):
        self.frappe.flags.in_import = False
        self.frappe.db.exists.return_value = False
        self.frappe.get_doc.return_value.insert.side_effect = ValueError
        with self.assertRaises(ValueError):
            self.app.setup()
        self.assertFalse(self.frappe.flags.in_import)
