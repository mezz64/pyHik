"""Tests for authentication that follows what the device asks for (#174)."""

import hashlib
import logging
import re
import socket
import threading
import time
import unittest
import uuid
from base64 import b64encode
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock, patch

import requests

from pyhik import auth
from pyhik.auth import (
    AuthNegotiator, HikAuth, challenge_schemes, describe_challenge, locked_for)
from pyhik.constants import STREAM_AUTH_RETRY_INTERVAL
from pyhik.hikvision import HikCamera

USER, PASSWORD, REALM = "admin", "secret", "IP Camera(C1234)"

DEVICE_INFO = (b'<DeviceInfo xmlns="http://www.isapi.org/ver20/XMLSchema">'
               b'<deviceName>NVR</deviceName><deviceID>abc</deviceID>'
               b'<model>DS-7608NXI-I2</model><deviceType>NVR</deviceType>'
               b'</DeviceInfo>')
ALERT = (b'<EventNotificationAlert version="2.0" '
         b'xmlns="http://www.isapi.org/ver20/XMLSchema">\r\n'
         b'<eventType>videoloss</eventType>\r\n'
         b'<eventState>inactive</eventState>\r\n'
         b'</EventNotificationAlert>\r\n')
STREAM_PART = (b'--boundary\r\nContent-Type: application/xml\r\n'
               b'Content-Length: %d\r\n\r\n' % len(ALERT)) + ALERT


def _md5(text):
    return hashlib.md5(text.encode()).hexdigest()


class FakeDevice:
    """A device on a real socket that takes the schemes in `accepts`.

    Its 401s offer the schemes in `advertises`, by default the same ones.

    reboot() drops every open event stream and forgets every Digest nonce, and
    can change the schemes it takes from then on. It can also stay down for a
    number of requests, closing their connections without an answer, and then
    refuse a number of logins while it starts. `requests` lists what each
    request got: (path, scheme sent, status), with status None when it got no
    answer.

    With `nonce_uses`, it takes each Digest nonce only that many times, and
    then refuses it with a 401 that has no challenge. With `silent`, it
    refuses any credentials with a 401 that has no challenge, and gives its
    challenge only to a request without credentials. A DS-KV6113 door station
    does both.
    """

    def __init__(self, accepts, password=PASSWORD, advertises=None,
                 nonce_uses=None, silent=False):
        self.accepts = set(accepts)
        self.advertises = set(advertises) if advertises is not None else None
        self.password = password
        self.nonces = set()
        self.nonce_uses = nonce_uses
        self.uses = {}
        self.silent = silent
        self.requests = []
        self.generation = 0
        self.down = 0
        self.refusing = 0
        self.refusal_body = None
        self.stopping = False
        device = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_GET(self):
                device.handle(self)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.url = "http://127.0.0.1:%d" % self.port
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.stopping = True
        self.server.shutdown()
        self.server.server_close()

    def reboot(self, accepts=None, down=0, refusing=0):
        if accepts is not None:
            self.accepts = set(accepts)
            self.advertises = None
        self.down = down
        self.refusing = refusing
        self.nonces.clear()
        self.generation += 1

    def scheme_of(self, handler):
        """The scheme a request used, and whether it was accepted."""
        header = handler.headers.get("Authorization", "")
        if header.startswith("Basic "):
            good = b64encode(("%s:%s" % (USER, self.password)).encode()).decode()
            return "basic", "basic" in self.accepts and header[6:] == good
        if header.startswith("Digest "):
            fields = dict(re.findall(r'(\w+)="?([^",]+)"?', header[7:]))
            if "digest" not in self.accepts or fields.get("nonce") not in self.nonces:
                return "digest", False
            ha1 = _md5("%s:%s:%s" % (USER, REALM, self.password))
            ha2 = _md5("%s:%s" % (handler.command, fields["uri"]))
            expected = _md5(":".join((ha1, fields["nonce"], fields["nc"],
                                      fields["cnonce"], fields["qop"], ha2)))
            if fields.get("response") != expected:
                return "digest", False
            uses = self.uses.get(fields["nonce"], 0) + 1
            self.uses[fields["nonce"]] = uses
            if self.nonce_uses is not None and uses > self.nonce_uses:
                return "digest", "used up"
            return "digest", True
        return None, False

    def handle(self, handler):
        scheme, accepted = self.scheme_of(handler)
        if self.down:
            self.down -= 1
            self.requests.append((handler.path, scheme, None))
            handler.close_connection = True
            handler.connection.shutdown(socket.SHUT_RDWR)
            return
        if accepted is True and self.refusing:
            self.refusing -= 1
            accepted = False
        used_up = accepted == "used up"
        accepted = accepted is True
        self.requests.append((handler.path, scheme, 200 if accepted else 401))
        if used_up or (not accepted and self.silent and scheme is not None):
            body = (b'<ResponseStatus><statusCode>4</statusCode>'
                    b'<subStatusCode>badAuthorization</subStatusCode>'
                    b'</ResponseStatus>')
            handler.send_response(401)
            handler.send_header("Content-Length", str(len(body)))
            handler.end_headers()
            handler.wfile.write(body)
            return
        if not accepted:
            challenges = []
            offered = self.advertises if self.advertises is not None else self.accepts
            if "digest" in offered:
                nonce = uuid.uuid4().hex
                self.nonces.add(nonce)
                challenges.append('Digest qop="auth", realm="%s", nonce="%s", '
                                  'stale="FALSE"' % (REALM, nonce))
            if "basic" in offered:
                challenges.append('Basic realm="%s"' % REALM)
            body = self.refusal_body or b"<html>401</html>"
            handler.send_response(401)
            for challenge in challenges:
                handler.send_header("WWW-Authenticate", challenge)
            handler.send_header("Content-Length", str(len(body)))
            handler.end_headers()
            handler.wfile.write(body)
            return
        if handler.path.endswith("alertStream"):
            self.stream(handler)
            return
        if handler.path.endswith("deviceInfo") or handler.path == "/protected":
            body = DEVICE_INFO
            handler.send_response(200)
        else:
            body = b"not found"
            handler.send_response(404)
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)

    def stream(self, handler):
        """An event stream that lasts until the device reboots or stops."""
        generation = self.generation
        handler.send_response(200)
        handler.send_header("Content-Type", "multipart/mixed; boundary=boundary")
        handler.send_header("Connection", "close")
        handler.end_headers()
        handler.close_connection = True
        try:
            while self.generation == generation and not self.stopping:
                handler.wfile.write(STREAM_PART)
                handler.wfile.flush()
                time.sleep(0.05)
        except OSError:
            pass

    def schemes_sent(self, path):
        return [(scheme, status) for sent, scheme, status in self.requests
                if sent == path]


