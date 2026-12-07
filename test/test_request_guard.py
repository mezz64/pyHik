"""The request guard: no request is sent once it raises.

These run the real ISAPIClient against a fake session, so every request that
would reach the device is counted.
"""

from pathlib import Path
import unittest
from unittest.mock import MagicMock

from requests.auth import HTTPDigestAuth

from pyhik.isapi import (
    HTTPMethod,
    ISAPIAuthError,
    ISAPIClient,
    ISAPIError,
)

FIXTURES = Path(__file__).parent / "fixtures"
CAPS = (FIXTURES / "image_capabilities_fixed_basic-DS-2CD2385G1.xml").read_bytes()
VALUES = (FIXTURES / "image_values_fixed_basic-DS-2CD2385G1.xml").read_bytes()
IMAGE = "/ISAPI/Image/channels/1"


def response(status, content=b""):
    resp = MagicMock()
    resp.status_code = status
    resp.ok = status < 400
    resp.content = content
    resp.text = content.decode()
    resp.headers = {"content-type": "application/xml"}
    return resp


class Rejection:
    """A guard that raises once the credentials are known to be rejected."""

    def __init__(self):
        self.rejected = False
        self.calls = 0

    def __call__(self):
        self.calls += 1
        if self.rejected:
            raise ISAPIAuthError("The device rejected the credentials", 401)


def client_with(guard, sent):
    """Return a client whose requests are recorded in ``sent``, auth detected."""
    client = ISAPIClient(
        host="192.168.1.100", username="admin", password="pw", request_guard=guard
    )
    client._auth = MagicMock()
    client._session = MagicMock()

    def request(method, url, **kwargs):
        sent.append((method, url))
        path = url.split("192.168.1.100:80", 1)[1]
        return response(200, CAPS if path.endswith("/capabilities") else VALUES)

    client._session.request.side_effect = request
    return client


class TestRequestGuard(unittest.TestCase):
    def test_a_guard_that_does_not_raise_changes_nothing(self):
        sent = []
        guard = Rejection()
        settings = client_with(guard, sent).get_image_settings()
        self.assertTrue(settings)
        self.assertEqual(len(sent), 2)
        self.assertEqual(guard.calls, 2)

    def test_a_rejection_between_the_requests_of_one_method(self):
        # get_image_settings() sends two GETs: the rejection is noticed elsewhere,
        # by the alert stream for one, while the first is answered.
        sent = []
        guard = Rejection()
        client = client_with(guard, sent)
        answer = client._session.request.side_effect

        def first_then_rejected(method, url, **kwargs):
            guard.rejected = True
            return answer(method, url, **kwargs)

        client._session.request.side_effect = first_then_rejected
        with self.assertRaises(ISAPIAuthError) as raised:
            client.get_image_settings()
        self.assertEqual(raised.exception.status_code, 401)
        self.assertEqual(sent, [("GET", f"http://192.168.1.100:80{IMAGE}/capabilities")])

    def test_a_guard_set_later_stops_the_next_request(self):
        sent = []
        client = client_with(None, sent)
        client.get_image_values()
        guard = Rejection()
        guard.rejected = True
        client.request_guard = guard
        with self.assertRaises(ISAPIAuthError):
            client.get_image_values()
        self.assertEqual(len(sent), 1)
        # Cleared, the requests go out again.
        client.request_guard = None
        client.get_image_values()
        self.assertEqual(len(sent), 2)

    def test_request_is_guarded_too(self):
        guard = Rejection()
        guard.rejected = True
        client = ISAPIClient(
            host="192.168.1.100", username="admin", password="pw", request_guard=guard
        )
        client._auth = MagicMock()
        client._session = MagicMock()
        with self.assertRaises(ISAPIAuthError):
            client.request(HTTPMethod.GET, "/ISAPI/System/deviceInfo")
        with self.assertRaises(ISAPIAuthError):
            client.request(HTTPMethod.PUT, IMAGE, data={"ImageChannel": {}})
        client._session.get.assert_not_called()
        client._session.put.assert_not_called()

    def test_the_detection_of_the_authentication_is_guarded(self):
        # The first request checks Digest authentication with the credentials.
        guard = Rejection()
        guard.rejected = True
        client = ISAPIClient(
            host="192.168.1.100", username="admin", password="pw", request_guard=guard
        )
        client._session = MagicMock()
        with self.assertRaises(ISAPIAuthError):
            client.request_raw("GET", IMAGE)
        client._session.get.assert_not_called()
        client._session.request.assert_not_called()
        # Not settled on Basic by a check that was never sent.
        self.assertIsNone(client._auth)

    def test_the_retry_after_a_401_is_guarded(self):
        # request_raw() retries a 401 once with Digest, after checking that the
        # device accepts it: neither is sent once the guard raises.
        guard = Rejection()
        client = ISAPIClient(
            host="192.168.1.100", username="admin", password="pw", request_guard=guard
        )
        client._auth = MagicMock()
        client._session = MagicMock()

        def rejected(method, url, **kwargs):
            guard.rejected = True
            return response(401)

        client._session.request.side_effect = rejected
        with self.assertRaises(ISAPIAuthError):
            client.request_raw("GET", IMAGE)
        self.assertEqual(client._session.request.call_count, 1)
        client._session.get.assert_not_called()

    def test_without_a_guard_the_retry_after_a_401_still_happens(self):
        client = ISAPIClient(host="192.168.1.100", username="admin", password="pw")
        client._auth = MagicMock()
        client._session = MagicMock()
        client._session.request.side_effect = [response(401), response(200, VALUES)]
        client._session.get.return_value = response(200)
        self.assertEqual(client.request_raw("GET", IMAGE).status_code, 200)
        self.assertIsInstance(client._auth, HTTPDigestAuth)
        self.assertEqual(client._session.request.call_count, 2)

    def test_what_the_guard_raises_reaches_the_caller(self):
        class Stop(ISAPIError):
            pass

        def guard():
            raise Stop("stopped")

        sent = []
        with self.assertRaises(Stop):
            client_with(guard, sent).get_image_values()
        self.assertEqual(sent, [])


if __name__ == "__main__":
    unittest.main()
