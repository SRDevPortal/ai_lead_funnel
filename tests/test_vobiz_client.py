"""Offline provider protocol tests. The TLS connection is replaced before any request."""
import io
import json
import sys
import unittest
from http.client import HTTPResponse
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from ai_lead_funnel import vobiz_client as client


A = "11111111-1111-4111-8111-111111111111"
B = "22222222-2222-4222-8222-222222222222"
C = "33333333-3333-4333-8333-333333333333"
CALLER, DID = "+15550100001", "+15550100002"
URL = "https://erp.example.org/api/method/transfer.answer?token=fixture"
EXIT = "https://erp.example.org/api/method/transfer.exit?token=fixture-exit"
INBOUND = dict(call_status="in-progress", call_uuid=A, direction="inbound", to=DID,
               request_uuid=A, **{"from": CALLER[1:]})
BRIDGE = dict(call_status="in-progress", call_uuid=B, direction="outbound", request_uuid=A)
CDR = dict(uuid=A, bridge_uuid=B, caller_id_number=CALLER, destination_number=DID[1:],
           call_direction="inbound", account_id="MA_TEST")
ACK = dict(api_id=C, call_uuid=A, message="call transferred")


class Settings(dict):
    enabled = 1


def response(status, body, length=None):
    body = body if isinstance(body, bytes) else json.dumps(body).encode()
    size = len(body) if length is None else length
    raw = f"HTTP/1.1 {status} Status\r\nContent-Length: {size}\r\n\r\n".encode() + body
    sock = Mock()
    sock.makefile.return_value = io.BytesIO(raw)
    reply = HTTPResponse(sock)
    reply.begin()
    return reply