class ChallengeSchemesTestCase(unittest.TestCase):
    def test_schemes_in_a_header(self):
        for header, schemes in (
                ('Digest qop="auth", realm="IP Camera(C1234)", nonce="abc"', {"digest"}),
                ('Basic realm="DS-7608NXI-I2"', {"basic"}),
                ('Digest realm="a", nonce="b", Basic realm="a"', {"digest", "basic"}),
                ('digest realm="a"', {"digest"}),
                # A comma inside a quoted value does not start a challenge.
                ('Digest realm="Camera, basic one", nonce="b"', {"digest"}),
                ('Negotiate', set()),
                ('', set()),
                (None, set())):
            with self.subTest(header):
                self.assertEqual(challenge_schemes(header), schemes)


LOCKED = (b'<?xml version="1.0" encoding="UTF-8"?>\n'
          b'<userCheck version="2.0" xmlns="http://www.hikvision.com/ver20/XMLSchema">\n'
          b'<statusValue>401</statusValue>\n<statusString>Unauthorized</statusString>\n'
          b'<lockStatus>lock</lockStatus>\n<unlockTime>%d</unlockTime>\n'
          b'<retryLoginTime>0</retryLoginTime>\n</userCheck>\n')


class LockedForTestCase(unittest.TestCase):
    def test_bodies(self):
        for body, seconds in (
                (LOCKED % 1795, 1795),
                (b"<hik:userCheck><hik:lockStatus>lock</hik:lockStatus>"
                 b"<hik:unlockTime>60</hik:unlockTime></hik:userCheck>", 60),
                # Locked, but for how long is not said.
                (b"<userCheck><lockStatus>lock</lockStatus></userCheck>", 0),
                (b"<userCheck><lockStatus>unlock</lockStatus><unlockTime>0</unlockTime>"
                 b"<retryLoginTime>4</retryLoginTime></userCheck>", None),
                (b"<html><h2>Access Error: 401 -- Unauthorized</h2></html>", None),
                (b"", None),
                (None, None)):
            with self.subTest(body):
                self.assertEqual(locked_for(body), seconds)


