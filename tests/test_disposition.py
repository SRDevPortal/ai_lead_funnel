"""Browser handoff popup eligibility without a live Frappe site or carrier."""
import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from ai_lead_funnel import hooks

APP = Path(__file__).resolve().parents[1] / "ai_lead_funnel"


class DispositionTest(unittest.TestCase):
    def setUp(self):
        self.frappe = Mock()
        self.frappe.whitelist.side_effect = lambda **kwargs: lambda fn: fn
        self.frappe.session.user = "receiving-agent"
        self.frappe.utils.cint.side_effect = lambda value: int(value or 0)
        self.frappe.db.get_single_value.return_value = 1
        self.row = SimpleNamespace(
            call_key="AIF-test", status="Cancelled", answer_time=None, billsec=0,
            reference_doctype="Patient", disposition=None, disposition_at=None,
        )

        def get_value(doctype, filters, fields, as_dict):
            self.assertEqual(doctype, "Vobiz Call Log")
            self.assertTrue(as_dict)
            if filters == dict(name="log", user="receiving-agent", direction="Incoming"):
                return self.row
            return None

        self.frappe.db.get_value.side_effect = get_value
        self.lifecycle = Mock()
        self.lifecycle.TERMINAL = {"Cancelled", "No Answer", "Busy", "Failed", "Completed"}
        self.lifecycle.is_browser_call.return_value = True
        self.lifecycle.context.return_value = {"ai_care_session": "session"}
        spec = importlib.util.spec_from_file_location("disposition", APP / "disposition.py")
        module = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {"frappe": self.frappe, "vobiz_system_call.api": SimpleNamespace(
                lifecycle=self.lifecycle)}):
            spec.loader.exec_module(module)
        self.frappe.whitelist.assert_called_once_with(methods=["POST"])
        self.check = module.skip_unanswered
        context = patch.dict(sys.modules, {"vobiz_system_call.api": SimpleNamespace(lifecycle=self.lifecycle)})
        context.start()
        self.addCleanup(context.stop)

    def test_default_and_rollback_preserve_vobiz(self):
        meta = json.loads((APP / "ai_lead_funnel/doctype/ai_funnel_settings/ai_funnel_settings.json").read_text())
        field, = [row for row in meta["fields"] if row["fieldname"] == "answered_transfers_only"]
        self.assertEqual((field["fieldtype"], field["default"]), ("Check", "0"))
        self.assertIn(field["fieldname"], meta["field_order"])
        self.assertTrue((APP / hooks.page_js["vobiz-agent-console"]).is_file())
        for disabled in (0, "0", None):
            self.frappe.db.get_single_value.return_value = disabled
            self.assertIs(self.check("log"), False)
        self.frappe.db.get_value.assert_not_called()

    def test_only_own_incoming_browser_calls(self):
        for actor in ("Guest", "other", None):
            self.frappe.session.user = actor
            self.assertIs(self.check("log"), False)
        self.frappe.session.user = "receiving-agent"
        for name in (None, "", ["like", "%"], {"name": "log"}, "unknown"):
            self.assertIs(self.check(name), False)
        self.lifecycle.is_browser_call.return_value = False
        self.assertIs(self.check("log"), False)

    def test_unanswered_patient_and_sales_logs_only(self):
        for doctype, marker in (("Patient", "ai_care_session"), ("CRM Lead", "ai_lead_funnel_attempt")):
            self.row.reference_doctype = doctype
            self.lifecycle.context.return_value = {marker: "reference"}
            for status in ("Cancelled", "No Answer", "Busy", "Failed"):
                self.row.status = status
                self.assertIs(self.check("log"), True)
            for name, value in (("status", "Ringing"), ("call_key", "manual"),
                                ("disposition_at", "saved"), ("disposition", "saved"),
                                ("answer_time", "answered"), ("billsec", 2)):
                with patch.object(self.row, name, value):
                    self.assertIs(self.check("log"), False)
            self.row.status = "Completed"
            self.lifecycle.context.return_value["browser_session_answered"] = True
            self.assertIs(self.check("log"), False)
            self.lifecycle.context.return_value = {}
            self.assertIs(self.check("log"), False)

    def test_unrelated_agent_calls_still_use_native_dialog(self):
        for invalid in ({"ai_lead_funnel_attempt": "x"}, {"ai_care_session": False},
                        {"ai_care_session": ""}, {"ai_care_session": " "}):
            self.lifecycle.context.return_value = invalid
            self.assertIs(self.check("log"), False)
        self.frappe.db.set_value.assert_not_called()
