"""Offline tests for outbound sales webhook requests. Never dial or resolve a host."""
import http.client
from io import BytesIO
import json
import socket
import ssl
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ai_lead_funnel import calling_flows as flows
from ai_lead_funnel import policy


URL = "https://voice.example.org/api/company-workflows/clinic-1/lead-callback/live"
TOKEN = "mock_" + "x" * 38
RUN = "c" * 32
CALL = "call_" + "a" * 32
NUMBER = "+12025550123"


def answer(ip):
    if ":" in ip:
        return socket.AF_INET6, socket.SOCK_STREAM, 6, "", (ip, 443, 0, 0)
    return socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443)


class CallingFlows(unittest.TestCase):
    def setUp(self):
        self.s = SimpleNamespace(company="clinic-1", calling_flow_url=URL, timeout_seconds=10,
                                 pipelines="Kidney\nLiver", get_password=Mock(return_value=TOKEN))
        self.f = SimpleNamespace(name="F01", lead="LEAD-01", current_attempt="attempt001",
                                 permission_to_call=1, language="Hindi", source="WhatsApp",
                                 customer_key=policy.fingerprint(NUMBER), summary="  Asked for a callback. \n")
        self.a = SimpleNamespace(name="attempt001", funnel="F01", lead="LEAD-01", level=1,
                                 direction="Outbound", number=NUMBER)
        self.lead = dict(doctype="CRM Lead", name="LEAD-01", lead_name="Demo",
                         sr_lead_pipeline="Kidney", private_notes="Never include this.")
        self.body = self.build()
        self.dns = self.mock("socket.getaddrinfo")
        self.dns.return_value = [answer("93.184.216.34")]
        self.socket = self.mock("socket.socket")
        self.stream = self.socket.return_value.__enter__.return_value
        self.tls = self.mock("ssl.create_default_context").return_value
        self.encrypted = self.tls.wrap_socket.return_value.__enter__.return_value
        self.encrypted.makefile.side_effect = AssertionError("No HTTP fixture configured")

    def mock(self, name):
        patcher = patch(name)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def build(self):
        return flows.build_body(self.s, self.f, self.a, self.lead)

    def send(self, data=None):
        return flows.send(self.s, self.body if data is None else data)

    def response(self, status, body, extra="", type_="application/json"):
        if isinstance(body, dict):
            body = json.dumps(body)
        content = body.encode()
        headers = (f"HTTP/1.1 {status} Test\r\nContent-Type: {type_}\r\n"
                   f"Content-Length: {len(content)}\r\n{extra}\r\n").encode()
        self.encrypted.makefile.side_effect = lambda *args, **kwargs: BytesIO(headers + content)
        return self.send()

    def test_sales_contract_is_minimal_and_deterministic(self):
        self.assertEqual(self.body, self.build())
        self.assertEqual(json.loads(self.body), {
            "event_id": "attempt001", "attempt_id": "attempt001", "lead_id": "LEAD-01",
            "company": "clinic-1", "name": "Demo", "source": "WhatsApp", "number": NUMBER,
            "customer_type": "new_lead", "sr_lead_pipeline": "Kidney", "language": "Hindi",
            "level": 1, "consent_to_call": True, "summary": "Asked for a callback.",
        })
        self.f.summary = "a" * 2000
        self.f.source, self.a.level = "Phone", 5
        self.assertEqual(len(json.loads(self.build())["summary"]), 800)
        self.assertEqual(json.loads(self.build())["source"], "Phone")
        self.dns.assert_not_called()

    def test_patient_and_terminal_records_cannot_be_called(self):
        for fields in ({"doctype": "Patient"}, {"sr_source_patient": "PAT-01"},
                       {"status": "Existing Patient"}, {"converted": 1}, {"status": "Junk"},
                       {"do_not_call": 1}, {"sr_lead_pipeline": ""},
                       {"sr_lead_pipeline": "Other"}, {"name": "LEAD-02"}):
            with self.subTest(fields=fields), patch.dict(self.lead, fields), self.assertRaises(ValueError):
                self.build()
        for obj, field, value in (
            (self.f, "permission_to_call", 0), (self.f, "current_attempt", "other"),
            (self.f, "customer_key", None), (self.a, "lead", "other"), (self.a, "funnel", "other"),
            (self.a, "level", 6), (self.a, "number", "+12025550124"), (self.a, "direction", "Inbound"),
        ):
            with self.subTest(field=field), patch.object(obj, field, value), self.assertRaises(ValueError):
                self.build()

    def test_validate_exact_tenant_and_live_route_without_dns(self):
        self.assertEqual(flows.validate_url(URL, self.s.company), URL)
        for u in (None, URL.replace("https:", "http:"), URL.replace("clinic-1", "other"),
                  URL.replace("/live", "/test"), URL + "/", URL + "?token=x", URL + "#",
                  URL.replace("lead-callback", "lead%2fcallback"), URL.replace("lead-callback", ".."),
                  URL.replace("/api/", "//api/"), URL.replace("https://", "https://user:pass@"),
                  URL.replace("voice", "voice\n"), URL.replace("voice", "vo\\ice"),
                  *[URL.replace("voice.example.org", h) for h in (
                      "localhost", "svc.local", "internal", "example.org:8080", "0x7f000001",
                      "127.1", "127.0.0.1", "10.10.1.1", "192.168.1.2", "169.254.169.254",
                      "100.64.0.1", "224.0.0.1", "[::1]", "[fc00::1]", "[::ffff:10.0.0.1]",
                      "[2002:7f00:0001::1]", "foo..com", "example.org.", "bad_foo.org",
                  )]):
            with self.subTest(url=u), self.assertRaises(ValueError):
                flows.validate_url(u, self.s.company)
        self.dns.assert_not_called()

    def test_reject_mixed_public_and_private_dns_answers(self):
        for address in ("10.0.0.1", "127.0.0.1", "169.254.169.254", "::1", "fe80::1"):
            self.dns.return_value = [answer("93.184.216.34"), answer(address)]
            self.assertEqual(self.send(), ("blocked", {}, None))
        self.socket.assert_not_called()

    def test_public_dns_is_pinned_with_tls_host_and_no_retry(self):
        result = self.response(202, {"execution_id": RUN, "status": "queued", "reused": False,
                                     "echo": TOKEN}, extra="Connection: close\r\n")
        self.assertEqual(result, ("queued", {"execution_id": RUN}, None))
        self.dns.assert_called_once()
        self.stream.connect.assert_called_once_with(("93.184.216.34", 443))
        self.tls.wrap_socket.assert_called_once_with(self.stream, server_hostname="voice.example.org")
        self.assertEqual(self.tls.minimum_version, ssl.TLSVersion.TLSv1_2)
        wire = b"".join(c.args[0] for c in self.encrypted.sendall.call_args_list)
        head, body = wire.split(b"\r\n\r\n")
        self.assertIn(b"POST /api/company-workflows/clinic-1/lead-callback/live HTTP/1.1", head)
        self.assertIn(b"Host: voice.example.org", head)
        self.assertIn(b"Idempotency-Key: attempt001", head)
        self.assertIn(b"Authorization: Bearer " + TOKEN.encode(), head)
        self.assertEqual(body, self.body.encode("utf-8"))
        self.assertNotIn(TOKEN, repr(result))

    def test_async_replay_retains_original_execution_and_same_bytes(self):
        with patch.object(flows, "_post") as post:
            for phase in ("queued", "running", "completed"):
                post.return_value = 202, None, json.dumps(
                    dict(status=phase, execution_id=RUN, reused=True)).encode()
                self.assertEqual(self.send(), ("queued", {"execution_id": RUN}, None))
            self.assertEqual(post.call_count, 3)
            self.assertEqual(post.call_args_list[0], post.call_args_list[2])

    def test_default_response_node_and_flat_ids(self):
        self.assertEqual(self.response(200, {"status": "accepted", "call": {
            "request_id": CALL, "status": "queued", "reused": False, "secret": TOKEN}}),
            ("accepted", {"call_id": CALL}, None))
        self.assertEqual(self.response(200, {"status": "accepted", "call_id": CALL, "execution_id": RUN}),
                         ("accepted", {"call_id": CALL, "execution_id": RUN}, None))
        self.assertEqual(self.response(200, {"status": "blocked"}), ("blocked", {}, None))

    def test_unknown_outcomes_are_never_retried_or_treated_as_connected(self):
        for status, body in (
            (202, {"status": "queued"}), (202, {"status": "queued", "execution_id": CALL}),
            (202, {"status": "interrupted", "execution_id": RUN}),
            (200, {"status": "accepted", "call_id": RUN}), (200, {"status": "accepted"}),
            (200, {"status": "accepted", "call_id": CALL, "attempt_id": "other"}),
            (200, {"status": "accepted", "call": {"status": "simulated", "request_id": CALL}}),
            (200, {"status": "blocked", "call_id": CALL}), (200, {"status": "answered", "call_id": CALL}),
            (200, '{"status":"blocked","status":"accepted"}'), (200, "{" * 2000),
            (200, " " * 17000 + '{"status":"blocked"}'), (200, "[]"),
            (307, {}), (409, {}), (500, {}), (502, {}), (504, {}),
        ):
            with self.subTest(status=status, body=str(body)[:80]):
                self.assertEqual(self.response(status, body)[0], "unknown")
        self.assertEqual(self.response(200, {"status": "blocked"}, type_="text/html")[0], "unknown")

    def test_failure_classes_and_header_sanitization(self):
        self.assertEqual(self.response(401, ""), ("auth", {}, None))
        self.assertEqual(self.response(403, ""), ("auth", {}, None))
        self.assertEqual(self.response(429, "", "Retry-After: 15\r\n"), ("retry", {}, "15"))
        self.assertEqual(self.response(429, "", "Retry-After: " + TOKEN + "\r\n"), ("retry", {}, None))
        with patch.object(flows, "_post") as post:
            for exc, category in (
                (TimeoutError, "unknown"), (ConnectionResetError, "unknown"),
                (http.client.BadStatusLine, "unknown"), (ssl.SSLError, "unknown"),
                (socket.gaierror, "retry"), (ConnectionRefusedError, "retry"),
            ):
                post.side_effect = exc(TOKEN)
                self.assertEqual(self.send(), (category, {}, None))

    def test_invalid_settings_and_body_cannot_send(self):
        for token in ("", None, "a" * 31, "*" * 40, TOKEN + "\r\nOther: header"):
            self.s.get_password.return_value = token
            self.assertEqual(self.send(), ("auth", {}, None))
        self.s.get_password.return_value = TOKEN
        for key, value in (("calling_flow_url", URL + "/test"), ("timeout_seconds", 60),
                           ("company", "other"), ("pipelines", "Liver")):
            with patch.object(self.s, key, value):
                self.assertEqual(self.send(), ("blocked", {}, None))
        for fields in ({"event_id": "other"}, {"company": "other"}, {"level": True},
                       {"consent_to_call": False}, {"patient_id": "PT"}, {"agent_id": "old"},
                       {"customer_type": "existing_patient"}, {"department": "Other"}):
            self.assertEqual(self.send(json.dumps({**json.loads(self.body), **fields})), ("blocked", {}, None))
        self.dns.assert_not_called()
        self.socket.assert_not_called()


if __name__ == "__main__":
    unittest.main()