class DescribeChallengeTestCase(unittest.TestCase):
    def test_the_nonces_are_left_out(self):
        described = describe_challenge(
            'Digest qop="auth", realm="DS-2CD3132-I", nonce="4e6a5a3", '
            'opaque="77ab", stale="TRUE", Basic realm="DS-2CD3132-I"')

        self.assertNotIn("4e6a5a3", described)
        self.assertNotIn("77ab", described)
        self.assertEqual(
            described,
            'Digest qop="auth", realm="DS-2CD3132-I", nonce="…", '
            'opaque="…", stale="TRUE", Basic realm="DS-2CD3132-I"')

    def test_an_unquoted_nonce_is_left_out_too(self):
        self.assertEqual(describe_challenge('Digest nonce=abc, stale=TRUE'),
                         'Digest nonce="…", stale=TRUE')

    def test_no_challenge(self):
        for header in ("", None):
            with self.subTest(header):
                self.assertEqual(describe_challenge(header), "<no challenge>")


class AuthNegotiatorTestCase(unittest.TestCase):
    def test_starts_with_basic(self):
        self.assertEqual(AuthNegotiator().scheme, auth.BASIC)

    def test_moves_to_the_scheme_the_device_asks_for(self):
        negotiator = AuthNegotiator()
        self.assertTrue(negotiator.on_unauthorized('Digest realm="a", nonce="b"'))
        self.assertEqual(negotiator.scheme, auth.DIGEST)
        self.assertTrue(negotiator.on_unauthorized('Basic realm="a"'))
        self.assertEqual(negotiator.scheme, auth.BASIC)

    def test_prefers_digest_when_both_are_offered(self):
        """A device can advertise Basic and still refuse it, so a refused
        Basic moves to Digest when the device offers both."""
        negotiator = AuthNegotiator()
        self.assertTrue(negotiator.on_unauthorized('Basic realm="a", Digest nonce="b"'))
        self.assertEqual(negotiator.scheme, auth.DIGEST)

    def test_a_refusal_of_the_scheme_sent_is_not_retried(self):
        """The device asks for the scheme that was sent: the credentials were
        refused, and sending them again would not help."""
        for scheme, header in ((auth.BASIC, 'Basic realm="a"'),
                               (auth.DIGEST, 'Digest realm="a", nonce="b"'),
                               (auth.DIGEST, 'Basic realm="a", Digest nonce="b"')):
            with self.subTest(scheme=scheme, header=header):
                negotiator = AuthNegotiator(scheme)
                self.assertFalse(negotiator.on_unauthorized(header))
                self.assertEqual(negotiator.scheme, scheme)

    def test_a_refusal_of_a_scheme_already_left_is_retried(self):
        """Another thread's 401 moved to Digest while this Basic request was
        out: the device asks for the scheme now in use, not the one sent."""
        negotiator = AuthNegotiator(auth.DIGEST)
        self.assertTrue(negotiator.on_unauthorized('Digest realm="a", nonce="b"',
                                                   sent=auth.BASIC))
        self.assertEqual(negotiator.scheme, auth.DIGEST)
        self.assertFalse(negotiator.on_unauthorized('Digest realm="a", nonce="b"',
                                                    sent=auth.DIGEST))

    def test_a_401_without_a_usable_challenge_changes_nothing(self):
        for header in ("", "Negotiate", None):
            with self.subTest(header):
                negotiator = AuthNegotiator()
                self.assertFalse(negotiator.on_unauthorized(header))
                self.assertEqual(negotiator.scheme, auth.BASIC)


