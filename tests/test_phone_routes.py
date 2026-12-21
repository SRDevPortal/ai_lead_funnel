"""Offline configuration and boundary checks for the routes table."""
from hashlib import sha256
import unittest

from ai_lead_funnel import flow_binding, phone_routes


class Settings(dict):
    __getattr__ = dict.get
    __setattr__ = dict.__setitem__


class PhoneRoutes(unittest.TestCase):
    def setUp(self):
        self.route = dict(direction="Inbound", did="+12025550130", trunk="ST_example", pipeline="Sales")
        self.settings = Settings(pipelines="Sales\nOther", phone_routes=[self.route])

    def test_inbound_mode_reuses_the_active_table_without_outbound_choice(self):
        self.settings.update(pipelines="", delivery_mode="Inbound transfers only")
        self.settings.phone_routes.append(dict(self.route, direction="Outbound", pipeline="Other"))
        self.assertEqual(phone_routes.issues(self.settings), [])
        self.assertEqual(phone_routes.pipelines(self.settings), {"Sales"})
        self.assertEqual(phone_routes.inbound_pipeline(self.settings, self.route), "Sales")
        self.assertEqual(phone_routes.outbound_choices(self.settings, "Other"), [])
        self.assertIsNone(phone_routes.select(self.settings, "Outbound", self.route["did"],
                                             self.route["trunk"], "Other"))
        self.assertFalse(flow_binding.matches(Settings(delivery_mode="Calling Flow"), self.settings))

    def test_single_number_requires_exact_trunk_direction_pipeline_and_destination(self):
        self.settings.update(phone_routes=[], delivery_mode="Inbound transfers only", business_did=self.route["did"],
                             care_trunk=self.route["trunk"], inbound_pipeline="Sales")
        attempt = Settings(**self.route, sr_lead_pipeline="Sales")
        event = dict(self.route, direction="inbound")
        self.assertTrue(phone_routes.sales_matches(self.settings, attempt, event))
        self.assertFalse(phone_routes.outbound_allowed(self.settings, attempt, event))
        self.assertEqual(phone_routes.allowed_hashes(self.settings, {}), set())
        for key in ("did", "trunk", "direction"):
            self.assertFalse(phone_routes.sales_matches(self.settings, attempt, dict(event, **{key: "other"})))
        self.assertIsNone(phone_routes.inbound_pipeline(self.settings, dict(event, trunk="other")))
        attempt.direction = "Outbound"
        self.assertFalse(phone_routes.sales_matches(self.settings, attempt, dict(event, direction="outbound")))
        attempt.direction = "Inbound"
        self.settings.inbound_pipeline = "Other"
        self.assertFalse(phone_routes.sales_matches(self.settings, attempt, event))

    def test_sibling_dids_share_a_trunk_but_map_to_their_own_pipelines(self):
        self.settings.phone_routes.append(dict(self.route, did="+12025550131", pipeline="Other"))
        self.assertEqual(phone_routes.issues(self.settings), [])
        self.assertEqual(phone_routes.inbound_pipeline(self.settings, self.route), "Sales")
        self.assertEqual(phone_routes.inbound_pipeline(self.settings, self.settings.phone_routes[1]), "Other")
        self.assertIsNone(phone_routes.inbound_pipeline(self.settings, dict(self.route, trunk="ST_Example")))
        self.assertIsNone(self.settings.business_did)

    def test_ambiguous_and_invalid_inbound_rules_fail_closed(self):
        self.settings.phone_routes.append(dict(self.route, pipeline="Other"))
        self.assertTrue(phone_routes.issues(self.settings))
        self.assertIsNone(phone_routes.inbound_pipeline(self.settings, self.route))
        for change in (dict(trunk="*"), dict(direction="both"), dict(did="123"), dict(pipeline="sales")):
            self.settings.phone_routes = [dict(self.route, **change)]
            self.assertTrue(phone_routes.issues(self.settings))

    def test_multiple_outbound_departments_can_share_a_number(self):
        self.settings.phone_routes.extend([dict(self.route, direction="Outbound", pipeline=p)
                                           for p in ("Sales", "Other")])
        self.assertEqual(phone_routes.issues(self.settings), [])
        self.assertEqual(phone_routes.outbound_choices(self.settings, "Other"),
                         [(self.route["did"], self.route["trunk"])])

    def test_endpoint_hashes_use_exact_utf8_and_reject_invalid_values(self):
        digest = sha256(b"sip:Operator@phone.test").hexdigest()
        self.assertEqual(phone_routes.allowed_hashes(self.settings, {"allowed_endpoint_hashes":[digest]}), {digest})
        for value in (None, [], "invalid", [digest, 1], ["not-a-digest"], [digest] * 251):
            with self.subTest(value_type=type(value)):
                self.assertEqual(phone_routes.allowed_hashes(self.settings, {"allowed_endpoint_hashes": value}), set())
        self.assertEqual(phone_routes.allowed_hashes(self.settings, {}), set())
        self.settings.phone_routes = []
        self.assertIsNone(phone_routes.allowed_hashes(self.settings, {}))