class VobizClientTests(unittest.TestCase):
    def setUp(self):
        self.conf = Settings()
        self.settings = Mock()
        self.settings.get_settings.return_value = self.conf
        self.settings.get_auth_credentials.return_value = ("MA_TEST", "fixture-token")
        self.tls = Mock()
        self.connection = self.tls.return_value
        for p in (patch.dict(sys.modules, {"vobiz_click_to_call.services.settings": self.settings}),
                  patch.object(client, "HTTPSConnection", self.tls)):
            p.start()
            self.addCleanup(p.stop)

    def replies(self, *values):
        self.connection.reset_mock()
        self.connection.getresponse.side_effect = list(values)

    def resolve(self, sip_id=B):
        return client.resolve_inbound(sip_id, CALLER, DID)

    def post(self):
        return client.transfer_caller(A, URL, EXIT)

    def test_credentials_must_belong_to_this_site_and_use_the_fixed_api(self):
        self.assertTrue(client.configured())
        self.conf.enabled = 0
        self.assertFalse(client.configured())
        self.conf.enabled = 1
        for url in ("https://other.example/api/v1", "http://api.vobiz.ai/api/v1", "https://api.vobiz.ai:1234"):
            self.conf["base_url"] = url
            self.assertFalse(client.configured())
            self.assertEqual(self.post(), ("transfer_failed", "vobiz_config"))
        self.conf.clear()
        for user, token in (("", "token"), ("../../bar", "token"), ("MA_TEST", ""), ("MA_TEST", "tok\nbad")):
            self.settings.get_auth_credentials.return_value = (user, token)
            with self.assertRaisesRegex(client.Unavailable, "vobiz_config"):
                self.resolve()
        self.tls.assert_not_called()

    def test_call_identity_is_not_guessed_or_truncated(self):
        for uid in (None, "", "0" * 32, "not-a-uuid", A + "/Call", A.replace("-", ""), A + "@sip.example"):
            with self.assertRaisesRegex(client.Unavailable, "invalid_identity"):
                self.resolve(uid)
            self.assertEqual(client.transfer_caller(uid, URL, EXIT)[0], "transfer_failed")
        for number in ("", None, DID, CALLER[1:], CALLER + "/"):
            with self.assertRaisesRegex(client.Unavailable, "invalid_identity"):
                client.resolve_inbound(B, number, DID)
        self.tls.assert_not_called()

    def test_resolve_direct_attested_inbound_and_confirm_rechecks_it(self):
        self.replies(response(200, INBOUND), response(200, dict(INBOUND, call_status="ended")))
        self.assertEqual(self.resolve(A), A)
        with self.assertRaisesRegex(client.Unavailable, "call_not_live"):
            client.confirm_inbound(A, CALLER, DID, B)
        for call in self.connection.request.call_args_list:
            self.assertEqual(call.args[:3], ("GET", f"/api/v1/Account/MA_TEST/Call/{A}/?status=live", None))
        self.assertEqual(self.connection.request.call_count, 2)

    def test_caller_moved_to_new_bridge_before_transfer(self):
        self.replies(response(200, dict(INBOUND, bridge_uuid=C)))
        with self.assertRaisesRegex(client.Unavailable, "call_mismatch"):
            client.confirm_inbound(A, CALLER, DID, B)
        self.connection.request.assert_called_once()

    def test_bridge_link_requires_live_caller_proof(self):
        self.replies(response(200, BRIDGE), response(200, INBOUND), response(200, INBOUND))
        self.assertEqual(self.resolve(), A)
        self.assertIsNone(client.confirm_inbound(A, CALLER, DID, B))
        paths = [c.args[1] for c in self.connection.request.call_args_list]
        self.assertEqual(paths, [f"/api/v1/Account/MA_TEST/Call/{u}/?status=live" for u in (B, A, A)])
        for changes in ({"call_uuid": C}, {"call_status": "ringing"}, {"direction": "outbound"},
                        {"account_id": "MA_OTHER"}, {"to": "+25550100002"}, {"from": "+25550100001"},
                        {"bridge_uuid": C}, {"to": None}):
            self.replies(response(200, BRIDGE), response(200, dict(INBOUND, **changes)))
            with self.assertRaises(client.Unavailable):
                self.resolve()

    def test_live_caller_returned_by_bridge_key_still_needs_explicit_link(self):
        self.replies(response(200, dict(INBOUND, bridge_uuid=B)), response(200, INBOUND))
        self.assertEqual(self.resolve(), A)
        self.assertEqual(self.connection.request.call_count, 2)
        for row in (INBOUND, dict(INBOUND, bridge_uuid=C), dict(INBOUND, bridge_uuid=B, call_uuid=None)):
            self.replies(response(200, row))
            with self.assertRaisesRegex(client.Unavailable, "call_mismatch"):
                self.resolve()
            self.connection.request.assert_called_once()

    def test_conflicting_bridge_proofs_fail_closed(self):
        for changes in ({"parent_call_uuid": C}, {"call_uuid": C}, {"request_uuid": "bad"},
                        {"direction": "unknown"}, {"call_status": "ended"}):
            self.replies(response(200, dict(BRIDGE, **changes)))
            with self.assertRaises(client.Unavailable):
                self.resolve()
            self.assertEqual(self.connection.request.call_count, 1)

    def test_narrow_lookup_requires_matching_bridge_and_live_a_leg(self):
        self.replies(response(404, {}), response(200, {"data": [dict(CDR, bridge_uuid=C), CDR]}),
                     response(200, INBOUND))
        self.assertEqual(self.resolve(), A)
        query = urlsplit(self.connection.request.call_args_list[1].args[1])
        self.assertEqual(query.path, "/api/v1/Account/MA_TEST/cdr/search")
        self.assertEqual(parse_qs(query.query), {"from_number": [CALLER[1:]], "to_number": [DID[1:]],
                                                "call_direction": ["inbound"], "per_page": ["5"]})
        self.assertEqual(self.connection.request.call_count, 3)
        self.replies(response(200, dict(BRIDGE, request_uuid=B)), response(200, {"data": [CDR]}), response(404, {}))
        with self.assertRaisesRegex(client.Unavailable, "call_not_live"):
            self.resolve()

    def test_never_use_unlinked_stale_or_ambiguous_cdr(self):
        for rows in ([], [CDR, CDR], [dict(CDR, bridge_uuid=C)], [dict(CDR, end_time="ended")],
                     [dict(CDR, call_direction="outbound")], [dict(CDR, uuid=B)],
                     [dict(CDR, account_id="MA_OTHER")], [dict(CDR, destination_number=CALLER)],
                     [dict(CDR, caller_id_number=DID)], "invalid", [None]):
            self.replies(response(404, {}), response(200, {"data": rows}))
            with self.assertRaises(client.Unavailable):
                self.resolve()
            self.assertEqual(self.connection.request.call_count, 2)

    def test_no_live_lookups_retried_or_redirected_on_fault(self):
        for value in (response(302, {}), response(401, {}), response(429, {}), response(502, {}),
                      TimeoutError("sensitive"), response(200, b'{"x":NaN}'), response(200, b'{"x":1,"x":1}')):
            self.replies(value)
            with self.assertRaises(client.Unavailable) as ex:
                self.resolve()
            self.assertIn(ex.exception.reason, ("lookup_failed", "lookup_timeout"))
            self.assertNotIn("sensitive", str(ex.exception))
            self.assertEqual(self.connection.request.call_count, 1)
            self.connection.close.assert_called_once()

    def test_single_post_redirects_caller_to_browser_and_ai_to_exit(self):
        for status in (200, 202):
            self.replies(response(status, ACK))
            receipt = {}
            self.assertEqual(client.transfer_caller(A, URL, EXIT, receipt=receipt), ("transferred", "api_accepted"))
            self.assertEqual(receipt, {"api_id": C})
            self.connection.request.assert_called_once()
            method, path, body, headers = self.connection.request.call_args.args
            self.assertEqual((method, path), ("POST", f"/api/v1/Account/MA_TEST/Call/{A}/"))
            self.assertEqual(json.loads(body), {"legs": "both", "aleg_method": "POST", "aleg_url": URL,
                                               "bleg_method": "POST", "bleg_url": EXIT})
            self.assertEqual(headers["X-Auth-ID"], "MA_TEST")
            self.assertEqual(headers["X-Auth-Token"], "fixture-token")
            self.assertEqual(self.tls.call_args.args, ("api.vobiz.ai",))
            self.assertLessEqual(self.tls.call_args.kwargs["timeout"], 3)
            self.connection.close.assert_called_once()

    def test_failed_credential_or_bad_callback_never_posts(self):
        self.settings.get_auth_credentials.side_effect = ValueError("private")
        self.assertEqual(self.post(), ("transfer_failed", "vobiz_config"))
        self.settings.get_auth_credentials.side_effect = None
        for url in ("http://erp.example.org/answer", "https://user@erp.example.org/path", "", None,
                    URL + "\n", URL + "#wrong", "https://localhost/answer", "https://erp.example.org"):
            self.assertEqual(client.transfer_caller(A, url, EXIT)[0], "transfer_failed")
            self.assertEqual(client.transfer_caller(A, URL, url)[0], "transfer_failed")
        for bad in (URL, URL.replace("erp.example.org", "erp.example.org:443"), EXIT.replace("erp.", "other."),
                    EXIT.replace("erp.example.org", "erp.example.org:444"), EXIT.replace("erp.example.org", "127.0.0.1")):
            self.assertEqual(client.transfer_caller(A, URL, bad)[0], "transfer_failed")
        self.tls.assert_not_called()

    def test_two_different_signed_queries_allowed_on_same_path(self):
        self.replies(response(202, ACK))
        result = client.transfer_caller(A, URL, URL.replace("token=fixture", "token=fixture-exit"))
        self.assertEqual(result, ("transferred", "api_accepted"))
        self.connection.request.assert_called_once()

    def test_definite_rejection_has_distinct_outcome(self):
        for status in (400, 401, 403, 404, 422):
            self.replies(response(status, {"error": "private"}))
            self.assertEqual(self.post(), ("transfer_failed", "api_rejected"))
            self.connection.request.assert_called_once()

    def test_uncertain_delivery_does_not_retry_or_convey_success(self):
        for value in (TimeoutError("private"), response(302, ACK), response(500, ACK), response(429, {}),
                      response(202, dict(ACK, call_uuid=C)), response(202, dict(ACK, success=False)),
                      response(202, dict(ACK, message="failure")), response(202, dict(ACK, api_id=None)),
                      response(202, b"broken"), response(202, ACK, length=65536),
                      response(202, b" " * 33000 + json.dumps(ACK).encode()), response(202, [])):
            self.replies(value)
            self.assertEqual(self.post(), ("transfer_unknown", "api_unknown"))
            self.connection.request.assert_called_once()
            self.connection.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