class HikAuthTestCase(unittest.TestCase):
    """HikAuth on a real requests session against a device on a socket."""

    def device(self, accepts, password=PASSWORD):
        device = FakeDevice(accepts, password)
        self.addCleanup(device.close)
        return device

    @staticmethod
    def session(hik_auth=None):
        session = requests.Session()
        session.auth = hik_auth or HikAuth(USER, PASSWORD)
        return session

    def test_a_device_that_takes_basic_gets_basic(self):
        device = self.device({"basic", "digest"})
        session = self.session()

        for _ in range(2):
            self.assertEqual(session.get(device.url + "/protected", timeout=5).status_code, 200)

        self.assertEqual(device.schemes_sent("/protected"),
                         [("basic", 200), ("basic", 200)])

    def test_a_device_that_asks_for_digest_gets_it(self):
        device = self.device({"digest"})
        session = self.session()

        for _ in range(2):
            self.assertEqual(session.get(device.url + "/protected", timeout=5).status_code, 200)

        # One Basic attempt, then Digest from the first challenge on.
        self.assertEqual(device.schemes_sent("/protected"),
                         [("basic", 401), ("digest", 200), ("digest", 200)])

    def test_a_device_that_offers_both_but_refuses_basic_gets_digest(self):
        device = FakeDevice({"digest"}, advertises={"basic", "digest"})
        self.addCleanup(device.close)
        session = self.session()

        self.assertEqual(session.get(device.url + "/protected", timeout=5).status_code, 200)
        self.assertEqual(device.schemes_sent("/protected"),
                         [("basic", 401), ("digest", 200)])

    def test_basic_moves_to_digest_after_a_reboot(self):
        """#174: the device took Basic, and asks for Digest after a reboot."""
        device = self.device({"basic"})
        session = self.session()
        self.assertEqual(session.get(device.url + "/protected", timeout=5).status_code, 200)

        device.reboot(accepts={"digest"})

        self.assertEqual(session.get(device.url + "/protected", timeout=5).status_code, 200)
        self.assertEqual(device.schemes_sent("/protected"),
                         [("basic", 200), ("basic", 401), ("digest", 200)])

    def test_digest_survives_a_reboot(self):
        """The device forgets its nonces; requests answers the new challenge."""
        device = self.device({"digest"})
        session = self.session()
        session.get(device.url + "/protected", timeout=5)

        device.reboot()

        self.assertEqual(session.get(device.url + "/protected", timeout=5).status_code, 200)
        self.assertEqual(device.schemes_sent("/protected")[-2:],
                         [("digest", 401), ("digest", 200)])

    def test_digest_moves_back_to_basic(self):
        device = self.device({"digest"})
        session = self.session()
        session.get(device.url + "/protected", timeout=5)

        device.reboot(accepts={"basic"})

        self.assertEqual(session.get(device.url + "/protected", timeout=5).status_code, 200)
        self.assertEqual(device.schemes_sent("/protected")[-2:],
                         [("digest", 401), ("basic", 200)])

    def test_wrong_credentials_are_not_retried_in_a_loop(self):
        """A refusal ends after one try in each scheme, so that a wrong
        password does not count against the account again and again (#158).
        Later requests stay with Digest: requests sends it with the last nonce,
        then answers the new challenge once, as it always has."""
        device = self.device({"digest"}, password="other")
        session = self.session()

        response = session.get(device.url + "/protected", timeout=5)

        self.assertEqual(response.status_code, 401)
        self.assertEqual(device.schemes_sent("/protected"),
                         [("basic", 401), ("digest", 401)])

        session.get(device.url + "/protected", timeout=5)
        self.assertEqual(device.schemes_sent("/protected")[2:],
                         [("digest", 401), ("digest", 401)])

    def test_a_refusal_is_logged_without_the_nonces(self):
        """Each 401 of a refused request is logged at debug level, so that
        a log says what the device answered."""
        device = self.device({"digest"}, password="other")
        session = self.session()

        with self.assertLogs("pyhik.auth", level=logging.DEBUG) as logs:
            session.get(device.url + "/protected", timeout=5)

        refusals = [line for line in logs.output if "got 401" in line]
        self.assertEqual(len(refusals), 2)
        self.assertIn("GET /protected got 401 after Basic", refusals[0])
        self.assertIn("GET /protected got 401 after Digest", refusals[1])
        self.assertIn('nonce="…"', refusals[1])
        for nonce in device.nonces:
            self.assertNotIn(nonce, "\n".join(logs.output))

    def test_sessions_that_share_it_agree_on_the_scheme(self):
        device = self.device({"digest"})
        shared = HikAuth(USER, PASSWORD)
        first, second = self.session(shared), self.session(shared)

        first.get(device.url + "/protected", timeout=5)
        second.get(device.url + "/protected", timeout=5)

        # The second session starts with Digest, and in the same thread it
        # even reuses the first one's nonce.
        self.assertEqual(device.schemes_sent("/protected"),
                         [("basic", 401), ("digest", 200), ("digest", 200)])

    def test_a_streamed_request_keeps_streaming_after_the_switch(self):
        device = self.device({"digest"})
        session = self.session()

        with session.get(device.url + "/ISAPI/Event/notification/alertStream",
                         stream=True, timeout=5) as response:
            self.assertEqual(response.status_code, 200)
            self.assertIn(b"EventNotificationAlert", response.raw.read(200))
        device.reboot()

    def test_a_used_up_nonce_is_replaced(self):
        """A device that takes each nonce twice, then refuses it with no new
        challenge: the session asks for a new nonce instead of keeping the
        refused one for good."""
        device = FakeDevice({"digest"}, nonce_uses=2)
        self.addCleanup(device.close)
        session = self.session()

        for _ in range(5):
            self.assertEqual(session.get(device.url + "/protected", timeout=5).status_code, 200)

        self.assertEqual(device.schemes_sent("/protected"), [
            ("basic", 401), ("digest", 200), ("digest", 200),
            ("digest", 401), (None, 401), ("digest", 200),
            ("digest", 200),
            ("digest", 401), (None, 401), ("digest", 200)])

    def test_a_used_up_nonce_is_replaced_on_a_streamed_request(self):
        device = FakeDevice({"digest"}, nonce_uses=1)
        self.addCleanup(device.close)
        session = self.session()
        session.get(device.url + "/protected", timeout=5)

        with session.get(device.url + "/ISAPI/Event/notification/alertStream",
                         stream=True, timeout=5) as response:
            self.assertEqual(response.status_code, 200)
            self.assertIn(b"EventNotificationAlert", response.raw.read(200))
        device.reboot()

    def test_a_wrong_password_does_not_ask_for_new_nonces(self):
        """A refusal without a challenge only counts as a used-up nonce when
        the device took that nonce before. A wrong password never is."""
        device = FakeDevice({"digest"}, password="other", nonce_uses=2)
        self.addCleanup(device.close)
        session = self.session()

        for _ in range(2):
            self.assertEqual(session.get(device.url + "/protected", timeout=5).status_code, 401)

        self.assertNotIn((None, 401), device.schemes_sent("/protected")[1:])

    def test_a_device_that_refuses_basic_silently_gets_digest(self):
        """A 401 to Basic that offers nothing: the session asks for a Digest
        challenge without credentials, then stays with Digest."""
        device = FakeDevice({"digest"}, silent=True, nonce_uses=2)
        self.addCleanup(device.close)
        session = self.session()

        for _ in range(4):
            self.assertEqual(session.get(device.url + "/protected", timeout=5).status_code, 200)

        self.assertEqual(device.schemes_sent("/protected"), [
            ("basic", 401), (None, 401), ("digest", 200), ("digest", 200),
            ("digest", 401), (None, 401), ("digest", 200), ("digest", 200)])

    def test_a_wrong_password_on_a_silent_device_is_tried_once_per_scheme(self):
        device = FakeDevice({"digest"}, password="other", silent=True)
        self.addCleanup(device.close)
        session = self.session()

        self.assertEqual(session.get(device.url + "/protected", timeout=5).status_code, 401)
        self.assertEqual(device.schemes_sent("/protected"),
                         [("basic", 401), (None, 401), ("digest", 401)])

        self.assertEqual(session.get(device.url + "/protected", timeout=5).status_code, 401)
        self.assertEqual(device.schemes_sent("/protected")[3:], [("digest", 401)])

    def test_a_used_up_nonce_is_logged(self):
        device = FakeDevice({"digest"}, nonce_uses=1)
        self.addCleanup(device.close)
        session = self.session()
        session.get(device.url + "/protected", timeout=5)

        with self.assertLogs("pyhik.auth", level=logging.DEBUG) as logs:
            session.get(device.url + "/protected", timeout=5)

        self.assertTrue(any("refused a nonce it took before" in line
                            for line in logs.output))
        for nonce in device.nonces:
            self.assertNotIn(nonce, "\n".join(logs.output))

    def test_two_threads_can_replace_a_used_up_nonce_at_once(self):
        """Two sessions share one HikAuth, as in HikCamera. B replaces the
        Digest state while A's request for a new challenge is out: A still
        answers its challenge with the state it set up itself."""
        device = FakeDevice({"digest"}, nonce_uses=1)
        self.addCleanup(device.close)
        shared = HikAuth(USER, PASSWORD)
        one_at_a_time = threading.Lock()
        both_have_a_nonce = threading.Barrier(2, timeout=5)
        a_is_asking, b_is_asking = threading.Event(), threading.Event()
        second_request = threading.local()
        results = {}
        send = requests.adapters.HTTPAdapter.send

        def ordered_send(adapter, request, **kwargs):
            name = threading.current_thread().name
            asking = "Authorization" not in request.headers
            if getattr(second_request, "started", False):
                if name == "B" and not asking:
                    # Hold B's old nonce until A has replaced the state.
                    a_is_asking.wait(5)
                elif name == "B":
                    b_is_asking.set()
                elif asking:
                    a_is_asking.set()
                    response = send(adapter, request, **kwargs)
                    # B has replaced the state too by the time it asks.
                    results["overlapped"] = b_is_asking.wait(5)
                    return response
            return send(adapter, request, **kwargs)

        def work():
            name = threading.current_thread().name
            try:
                with requests.Session() as session:
                    session.auth = shared
                    with one_at_a_time:
                        first = session.get(device.url + "/protected", timeout=5)
                    both_have_a_nonce.wait()
                    second_request.started = True
                    second = session.get(device.url + "/protected", timeout=5)
                results[name] = [first.status_code, second.status_code]
            except Exception as err:  # pylint: disable=broad-except
                results[name] = err

        threads = [threading.Thread(target=work, name=name, daemon=True) for name in "AB"]
        with patch.object(requests.adapters.HTTPAdapter, "send", ordered_send):
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(15)

        self.assertEqual(results, {"overlapped": True, "A": [200, 200], "B": [200, 200]})

    @staticmethod
    def _first_requests_that_cross(device):
        """Two sessions share one HikAuth, as in HikCamera. B's first request
        goes out with Basic, and is answered only after A's first request has
        moved the shared negotiator to Digest."""
        shared = HikAuth(USER, PASSWORD)
        b_is_out, a_is_done = threading.Event(), threading.Event()
        results = {}
        send = requests.adapters.HTTPAdapter.send

        def ordered_send(adapter, request, **kwargs):
            if threading.current_thread().name == "B" and not b_is_out.is_set():
                b_is_out.set()
                a_is_done.wait(5)
            return send(adapter, request, **kwargs)

        def work():
            name = threading.current_thread().name
            try:
                with requests.Session() as session:
                    session.auth = shared
                    results[name] = session.get(device.url + "/protected",
                                                timeout=5).status_code
            except Exception as err:  # pylint: disable=broad-except
                results[name] = err
            finally:
                if name == "A":
                    a_is_done.set()

        b = threading.Thread(target=work, name="B", daemon=True)
        a = threading.Thread(target=work, name="A", daemon=True)
        with patch.object(requests.adapters.HTTPAdapter, "send", ordered_send):
            b.start()
            b_is_out.wait(5)
            a.start()
            a.join(10)
            b.join(10)
        return results

    def test_a_basic_request_refused_after_the_move_to_digest_is_retried(self):
        """B's 401 asks for Digest, the scheme A already moved to. B sends
        Digest too, instead of returning the 401 with the right password."""
        device = self.device({"digest"})

        self.assertEqual(self._first_requests_that_cross(device), {"A": 200, "B": 200})
        self.assertEqual(device.schemes_sent("/protected"), [
            ("basic", 401), ("digest", 200),
            ("basic", 401), ("digest", 200)])

    def test_a_basic_request_refused_silently_after_the_move_is_retried(self):
        device = FakeDevice({"digest"}, silent=True)
        self.addCleanup(device.close)

        self.assertEqual(self._first_requests_that_cross(device), {"A": 200, "B": 200})
        self.assertEqual(device.schemes_sent("/protected"), [
            ("basic", 401), (None, 401), ("digest", 200),
            ("basic", 401), (None, 401), ("digest", 200)])


