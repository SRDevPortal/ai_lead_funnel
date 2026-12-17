"""Synthetic desk checks, without a bench, patient database or network."""
import importlib.util
import json
from pathlib import Path
import re
import sqlite3
import sys
import unittest
from unittest.mock import Mock, patch

import ai_lead_funnel


APP = Path(ai_lead_funnel.__file__).parent


class Row(dict):
    __getattr__ = dict.get
    __setattr__ = dict.__setitem__


def load(name):
    spec = importlib.util.spec_from_file_location("ai_lead_funnel." + name, APP / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ReviewTest(unittest.TestCase):
    def setUp(self):
        f = self.frappe = Mock()
        f.whitelist.side_effect = lambda **kw: lambda fn: fn
        f.PermissionError = PermissionError
        f.throw.side_effect = self.fail_request
        f.session.user = "doctor"
        f.get_roles.return_value = ["Physician"]
        f.has_permission.return_value = True
        f.get_meta.return_value.has_field.return_value = False
        f.get_single.return_value = Row(care_reviewer="doctor", company="test",
                                        care_company="Sample", care_service_user="service", paused=1)
        self.blocked = Mock(return_value="")
        ctx = patch.dict(sys.modules, {"frappe": f, "vobiz_click_to_call.services.safety":
                                       Row(get_blocked_reason=self.blocked)})
        ctx.start()
        self.addCleanup(ctx.stop)
        self.clinical = load("care_clinical")
        self.clinical.approved = Mock(return_value=True)
        with patch.object(ai_lead_funnel, "care_clinical", self.clinical, create=True):
            self.review = load("care_review")
        self.care = Row(name="S", modified="1", company="test", care_company="Sample", reviewer="doctor",
                        review_status="Pending", patient="P", source_encounter="Original", draft_encounter="Draft",
                        review_task="Task", callback_number="+12025550123", customer_address="Test address",
                        callback_task="Other", issue="I")
        self.task = Row(name="Task", modified="1", status="Open", allocated_to="doctor", description="Review",
                        reference_type="Patient Encounter", reference_name="Draft", save=Mock())
        self.other = Row(self.task, name="Other", reference_type="Issue", reference_name="I")
        self.issue = Row(company="Sample", patient="P")
        self.original = Row(name="Original", modified="1", docstatus=0, patient="P", company="Sample",
                            sr_encounter_status="PRX Ready", sr_pe_instruction="Example directions")
        for section, table, _ in self.clinical.SECTIONS:
            self.original[table] = [dict(drug_name=section + " test", dosage_form="Sample",
                                         dosage="Example value", period="Example period")]
        self.draft = Row(self.original, name="Draft", sr_encounter_status="Draft")
        self.care.source_digest = self.clinical.digest(self.original)
        docs = {("AI Care Session", "S"): self.care, ("ToDo", "Task"): self.task, ("ToDo", "Other"): self.other,
                ("Patient Encounter", "Original"): self.original, ("Patient Encounter", "Draft"): self.draft,
                ("Issue", "I"): self.issue}
        f.get_doc.side_effect = lambda dt, key, **kw: docs[dt, key]
        f.db.get_value.side_effect = lambda dt, key, *args, **kw: 1 if dt == "User" else "S"
        f.get_list.side_effect = lambda dt, filters, **kw: filters["name"][1]

    @staticmethod
    def fail_request(message, exc=ValueError):
        raise exc(message)

    def test_settings_and_page_are_restricted_and_off_by_default(self):
        folder = APP / "ai_lead_funnel"
        settings = json.loads((folder / "doctype/ai_funnel_settings/ai_funnel_settings.json").read_text("utf-8"))
        fields = {f["fieldname"]: f for f in settings["fields"]}
        self.assertEqual(list(fields), settings["field_order"])
        for key in ("care_enabled", "care_playback_enabled", "care_repeat_enabled"):
            self.assertEqual(fields[key]["default"], "0")
        page = json.loads((folder / "page/ai_care_review/ai_care_review.json").read_text("utf-8"))
        self.assertEqual(page["roles"], [{"role": "Physician"}])

    def test_only_the_assigned_physician_can_access_records(self):
        f = self.frappe
        for role, user in [("Physician", "Administrator"), ("Physician", "someone-else"),
                           ("System Manager", "doctor"), ("Physician", "service")]:
            f.session.user, f.get_roles.return_value = user, [role]
            for fn, args in [(self.review.inbox, ()), (self.review.compare, ("S",)),
                             (self.review.decide, ("S", "Reviewed", "unused")), (self.review.callback, ("S",))]:
                with self.assertRaises(PermissionError):
                    fn(*args)
        f.get_doc.assert_not_called()
        f.db.sql.assert_not_called()
        f.db.set_value.assert_not_called()

    def test_no_access_through_swapped_ids_companies_or_tasks(self):
        for item, field, bad in [
            (self.care, "reviewer", "other"), (self.care, "company", "other"),
            (self.care, "care_company", "Other"), (self.task, "reference_name", "Other"),
            (self.task, "allocated_to", "other"), (self.task, "status", "Cancelled"),
            (self.original, "patient", "other"), (self.draft, "company", "Other"),
        ]:
            with self.subTest(field=field), patch.dict(item, {field: bad}), self.assertRaises(PermissionError):
                self.review.compare("S")
        for dt in ("Company", "Patient", "Patient Encounter", "ToDo"):
            self.frappe.has_permission.side_effect = lambda name, *a, **kw: name != dt
            with self.subTest(dt=dt), self.assertRaises(PermissionError):
                self.review.compare("S")
        self.clinical.approved.assert_not_called()

    def test_side_by_side_safely_reports_changes_and_invalid_regimens(self):
        view = self.review.compare("S")
        self.assertTrue(view["source_current"] and view["identical"] and view["editable"])
        self.assertEqual(view["source"]["regimen"], view["draft"]["regimen"])
        self.assertEqual([x["section"] for x in view["source"]["regimen"]["medicines"]],
                         ["Ayurvedic", "Homeopathic", "Allopathic"])
        self.assertNotIn("callback_number", view)
        self.draft.sr_pe_instruction = "Human edit"
        self.assertFalse(self.review.compare("S")["identical"])
        self.original.sr_pe_instruction = "Original changed"
        self.assertFalse(self.review.compare("S")["source_current"])
        self.draft.drug_prescription = [{}]
        self.assertIsNone(self.review.compare("S")["draft"]["regimen"])

    def test_stale_or_submitted_draft_rejects_obsolete_decision(self):
        old = self.review.compare("S")["version"]
        self.draft.docstatus = 1
        current = self.review.compare("S")["version"]
        for action, version in [("Reviewed", old), ("Rejected", current), ("Submit", current)]:
            with self.assertRaises(ValueError):
                self.review.decide("S", action, version)
        self.task.save.assert_not_called()
        self.frappe.db.set_value.assert_not_called()

    def test_callback_reuses_task_and_review_only_updates_session_and_task(self):
        self.review.decide("S", "Callback", self.review.compare("S")["version"])
        self.assertEqual((self.task.status, self.task.priority), ("Open", "High"))
        self.assertIn("callback", self.task.description)
        self.care.review_status = "Callback"
        version = self.review.compare("S")["version"]
        with self.assertRaises(ValueError):
            self.review.decide("S", "Callback", version)
        self.review.decide("S", "Reviewed", version)
        self.assertEqual(self.task.status, "Closed")
        self.assertEqual(self.task.save.call_count, 2)
        self.assertEqual(self.draft.docstatus, 0)
        calls = self.frappe.db.set_value.call_args_list
        self.assertEqual([c.args[:2] for c in calls], [("AI Care Session", "S")] * 2)
        self.assertEqual(calls[-1].args[2]["reviewed_by"], "doctor")
        self.assertEqual(calls[-1].args[2]["review_status"], "Reviewed")
        self.frappe.get_doc.assert_any_call("Patient Encounter", "Draft", for_update=True)

    def test_callback_details_are_available_only_for_valid_active_issue(self):
        self.assertEqual(self.review.callback("S"), {"patient": "P"})
        self.care.patient = None
        with self.assertRaises(PermissionError):
            self.review.callback("S")
        self.issue.patient = None
        self.assertEqual(self.review.callback("S"), {"number": "+12025550123"})
        self.other.status = "Closed"
        with self.assertRaises(PermissionError):
            self.review.callback("S")

    def test_closing_task_outside_desk_does_not_lose_pending_review(self):
        self.task.status = "Closed"
        view = self.review.compare("S")
        self.assertFalse(view["task_open"])
        with self.assertRaises(ValueError):
            self.review.decide("S", "Callback", view["version"])
        self.review.decide("S", "Reviewed", view["version"])
        self.task.save.assert_not_called()
        self.frappe.db.set_value.assert_called_once()

    def test_dnc_blocks_contact_reveal_and_callback_requests(self):
        self.blocked.return_value = "Blocked"
        with self.assertRaises(ValueError):
            self.review.callback("S")
        with self.assertRaises(ValueError):
            self.review.decide("S", "Callback", self.review.compare("S")["version"])
        self.task.save.assert_not_called()

    def test_inbox_limits_records_to_active_local_assignments_and_masks_numbers(self):
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE `tabAI Care Session`(name,creation,preferred_at,review_status,callback_number,review_task,
                callback_task,draft_encounter,issue,company,care_company,reviewer);
            CREATE TABLE tabToDo(name, reference_name, reference_type, allocated_to, status, priority);
            CREATE TABLE `tabPatient Encounter`(name,company);
            CREATE TABLE tabIssue(name,company,status);
            INSERT INTO `tabAI Care Session` VALUES
                ('S',1,NULL,'Pending','+12025550123','T','U','D','I','test','Sample','doctor'),
                ('X',2,NULL,'Pending','+12025550124','T',NULL,'D',NULL,'other','Sample','doctor'),
                ('Y',3,NULL,'Pending','+12025550125','V',NULL,'E',NULL,'test','Sample','doctor');
            INSERT INTO tabToDo VALUES ('T','D','Patient Encounter','doctor','Open','Medium'),
                ('U','I','Issue','doctor','Open','High'), ('V','E','Patient Encounter','other','Open','Medium');
            INSERT INTO `tabPatient Encounter` VALUES ('D','Sample'), ('E','Sample');
            INSERT INTO tabIssue VALUES ('I','Sample','Open');
        """)

        def sql(query, params, **kw):
            query = re.sub(r"%\((\w+)\)s", r":\1", query)
            query = query.replace("RIGHT(c.callback_number,4)", "substr(c.callback_number,-4)")
            return [Row(r) for r in db.execute(query, params)]

        self.frappe.db.sql.side_effect = sql
        for kind, reference in [("repeat", "D"), ("issue", "I")]:
            result = self.review.inbox(kind)
            self.assertEqual([(r.name, r.reference, r.suffix) for r in result["rows"]], [("S", reference, "0123")])
            self.assertNotIn("+1202", str(result))
        self.frappe.get_list.side_effect = lambda dt, **kw: []
        self.assertEqual(self.review.inbox()["rows"], [])
        with self.assertRaises(ValueError):
            self.review.inbox("unknown")