class FastEvent(threading.Event):
    """A kill event whose waits are cut short, and noted."""

    def __init__(self):
        super().__init__()
        self.waits = []

    def wait(self, timeout=None):
        if timeout is not None:
            self.waits.append(timeout)
            timeout = min(timeout, 0.01)
        return super().wait(timeout)


class StreamAfterRebootTestCase(unittest.TestCase):
    """#174 end to end: HikCamera's own event stream across a reboot."""

    def start_stream(self, device, kill=None):
        camera = HikCamera(host="http://127.0.0.1", port=device.port,
                           usr=USER, pwd=PASSWORD)
        camera.watchdog = MagicMock()
        kill = kill or threading.Event()
        thread = threading.Thread(target=camera.alert_stream,
                                  args=(threading.Event(), kill), daemon=True)

        def stop():
            kill.set()
            device.reboot()
            thread.join(10)
        self.addCleanup(stop)
        thread.start()
        self.assertTrue(wait_for(lambda: camera.stream_connected))
        return camera

    def test_digest_comes_back_after_a_device_refuses_logins_while_it_starts(self):
        """The device is unreachable for a while, then refuses the right
        credentials until it has finished starting. That is not taken for
        refused credentials, and the stream comes back at once."""
        device = FakeDevice({"digest"})
        self.addCleanup(device.close)
        kill = FastEvent()
        path = "/ISAPI/Event/notification/alertStream"

        camera = self.start_stream(device, kill)
        connections = len(device.schemes_sent(path))

        with self.assertNoLogs("pyhik.hikvision", level=logging.ERROR):
            device.reboot(down=2, refusing=3)
            self.assertTrue(wait_for(lambda: device.schemes_sent(path)[-1:] == [("digest", 200)]
                                     and len(device.schemes_sent(path)) > connections))

        self.assertTrue(wait_for(lambda: camera.stream_connected))
        self.assertFalse(camera.stream_auth_failed)
        self.assertNotIn(STREAM_AUTH_RETRY_INTERVAL, kill.waits)
        after = device.schemes_sent(path)[connections:]
        self.assertEqual(after[:2], [("digest", None), ("digest", None)])
        self.assertEqual(after.count(("digest", 401)), 4)

    def test_a_lockout_is_waited_out(self):
        device = FakeDevice({"digest"})
        self.addCleanup(device.close)
        kill = FastEvent()
        camera = self.start_stream(device, kill)

        with self.assertLogs("pyhik.hikvision", level=logging.WARNING) as logs:
            device.refusal_body = LOCKED % 300
            device.reboot(refusing=1000)
            self.assertTrue(wait_for(lambda: 300 in kill.waits))

        self.assertTrue(any("locked out" in line for line in logs.output))
        self.assertFalse(camera.stream_auth_failed)

    def test_the_stream_reconnects_when_the_device_asks_for_digest_after_a_reboot(self):
        device = FakeDevice({"basic"})
        self.addCleanup(device.close)
        camera = HikCamera(host="http://127.0.0.1", port=device.port,
                           usr=USER, pwd=PASSWORD)
        camera.watchdog = MagicMock()
        kill = threading.Event()
        thread = threading.Thread(target=camera.alert_stream,
                                  args=(threading.Event(), kill), daemon=True)

        def stop():
            kill.set()
            device.reboot()
            thread.join(10)
        self.addCleanup(stop)

        with self.assertNoLogs("pyhik.hikvision", level=logging.WARNING):
            thread.start()
            self.assertTrue(wait_for(lambda: camera.stream_connected))

            device.reboot(accepts={"digest"})
            # The stream drops, and the camera reconnects at once.
            self.assertTrue(wait_for(lambda: device.schemes_sent(
                "/ISAPI/Event/notification/alertStream")[-1:] == [("digest", 200)]))

        self.assertTrue(camera.stream_connected)
        self.assertFalse(camera.stream_auth_failed)
        self.assertEqual(device.schemes_sent("/ISAPI/Event/notification/alertStream"),
                         [("basic", 200), ("basic", 401), ("digest", 200)])


def wait_for(condition, timeout=5.0):
    """Whether `condition` becomes true within `timeout` seconds."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return condition()


if __name__ == "__main__":
    unittest.main()
