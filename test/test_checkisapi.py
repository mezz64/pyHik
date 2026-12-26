#!/usr/bin/env python3
"""Tests for pyhik.checkisapi, the live check run by hand against a real device."""

from http.server import BaseHTTPRequestHandler, HTTPServer
import logging
from pathlib import Path
import re
import requests
import threading
import unittest
from unittest.mock import MagicMock, patch
from urllib.parse import urlparse

from pyhik import __main__ as pyhik_main
from pyhik import checkisapi
from pyhik.image import ImageSetting, ImageSettingType as T
from pyhik.isapi import (
    ISAPIAuthError, ISAPIClient, ISAPIConnectionError, ISAPIError, ISAPINotFoundError, RawResponse,
)
from test.test_image_write import CAPS, FakeCamera, VALUES as DOCUMENT, get_text

CHANNELS = (Path(__file__).parent / "fixtures" / "devices" / "DS-2CD2385G1-firmware-unknown" / "image_channels_list_fixed_basic-DS-2CD2385G1.xml").read_bytes()
DEVICE_INFO = (
    b'<DeviceInfo version="2.0" xmlns="http://www.hikvision.com/ver20/XMLSchema">'
    b"<model>DS-2CD2385G1-I</model><deviceType>IPCamera</deviceType>"
    b"<firmwareVersion>V5.6.5</firmwareVersion></DeviceInfo>"
)
BLC_ON = "<enabled>true</enabled>\n<BLCMode>AUTO</BLCMode>\n</BLC>"
BLC_OFF = "<enabled>false</enabled>\n</BLC>"

E503 = ISAPIError("Request failed with status 503", 503, "serviceUnavailable")
E400 = ISAPIError("bad", 400, "badXmlContent")
E401 = ISAPIAuthError("Invalid credentials", 401)
E403 = ISAPIAuthError("Insufficient permissions", 403)
NO_CONNECTION = ISAPIConnectionError("Cannot connect to 192.168.1.100")


class FakeDetect:
    """Answers the calls detect_proxy and _device_line make."""

    def __init__(self, device_type, camera, proxy):
        self.device_type, self.camera, self.proxy = device_type, camera, proxy
        self.calls = []

    def get_device_info(self):
        self.calls.append("deviceInfo")
        if isinstance(self.device_type, Exception):
            raise self.device_type
        return {"model": "M", "deviceType": self.device_type, "firmwareVersion": "V1"}

    def get_image_channels(self, proxy=False):
        self.calls.append(proxy)
        answer = self.proxy if proxy else self.camera
        if isinstance(answer, Exception):
            raise answer
        return answer


class TestDetectProxy(unittest.TestCase):
    def detect(self, client, flag=None):
        lines = []
        device_type = checkisapi._device_line(client, lines.append) if flag is None else None
        found = {}
        proxy = checkisapi.detect_proxy(client, flag, lines.append, device_type, found)
        return proxy, found.get("channels")

    def test_decisions(self):
        cases = (
            ("type unreadable, camera 503, proxy lists", FakeDetect(E503, E503, [1]), None, (True, [1])),
            ("type unreadable, camera 400, proxy lists", FakeDetect(E503, E400, [1]), None, (True, [1])),
            ("type unreadable, camera works", FakeDetect(E503, [1], E503), None, (False, [1])),
            ("type unreadable (no connection), camera works", FakeDetect(NO_CONNECTION, [1], E503), None, (False, [1])),
            ("type not permitted (403), camera works", FakeDetect(E403, [1], E503), None, (False, [1])),
            ("type not permitted (403), camera 503, proxy lists", FakeDetect(E403, E503, [1]), None, (True, [1])),
            ("type unreadable, both fail", FakeDetect(E503, E503, E503), None, (False, None)),
            ("type unreadable, camera fails, proxy lists none", FakeDetect(E503, E503, []), None, (False, None)),
            ("type IPC, camera 503, proxy lists", FakeDetect("IPC", E503, [1]), None, (True, [1])),
            ("type IPC, camera works", FakeDetect("IPC", [1], [1]), None, (False, [1])),
            ("type NVR", FakeDetect("NVR", E503, [1]), None, (True, None)),
            ("type DVR", FakeDetect("dvr", E503, [1]), None, (True, None)),
            ("--no-proxy wins", FakeDetect("NVR", E503, [1]), False, (False, None)),
            ("--proxy wins", FakeDetect("IPC", [1], E503), True, (True, None)),
        )
        for name, client, flag, expected in cases:
            with self.subTest(name):
                self.assertEqual(self.detect(client, flag), expected)

    def test_the_device_type_is_asked_when_not_given(self):
        """As python -m pyhik.dump calls it: detect_proxy(client, None, out)."""
        cases = (
            ("IPC, camera works", FakeDetect("IPC", [1], E503), False),
            ("NVR", FakeDetect("NVR", E503, [1]), True),
            ("unreadable, proxy lists", FakeDetect(E503, E503, [1]), True),
            ("not permitted (403), camera works", FakeDetect(E403, [1], E503), False),
        )
        for name, client, expected in cases:
            with self.subTest(name):
                client.get_device_type = lambda c=client: c.get_device_info()["deviceType"]
                lines = []
                self.assertIs(checkisapi.detect_proxy(client, None, lines.append), expected)
                self.assertEqual(client.calls.count("deviceInfo"), 1)
        client = FakeDetect(E401, [1], [1])
        client.get_device_type = lambda: client.get_device_info()["deviceType"]
        with self.assertRaises(ISAPIAuthError):
            checkisapi.detect_proxy(client, None, lambda line: None)
        self.assertEqual(client.calls, ["deviceInfo"])

    def test_an_nvr_type_needs_no_probe(self):
        client = FakeDetect("NVR", E503, [1])
        self.detect(client)
        self.assertEqual(client.calls, ["deviceInfo"])

    def test_the_device_information_is_asked_once(self):
        for device_type in (E503, E403, NO_CONNECTION, "IPC"):
            with self.subTest(device_type):
                client = FakeDetect(device_type, [1], [1])
                self.detect(client)
                self.assertEqual(client.calls.count("deviceInfo"), 1)

    def test_an_authentication_or_connection_error_is_not_tried_on_another_endpoint(self):
        cases = (
            ("device type 401", FakeDetect(E401, [1], [1]), E401, ["deviceInfo"]),
            ("camera 401", FakeDetect("IPC", E401, [1]), E401, ["deviceInfo", False]),
            ("camera 401, type unreadable", FakeDetect(E503, E401, [1]), E401, ["deviceInfo", False]),
            ("camera 403", FakeDetect("IPC", E403, [1]), E403, ["deviceInfo", False]),
            ("camera connection error", FakeDetect("IPC", NO_CONNECTION, [1]), NO_CONNECTION, ["deviceInfo", False]),
            ("proxy 401", FakeDetect("IPC", E503, E401), E401, ["deviceInfo", False, True]),
            ("proxy connection error", FakeDetect("IPC", E503, NO_CONNECTION), NO_CONNECTION,
             ["deviceInfo", False, True]),
        )
        for name, client, error, calls in cases:
            with self.subTest(name):
                with self.assertRaises(type(error)) as raised:
                    self.detect(client)
                self.assertIs(raised.exception, error)
                self.assertEqual(client.calls, calls)


class TestDeviceLine(unittest.TestCase):
    def line(self, device_type):
        client = FakeDetect(device_type, [1], [1])
        lines = []
        found = checkisapi._device_line(client, lines.append)
        return found, lines

    def test_the_device(self):
        found, lines = self.line("IPCamera")
        self.assertEqual(found, "IPCamera")
        self.assertEqual(lines[-1], "device: model=M, type=IPCamera, firmware=V1")

    def test_a_device_that_does_not_answer_is_only_noted(self):
        for error in (E503, NO_CONNECTION, E403, ISAPINotFoundError("Endpoint not found", 404)):
            with self.subTest(error):
                found, lines = self.line(error)
                self.assertIsNone(found)
                self.assertEqual(lines[-1], "device: model=?, type=?, firmware=? (%s)" % checkisapi._short(error))

    def test_a_rejected_login_is_raised(self):
        for error in (E401, ISAPIAuthError("Invalid credentials")):
            with self.subTest(error), self.assertRaises(ISAPIAuthError):
                self.line(error)

    def test_what_the_device_leaves_out(self):
        client = FakeDetect("IPC", [1], [1])
        client.get_device_info = lambda: {"model": {"#text": "x"}, "deviceType": " "}
        lines = []
        self.assertIsNone(checkisapi._device_line(client, lines.append))
        self.assertEqual(lines[-1], "device: model=?, type=?, firmware=?")


class Reply:
    """An HTTP response, as far as ISAPIClient looks at one."""

    def __init__(self, status_code=200, content=b""):
        self.status_code, self.content, self.headers = status_code, content, {}
        self.text = content.decode()


class RejectsEveryLogin:
    """Stands in for the client's HTTP session: a device that answers 401 to everything."""

    def __init__(self):
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url))
        return Reply(401, b"<html><body>Unauthorized</body></html>")

    def get(self, url, **kwargs):
        return self.request("GET", url, **kwargs)


class TestRequests(unittest.TestCase):
    """What a run sends: nothing twice that the check already has."""

    def run_on(self, camera, **checks):
        client = ISAPIClient("192.168.1.100", username="admin", password="pw")
        client._auth = object()
        client._session = camera
        lines = []
        with patch.object(logging.getLogger("pyhik"), "handlers", [logging.NullHandler()]):
            code = checkisapi.run(client, out=lines.append, **checks)
        return code, [(m, p.replace("/ISAPI/", "")) for m, p in camera.calls], lines

    def test_read_only(self):
        code, calls, _ = self.run_on(SimCamera())
        self.assertEqual(code, 0)
        self.assertEqual(calls, [
            ("GET", "System/deviceInfo"), ("GET", "Image/channels"),
            ("GET", "Image/channels/1/capabilities"), ("GET", "Image/channels/1"),
            ("GET", "Image/channels/1"),
        ])

    def test_write(self):
        camera = SimCamera()
        found = camera.xml
        code, calls, _ = self.run_on(camera, write=True)
        self.assertEqual(code, 0)
        # The read: as above. The write: pyhik reads and writes, the check reads it back,
        # then the restore writes and checks.
        self.assertEqual(calls[5:], [
            ("GET", "Image/channels/1"), ("PUT", "Image/channels/1"), ("GET", "Image/channels/1"),
            ("GET", "Image/channels/1"), ("PUT", "Image/channels/1"), ("GET", "Image/channels/1"),
        ])
        self.assertEqual(camera.xml, found)

    def test_a_write_that_is_not_permitted_fails_and_the_run_goes_on(self):
        """A 403 does not count toward the lock: the restore, the other checks, the summary."""
        camera = SimCamera(fail={8: 403})  # the read back
        found = camera.xml
        code, calls, lines = self.run_on(camera, write=True, conflicts=True)
        self.assertEqual(code, 1)
        self.assertEqual(camera.xml, found)
        self.assertIn("restore Color/brightnessLevel -> 80: restored", " ".join(lines))
        self.assertTrue(any(line.strip().startswith("FAIL  write (not permitted") for line in lines), lines)
        self.assertTrue(any(line.strip().startswith("PASS  conflicts") for line in lines), lines)
        self.assertGreater(len(calls), 20, "the conflicts table ran")

    def test_a_read_that_is_not_permitted_fails_and_the_run_goes_on(self):
        code, calls, lines = self.run_on(SimCamera(fail={3: 403}), write=True, conflicts=True)
        self.assertEqual(code, 1)
        self.assertTrue(any(line.strip().startswith("FAIL  read (not permitted") for line in lines), lines)
        self.assertNotIn(("PUT", "Image/channels/1"), calls)
        self.assertEqual(lines[-1].strip(), "overall: FAILED")

    def test_the_read_only_reports_run_when_asked(self):
        with patch.object(checkisapi, "check_holidays") as holidays, \
                patch.object(checkisapi, "check_io_proxy") as io_proxy:
            self.run_on(SimCamera())
            holidays.assert_not_called()
            io_proxy.assert_not_called()
            code, _, _ = self.run_on(SimCamera(), holidays=True, io_proxy=True)
        self.assertEqual(code, 0)
        holidays.assert_called_once()
        io_proxy.assert_called_once()

    def test_the_sections_are_numbered_in_the_order_they_run(self):
        """--holidays and --io-proxy run before --bad-password, which comes last."""
        lines = []
        checkisapi.check_holidays(RawDevice({}), checkisapi.Report(lines.append), lines.append)
        checkisapi.check_io_proxy(RawDevice({}), checkisapi.Report(lines.append), lines.append)
        with patch.dict("os.environ", ENV, clear=True), \
                patch.object(checkisapi, "ISAPIClient", return_value=MagicMock()), \
                patch("pyhik.hikvision.HikCamera", return_value=MagicMock(get_id=None, auth_failed=True)):
            checkisapi.check_bad_password(checkisapi.Report(lambda line: None), lines.append)
        numbers = [int(line.split(".", 1)[0]) for line in lines if line[:1].isdigit()]
        self.assertEqual(numbers, [6, 7, 8])

    def test_a_rejected_login_still_stops_the_run(self):
        with self.assertRaises(ISAPIAuthError):
            self.run_on(SimCamera(fail_from=(9, 401)), write=True, conflicts=True)

    def test_a_device_information_that_is_not_permitted_does_not_stop_the_run(self):
        code, calls, lines = self.run_on(SimCamera(fail={1: 403}))
        self.assertEqual(code, 0)
        self.assertEqual(len(calls), 5)
        self.assertIn("device: model=?, type=?, firmware=? (ISAPIAuthError: Insufficient permissions, "
                      "status=403)", lines)

    def test_a_device_without_device_information(self):
        code, calls, _ = self.run_on(SimCamera(fail={1: 404}))
        self.assertEqual(code, 0)
        self.assertEqual(calls.count(("GET", "System/deviceInfo")), 1)


class TestWrongPassword(unittest.TestCase):
    def test_the_run_stops_at_the_first_authentication_error(self):
        client = ISAPIClient("192.168.1.100", username="admin", password="wrong")
        client._session = session = RejectsEveryLogin()
        lines = []
        with self.assertRaises(ISAPIAuthError):
            checkisapi.run(client, out=lines.append)
        # The first request is all that is sent: the client tries Digest for it, then Basic.
        self.assertEqual([url.rsplit("/", 1)[1] for _, url in session.calls], ["deviceInfo", "deviceInfo"])
        self.assertTrue(lines[0].startswith("pyhik "), "the version is printed before anything is asked")


class Result:
    error_description = "refused by the fake"

    def __init__(self, success=True, also_changed=None):
        self.success = success
        self.also_changed = also_changed or {}

    def __str__(self):
        return "ok" if self.success else "failed"


class FakeDevice:
    """Keeps values; turning WDR on switches HLC off, as a device that has the conflict."""

    def __init__(self, values, fail_restore=False):
        self.values = dict(values)
        self.sets = []
        self.fail_restore = fail_restore

    def get_image_values(self, channel=None, proxy=False):
        return dict(self.values)

    def set_image_setting(self, path, value, channel=None, proxy=False):
        self.sets.append((path, value))
        if self.fail_restore and len(self.sets) > 1 and path == "Color/brightnessLevel":
            return Result(False)
        also = {}
        if path == "WDR/enabled" and value == "true" and self.values.get("HLC/enabled") == "true":
            self.values["HLC/enabled"] = "false"
            also = {"HLC/enabled": "false"}
        self.values[path] = value
        return Result(True, also)

    def set_image_linked_setting(self, setting, value, channel=None, proxy=False):
        return self.set_image_setting(setting.path, value, channel, proxy)


class DriftingDevice(FakeDevice):
    """Something else (the camera itself, another user) changes a setting during the write."""

    def set_image_setting(self, path, value, channel=None, proxy=False):
        result = super().set_image_setting(path, value, channel, proxy)
        if path == "Color/brightnessLevel":
            self.values["Color/contrastLevel"] = "7"
        return result


class ErrorDevice(FakeDevice):
    """Raises an error on the numbered call to set_image_setting or get_image_values."""

    def __init__(self, values, write_errors=None, read_errors=None):
        super().__init__(values)
        self.write_errors = write_errors or {}
        self.read_errors = read_errors or {}
        self.reads = 0

    def get_image_values(self, channel=None, proxy=False):
        self.reads += 1
        if self.reads in self.read_errors:
            raise self.read_errors[self.reads]
        return super().get_image_values(channel, proxy)

    def set_image_setting(self, path, value, channel=None, proxy=False):
        error = self.write_errors.get(len(self.sets) + 1)
        if error:
            self.sets.append((path, value))
            raise error
        return super().set_image_setting(path, value, channel, proxy)


SETTINGS = [
    ImageSetting("Color/brightnessLevel", T.NUMBER, min_value=0, max_value=100, value="50"),
    ImageSetting("Color/contrastLevel", T.NUMBER, min_value=0, max_value=100, value="100"),
    ImageSetting("WDR/enabled", T.SWITCH, value="false"),
    ImageSetting("HLC/enabled", T.SWITCH, value="true"),
    ImageSetting("IrcutFilter/IrcutFilterType", T.SELECT, options=["auto", "day", "night"], value="auto"),
    ImageSetting("OnlyOne/mode", T.SELECT, options=["a"], value="a"),
    ImageSetting("Unset/x", T.NUMBER, min_value=0, max_value=5, value=None),
]
VALUES = {s.path: s.value for s in SETTINGS if s.value is not None}


class TestCheckWrite(unittest.TestCase):
    def write(self, path, device=None):
        device = device or FakeDevice(VALUES)
        lines = []
        report = checkisapi.Report(lines.append)
        checkisapi.check_write(device, report, 1, False, SETTINGS, path, lines.append)
        return device, report, lines

    def test_default_is_a_number_moved_one_step_and_restored(self):
        device, report, lines = self.write(None)
        self.assertEqual(device.sets, [("Color/brightnessLevel", "51"), ("Color/brightnessLevel", "50")])
        self.assertEqual(device.values, VALUES)
        self.assertFalse(report.failed)
        self.assertEqual(lines[-2:], [
            "   to try a switch too: --write --path WDR/enabled | HLC/enabled",
            "   to try a select too: --write --path IrcutFilter/IrcutFilterType",  # not the one with one option
        ])

    def test_number_at_its_maximum_goes_down(self):
        device, _, _ = self.write("Color/contrastLevel")
        self.assertEqual(device.sets[0], ("Color/contrastLevel", "99"))
        self.assertEqual(device.values, VALUES)

    def test_select_takes_another_option(self):
        device, report, _ = self.write("IrcutFilter/IrcutFilterType")
        self.assertEqual(device.sets[0], ("IrcutFilter/IrcutFilterType", "day"))
        self.assertEqual(device.values, VALUES)
        self.assertFalse(report.failed)

    def test_switch_is_flipped(self):
        device, _, _ = self.write("HLC/enabled")
        self.assertEqual(device.sets[0], ("HLC/enabled", "false"))
        self.assertEqual(device.values, VALUES)

    def test_setting_switched_off_to_make_room_is_put_back(self):
        device, report, lines = self.write("WDR/enabled")
        self.assertEqual(device.values, VALUES)
        self.assertIn(("HLC/enabled", "true"), device.sets)
        self.assertTrue(any("also switched off" in line for line in lines))
        self.assertFalse(report.failed)

    def test_nothing_to_try_is_skipped(self):
        for path in ("OnlyOne/mode", "No/such", "Unset/x"):
            with self.subTest(path):
                device, report, _ = self.write(path)
                self.assertEqual(device.sets, [])
                self.assertEqual([status for _, status, _ in report.results], ["SKIP"])

    def test_the_default_is_the_first_number_that_can_move(self):
        stuck = ImageSetting("Color/brightnessLevel", T.NUMBER, min_value=50, max_value=50, value="50")
        absent = ImageSetting("Mode/OffLevel", T.NUMBER, min_value=0, max_value=100, value="19")
        device = FakeDevice(VALUES)
        report = checkisapi.Report(lambda line: None)
        checkisapi.check_write(device, report, 1, False, [stuck, absent] + SETTINGS[1:], None, lambda line: None)
        self.assertEqual(device.sets, [("Color/contrastLevel", "99"), ("Color/contrastLevel", "100")])

    def test_a_refused_write_says_why(self):
        class Refuses(FakeDevice):
            def set_image_setting(self, path, value, channel=None, proxy=False):
                self.sets.append((path, value))
                return Result(False)

        device, report, lines = self.write(None, Refuses(VALUES))
        self.assertEqual(report.results, [("write", "FAIL", "refused: refused by the fake")])
        self.assertEqual(device.sets, [("Color/brightnessLevel", "51")], "nothing changed, nothing to put back")

    def test_a_write_that_does_not_take_says_what_was_read_back(self):
        class Ignores(FakeDevice):
            def set_image_setting(self, path, value, channel=None, proxy=False):
                self.sets.append((path, value))
                return Result(True)

        _, report, _ = self.write(None, Ignores(VALUES))
        self.assertEqual(report.results, [("write", "FAIL", "accepted, but read back 50")])

    def test_failed_restore_is_reported(self):
        _, report, lines = self.write(None, FakeDevice(VALUES, fail_restore=True))
        self.assertTrue(report.failed)
        self.assertTrue(any("NOT RESTORED" in line for line in lines))

    def test_only_what_the_write_switched_off_is_put_back(self):
        device, report, lines = self.write(None, DriftingDevice(VALUES))
        self.assertEqual(device.sets, [("Color/brightnessLevel", "51"), ("Color/brightnessLevel", "50")])
        self.assertEqual(device.values["Color/contrastLevel"], "7", "not ours to change")
        self.assertFalse(report.failed)
        self.assertIn("   note: also different from before, and not changed by pyhik as far as this check "
                      "knows: Color/contrastLevel was 100, is 7", lines)

    def test_an_error_while_restoring_does_not_hide_the_first_error(self):
        device = ErrorDevice(VALUES, write_errors={2: ISAPIError("restore failed")},
                             read_errors={2: ISAPIError("read back failed")})
        lines = []
        report = checkisapi.Report(lines.append)
        with self.assertRaisesRegex(ISAPIError, "read back failed"):
            checkisapi.check_write(device, report, 1, False, SETTINGS, None, lines.append)
        self.assertTrue(report.failed)
        self.assertTrue(any("NOT RESTORED" in line and "restore failed" in line for line in lines))

    def test_no_request_is_sent_after_an_authentication_error(self):
        device = ErrorDevice(VALUES, write_errors={1: ISAPIAuthError("bad", 401)})
        lines = []
        report = checkisapi.Report(lines.append)
        with self.assertRaises(ISAPIAuthError):
            checkisapi.check_write(device, report, 1, False, SETTINGS, None, lines.append)
        self.assertEqual(device.sets, [("Color/brightnessLevel", "51")], "no restore attempt")
        self.assertTrue(report.failed)
        self.assertTrue(any("NOT TRIED" in line for line in lines))

    def test_an_authentication_error_while_restoring_stops_the_restore_and_the_run(self):
        device = ErrorDevice(VALUES, write_errors={2: ISAPIAuthError("bad", 401)})
        lines = []
        report = checkisapi.Report(lines.append)
        with self.assertRaises(ISAPIAuthError):
            checkisapi.check_write(device, report, 1, False, SETTINGS, "WDR/enabled", lines.append)
        self.assertEqual(device.sets, [("WDR/enabled", "true"), ("WDR/enabled", "false")],
                         "HLC/enabled is not tried after the authentication error")
        self.assertTrue(report.failed)
        self.assertTrue(any("NOT TRIED" in line and "HLC/enabled" in line for line in lines))


LOST = "connection lost"


class SimCamera(FakeCamera):
    """The FakeCamera of the write tests, with the other documents checkisapi reads.

    It stands in for the HTTP session of a real ISAPIClient, so pyhik's own conflict
    handling runs. With forgets_blc_mode the document has no BLCMode while BLC is off, as
    on a real camera, and BLC switched on without a mode comes on with the mode UP.

    fail={number: what} makes the request with that number (the first is 1) fail, and
    fail_from=(number, what) every request from that one on. what is an HTTP status, or
    LOST for a connection that breaks before the request reaches the device.
    """

    def __init__(self, xml=DOCUMENT, forgets_blc_mode=False, fail=None, fail_from=None, caps=CAPS, **kwargs):
        super().__init__(xml, **kwargs)
        self.caps = caps
        self.forgets_blc_mode = forgets_blc_mode
        self.fail = fail or {}
        self.fail_from = fail_from
        self.calls = []  # (method, path)

    def request(self, method, url, **kwargs):
        path = urlparse(url).path
        self.calls.append((method, path))
        what = self.fail.get(len(self.calls))
        if what is None and self.fail_from and len(self.calls) >= self.fail_from[0]:
            what = self.fail_from[1]
        if what is LOST:
            raise requests.exceptions.ConnectionError("connection lost")
        if what:
            return Reply(what, b"")
        if method == "GET" and path.endswith("/capabilities"):
            return Reply(200, self.caps)
        if method == "GET" and path == "/ISAPI/Image/channels":
            return Reply(200, CHANNELS)
        if method == "GET" and path == "/ISAPI/System/deviceInfo":
            return Reply(200, DEVICE_INFO)
        reply = super().request(method, url, **kwargs)
        if self.forgets_blc_mode and get_text(self.xml, "BLC/enabled") != "true":
            self.xml = re.sub(r"<BLCMode>[^<]*</BLCMode>\n", "", self.xml)
        elif self.forgets_blc_mode and get_text(self.xml, "BLC/BLCMode") is None:
            self.xml = self.xml.replace("<enabled>true</enabled>\n</BLC>", BLC_ON.replace("AUTO", "UP"))
        return reply

    def get(self, url, **kwargs):
        return self.request("GET", url, **kwargs)


class DeviceTest(unittest.TestCase):
    """Runs a check with a real ISAPIClient against a SimCamera."""

    def setUp(self):
        # pyhik logs what the device refuses; that is not test output.
        quiet = logging.NullHandler()
        logging.getLogger("pyhik").addHandler(quiet)
        self.addCleanup(logging.getLogger("pyhik").removeHandler, quiet)

    def connect(self, camera=None):
        self.camera = camera or SimCamera()
        self.client = ISAPIClient("192.168.1.100", username="admin", password="pw")
        self.client._auth = object()  # the way to log in is already known
        self.client._session = self.camera
        self.settings = self.client.get_image_settings(1)
        self.found = self.camera.xml
        self.lines = []
        self.report = checkisapi.Report(self.lines.append)
        self.camera.calls.clear()

    def write(self, path, camera=None, fail=None, fail_from=None):
        self.connect(camera)
        self.camera.fail, self.camera.fail_from = fail or {}, fail_from
        checkisapi.check_write(self.client, self.report, 1, False, self.settings, path, self.lines.append)

    def assert_left_as_found(self):
        self.assertEqual(self.camera.xml, self.found)
        self.assertFalse(self.report.failed, self.lines)

    def restores(self):
        return [line.strip() for line in self.lines if line.startswith("   restore")]


class TestWriteOnADevice(DeviceTest):
    def test_a_number(self):
        self.write(None)
        self.assertEqual([get_text(body, "Color/brightnessLevel") for _, body in self.camera.puts], ["81", "80"])
        self.assert_left_as_found()
        self.assertEqual(self.restores(), ["restore Color/brightnessLevel -> 80: restored"])

    def test_what_made_room_comes_back_with_its_mode(self):
        # WDR cannot be switched on while BLC and HLC are on, so pyhik switches both off.
        self.write("WDR/mode", SimCamera(forgets_blc_mode=True))
        self.assertIn("   also switched off to make room: {'BLC/enabled': 'false', 'HLC/enabled': 'false'}", self.lines)
        self.assert_left_as_found()
        self.assertEqual(self.restores(), [
            "restore WDR/mode -> close: restored",
            "restore HLC/enabled -> true: restored",
            "restore BLC/enabled -> true, BLC/BLCMode -> AUTO: restored",
        ])
        # Three writes for the change (refused, make room, accepted) and one for each restore:
        # WDR is switched off before BLC and HLC come back, so no restore is refused.
        self.assertEqual(len(self.camera.puts), 6)

    def test_a_linked_select_is_switched_off_and_back_on(self):
        self.write("BLC/BLCMode", SimCamera(forgets_blc_mode=True))
        self.assertIn("   BLC/BLCMode (select): AUTO -> CLOSE", self.lines)
        self.assertEqual(self.report.results[0], ("write", "PASS", "read back OK"))
        self.assert_left_as_found()

    def test_a_linked_select_is_switched_on_and_back_off(self):
        self.write("BLC/BLCMode", SimCamera(DOCUMENT.replace(BLC_ON, BLC_OFF), forgets_blc_mode=True))
        self.assertIn("   BLC/BLCMode (select): CLOSE -> UP", self.lines)
        self.assertEqual(self.report.results[0], ("write", "PASS", "read back OK"))
        self.assert_left_as_found()
        self.assertEqual(self.restores(), ["restore BLC/enabled -> false: restored"])

    def test_a_setting_the_device_does_not_report_right_now_is_skipped(self):
        # Listed with the default of the capabilities; the document has no AdvancedMode while
        # the noise reduction mode is "general".
        self.write("NoiseReduce/AdvancedMode/FrameNoiseReduceLevel")
        self.assertEqual(self.camera.puts, [])
        self.assertEqual(self.report.results, [(
            "write", "SKIP", "NoiseReduce/AdvancedMode/FrameNoiseReduceLevel is not in the device's current "
            "values: it belongs to a mode or feature that is off (take another path)")])

    def test_the_suggested_paths_can_be_changed(self):
        self.write(None)
        self.assertEqual(self.lines[-2:], [
            # Image flip is a select: its direction together with its flag.
            "   to try a switch too: --write --path Exposure/OverexposeSuppress/enabled | HLC/enabled | corridor/enabled",
            "   to try a select too: --write --path ImageFlip/ImageFlipStyle | WDR/mode | BLC/BLCMode",
        ])

    def test_a_restore_the_device_accepts_but_does_not_apply_is_reported(self):
        class KeepsBrightness(SimCamera):
            def request(self, method, url, **kwargs):
                if method == "PUT" and self.puts:
                    kwargs["data"] = self.xml.encode()
                return super().request(method, url, **kwargs)

        self.write(None, KeepsBrightness())
        self.assertTrue(self.report.failed)
        self.assertEqual(self.restores(), [
            "restore Color/brightnessLevel -> 80: NOT RESTORED (the device now has "
            "Color/brightnessLevel=81), set it back by hand"])


class TestWriteThatRaises(DeviceTest):
    """Switching WDR on while BLC and HLC are on takes these requests after the first read:
    2 and 3 the refused write, 4 to 6 pyhik switching BLC and HLC off, 7 and 8 the write again.
    """

    def test_what_pyhik_switched_off_is_put_back_when_the_write_then_raises(self):
        for number in (7, 8):
            with self.subTest(request=number):
                with self.assertRaisesRegex(ISAPIConnectionError, "Cannot connect"):
                    self.write("WDR/mode", SimCamera(forgets_blc_mode=True), fail={number: LOST})
                self.assert_left_as_found()
                self.assertEqual(self.restores(), [
                    "restore HLC/enabled -> true: restored",
                    "restore BLC/enabled -> true, BLC/BLCMode -> AUTO: restored",
                ])

    def test_nothing_is_written_when_the_write_raised_before_it_changed_anything(self):
        with self.assertRaises(ISAPIConnectionError):
            self.write("WDR/mode", fail={2: LOST})
        self.assertEqual(self.camera.puts, [])
        self.assert_left_as_found()
        self.assertEqual(self.restores(), ["restore: nothing differs from before, nothing to put back"])

    def test_a_device_that_stays_unreachable_is_reported(self):
        with self.assertRaises(ISAPIConnectionError):
            self.write("WDR/mode", fail_from=(7, LOST))
        self.assertEqual(get_text(self.camera.xml, "HLC/enabled"), "false", "left switched off")
        self.assertTrue(self.report.failed)
        self.assertEqual(self.restores(), [
            "restore: could not read what the device has now (ISAPIConnectionError: Cannot connect to 192.168.1.100)",
            "restore: NOT CHECKED what else was changed before the error, compare WDR, HLC, BLC and defog "
            "with the values listed above",
            "restore WDR/mode -> close: NOT RESTORED (ISAPIConnectionError: Cannot connect to 192.168.1.100), "
            "set it back by hand",
        ])

    def test_an_authentication_error_sends_nothing_more(self):
        with self.assertRaises(ISAPIAuthError):
            self.write("WDR/mode", fail_from=(7, 401))
        # Request 7 was refused; the client then asked once whether Digest would be accepted.
        self.assertEqual(len(self.camera.calls), 8)
        self.assertTrue(self.report.failed)
        self.assertEqual(self.restores(), [
            "restore: NOT CHECKED what else was changed before the error, compare WDR, HLC, BLC and defog "
            "with the values listed above",
            "restore WDR/mode -> close: NOT TRIED after the authentication error, set it back by hand",
        ])


class TestNotPermitted(DeviceTest):
    """A 403 (not permitted) is not a failed login: the restore goes on.

    Changing the brightness takes these requests: 1 the read before, 2 and 3 the write,
    4 the read back.
    """

    def test_a_403_on_the_read_back_still_puts_the_setting_back(self):
        with self.assertRaises(ISAPIAuthError) as raised:
            self.write(None, fail={4: 403})
        self.assertEqual(raised.exception.status_code, 403)
        self.assertNotEqual(self.camera.puts, [])
        self.assertEqual(self.camera.xml, self.found)
        self.assertEqual(self.restores(), ["restore Color/brightnessLevel -> 80: restored"])

    def test_a_403_while_restoring_does_not_stop_the_other_restores(self):
        # The write of WDR breaks off (8) after pyhik switched BLC and HLC off. Putting HLC
        # back is refused (10: pyhik's read before the write), BLC is still put back.
        with self.assertRaises(ISAPIConnectionError):
            self.write("WDR/mode", SimCamera(forgets_blc_mode=True), fail={8: LOST, 10: 403})
        self.assertEqual(self.restores(), [
            "restore HLC/enabled -> true: NOT RESTORED (ISAPIAuthError: Insufficient permissions, status=403), "
            "set it back by hand",
            "restore BLC/enabled -> true, BLC/BLCMode -> AUTO: restored",
        ])
        self.assertEqual(get_text(self.camera.xml, "BLC/enabled"), "true")

    def test_a_403_on_the_read_of_the_restore_still_puts_back_what_it_knows(self):
        with self.assertRaises(ISAPIAuthError):
            self.write(None, fail={4: 403, 5: 403})
        self.assertEqual(self.restores()[0], "restore: could not read what the device has now "
                                             "(ISAPIAuthError: Insufficient permissions, status=403)")
        self.assertEqual(self.camera.xml, self.found)

    def test_a_401_still_stops_everything(self):
        with self.assertRaises(ISAPIAuthError):
            self.write(None, fail_from=(4, 401))
        # The refused read back, and the client asking once whether Digest would be accepted.
        self.assertEqual(len(self.camera.calls), 5)
        self.assertTrue(any("NOT TRIED" in line for line in self.restores()))


def document(wdr="close", blc=True, hlc=True):
    """The camera's document with WDR, BLC and HLC as given (as shipped: BLC and HLC are on)."""
    xml = DOCUMENT if blc else DOCUMENT.replace(BLC_ON, BLC_OFF)
    if not hlc:
        xml = xml.replace("<enabled>true</enabled>\n<HLCLevel>", "<enabled>false</enabled>\n<HLCLevel>")
    return xml.replace("<mode>close</mode>\n<WDRLevel>", "<mode>%s</mode>\n<WDRLevel>" % wdr)


class TestConflictsOnADevice(DeviceTest):
    """With BLC and HLC on to begin with, the check sends 122 requests to this camera: 1 to
    119 fill the table, then the restore writes BLC back (120, 121) and checks (122). It
    already has what the device has now: the table's last read.
    """

    def conflicts(self, camera=None, fail=None, fail_from=None, without=()):
        self.connect(camera or SimCamera(forgets_blc_mode=True))
        self.camera.fail, self.camera.fail_from = fail or {}, fail_from
        settings = [s for s in self.settings if s.path not in without]
        checkisapi.check_conflicts(self.client, self.report, 1, False, settings, self.lines.append)

    def test_every_pair_is_tried_and_the_device_is_left_as_found(self):
        self.conflicts()
        self.assert_left_as_found()
        self.assertEqual(self.report.results, [
            ("conflicts", "PASS", "8 cases: 2 fine, 6 resolved by switching the other off, 0 refused")])
        self.assertIn("   BLC on, then WDR=open: BLC was switched off (by pyhik: BLC/enabled) after MutexWithWDR",
                      self.lines)
        # The last case left only the BLC mode different from before.
        self.assertEqual(self.restores(), ["restore BLC/enabled -> true, BLC/BLCMode -> AUTO: restored"])

    def test_whatever_was_on_before_is_on_again(self):
        for wdr, blc, hlc in (("open", False, False), ("auto", False, False), ("close", False, False),
                              ("close", True, False), ("close", False, True)):
            with self.subTest(wdr=wdr, blc=blc, hlc=hlc):
                self.conflicts(SimCamera(document(wdr, blc, hlc), forgets_blc_mode=True))
                self.assert_left_as_found()

    def test_an_authentication_error_sends_nothing_more(self):
        for number in (2, 30, 77, 119):
            with self.subTest(request=number):
                with self.assertRaisesRegex(ISAPIAuthError, "Invalid credentials"):
                    self.conflicts(fail_from=(number, 401))
                # The refused request, then the client asking once whether Digest would be accepted.
                self.assertEqual(len(self.camera.calls), number + 1)
                self.assertTrue(self.report.failed)
                self.assertEqual(self.restores(), [
                    "restore: NOT CHECKED what else was changed before the error, compare WDR, HLC, BLC and "
                    "defog with the values listed above",
                    "restore WDR/mode -> close: NOT TRIED after the authentication error, set it back by hand",
                    "restore HLC/enabled -> true: NOT TRIED after the authentication error, set it back by hand",
                    "restore BLC/enabled -> true, BLC/BLCMode -> AUTO: NOT TRIED after the authentication error, "
                    "set it back by hand",
                ])

    def test_what_pyhik_switched_off_is_put_back_even_if_the_check_does_not_try_it(self):
        # HLC is on, but in a form this check does not turn into a row of the table.
        self.conflicts(without=("HLC/enabled",))
        self.assertIn("   before: WDR/mode=close, BLC/BLCMode=AUTO, BLC/enabled=true", self.lines)
        self.assert_left_as_found()
        self.assertIn("restore HLC/enabled -> true: restored", self.restores())

    def test_everything_that_differs_is_put_back_after_an_error(self):
        # Requests 9 and 10 are pyhik switching HLC off; the write it does that for is lost (11).
        with self.assertRaises(ISAPIConnectionError):
            self.conflicts(without=("HLC/enabled",), fail={11: LOST})
        self.assert_left_as_found()
        self.assertEqual(self.restores(), [
            "restore HLC/enabled -> true: restored",
            "restore BLC/enabled -> true, BLC/BLCMode -> AUTO: restored",
        ])

    def test_the_log_level_is_only_lowered_as_far_as_needed(self):
        class NotesTheLevel(SimCamera):
            levels = set()

            def request(self, method, url, **kwargs):
                self.levels.add(logging.getLogger("pyhik.isapi").getEffectiveLevel())
                return super().request(method, url, **kwargs)

        root, package = logging.getLogger(), logging.getLogger("pyhik")
        self.addCleanup(root.setLevel, root.level)
        for level, during in ((logging.WARNING, logging.INFO), (logging.DEBUG, logging.DEBUG)):  # without and with -v
            with self.subTest(level=level):
                root.setLevel(level)
                NotesTheLevel.levels = set()
                self.conflicts(NotesTheLevel())
                # The first request is sent before the check listens to the log.
                self.assertEqual(NotesTheLevel.levels, {level, during})
                self.assertEqual(package.level, logging.NOTSET)
                self.assertIn("   HLC on, then WDR=open: HLC was switched off (by pyhik: HLC/enabled) after MutexWithWDR",
                              self.lines)

    def test_a_case_that_cannot_start_from_everything_off_is_not_tried(self):
        class WdrStaysOn(SimCamera):
            def request(self, method, url, **kwargs):
                data = kwargs.get("data")
                if method == "PUT" and get_text(self.xml, "WDR/mode") != "close" \
                        and get_text(data.decode(), "WDR/mode") == "close":
                    self.calls.append((method, urlparse(url).path))
                    return Reply(500, b"")
                return super().request(method, url, **kwargs)

        self.conflicts(WdrStaysOn(document("open", False, False)))
        self.assertIn("   HLC on, then BLC=CENTER: could not switch WDR off first", self.lines)
        self.assertEqual(self.report.results, [(
            "conflicts", "SKIP", "8 cases: 0 fine, 0 resolved by switching the other off, 0 refused, "
            "8 could not be tried")])
        self.assertEqual(self.restores(), ["restore: nothing differs from before, nothing to put back"])
        # The table's writes came after its last read, so the restore read the device again.
        self.assertEqual(self.camera.calls[-1], ("GET", "/ISAPI/Image/channels/1"))

    def test_blc_that_is_a_plain_switch_is_in_the_table(self):
        # No off option in the mode list, so pyhik does not link the mode to the flag.
        self.conflicts(SimCamera(caps=CAPS.replace(b"CLOSE,UP,", b"UP,")))
        self.assertIn("   before: WDR/mode=close, HLC/enabled=true, BLC/enabled=true", self.lines)
        self.assertIn("   BLC on, then WDR=open: BLC was switched off (by pyhik: BLC/enabled) after MutexWithWDR",
                      self.lines)
        self.assertEqual(self.report.results[-1][2], "8 cases: 2 fine, 6 resolved by switching the other off, 0 refused")
        self.assert_left_as_found()

    def test_hlc_that_is_a_linked_select_is_in_the_table(self):
        caps = CAPS.replace(b"<HLCLevel min", b'<HLCMode opt="close,open">open</HLCMode>\n<HLCLevel min')
        xml = DOCUMENT.replace("<HLCLevel>", "<HLCMode>open</HLCMode>\n<HLCLevel>")
        self.conflicts(SimCamera(xml, caps=caps))
        self.assertIn("   before: WDR/mode=close, HLC/HLCMode=open, HLC/enabled=true, BLC/BLCMode=AUTO, "
                      "BLC/enabled=true", self.lines)
        self.assertIn("   HLC on, then WDR=open: HLC was switched off (by pyhik: HLC/enabled) after MutexWithWDR",
                      self.lines)
        self.assertEqual(self.report.results[-1][2], "8 cases: 2 fine, 6 resolved by switching the other off, 0 refused")
        self.assert_left_as_found()

    def test_an_error_does_not_stop_the_restore(self):
        for number in (2, 30, 77, 119):
            with self.subTest(request=number):
                with self.assertRaises(ISAPIConnectionError):
                    self.conflicts(fail={number: LOST})
                self.assert_left_as_found()

    # In the next three, read 31 fails in the middle of the table with HLC and BLC switched
    # off. The restore then reads (32), writes HLC (33, 34) and BLC (35, 36) back and checks (37).

    def test_a_setting_that_cannot_be_put_back_does_not_stop_the_others(self):
        with self.assertRaisesRegex(ISAPIError, "status 503"):
            self.conflicts(fail={31: 503, 33: LOST})
        self.assertEqual(self.restores(), [
            "restore HLC/enabled -> true: NOT RESTORED (ISAPIConnectionError: Cannot connect to 192.168.1.100), "
            "set it back by hand",
            "restore BLC/enabled -> true, BLC/BLCMode -> AUTO: restored",
        ])
        self.assertEqual(self.report.results, [
            ("restore of HLC/enabled", "FAIL", "check it and set it back by hand: HLC/enabled -> true")])

    def test_a_restore_the_device_refuses_is_reported(self):
        with self.assertRaisesRegex(ISAPIError, "status 503"):
            self.conflicts(fail={31: 503, 36: 500})
        self.assertEqual(self.restores(), [
            "restore HLC/enabled -> true: restored",
            "restore BLC/enabled -> true, BLC/BLCMode -> AUTO: NOT RESTORED (refused: invalidResponse), "
            "set it back by hand",
        ])

    def test_a_403_while_restoring_does_not_stop_the_restore(self):
        with self.assertRaisesRegex(ISAPIError, "status 503"):
            self.conflicts(fail={31: 503, 33: 403})
        restores = self.restores()
        self.assertTrue(restores[0].startswith("restore HLC/enabled -> true: NOT RESTORED (ISAPIAuthError: "),
                        restores)
        self.assertEqual(restores[1:], ["restore BLC/enabled -> true, BLC/BLCMode -> AUTO: restored"])

    def test_a_403_on_the_last_check_is_reported_and_does_not_stop_the_run(self):
        self.conflicts(fail={122: 403})
        self.assertEqual(self.restores(), [
            "restore BLC/enabled -> true, BLC/BLCMode -> AUTO: NOT CHECKED (could not read it back: "
            "ISAPIAuthError: Insufficient permissions, status=403), set it back by hand"])
        self.assertTrue(self.report.failed)

    def test_a_403_in_the_table_still_puts_everything_back(self):
        with self.assertRaises(ISAPIAuthError) as raised:
            self.conflicts(fail={29: 403})
        self.assertEqual(raised.exception.status_code, 403)
        self.assert_left_as_found_but_reported()

    def assert_left_as_found_but_reported(self):
        self.assertEqual(self.camera.xml, self.found)
        self.assertTrue(all("NOT" not in line for line in self.restores()), self.restores())

    def test_an_authentication_error_while_restoring_stops_the_restore(self):
        with self.assertRaisesRegex(ISAPIError, "status 503"):
            self.conflicts(fail={31: 503}, fail_from=(34, 401))
        self.assertEqual(len(self.camera.calls), 35)
        self.assertEqual(self.restores(), [
            "restore HLC/enabled -> true: NOT RESTORED (ISAPIAuthError: Invalid credentials, status=401), "
            "set it back by hand",
            "restore BLC/enabled -> true, BLC/BLCMode -> AUTO: NOT TRIED after the authentication error, "
            "set it back by hand",
        ])

    def test_an_authentication_error_at_the_end_of_the_restore_stops_the_run(self):
        with self.assertRaises(ISAPIAuthError):
            self.conflicts(fail_from=(122, 401))
        self.assertEqual(self.restores(), [
            "restore BLC/enabled -> true, BLC/BLCMode -> AUTO: NOT CHECKED (could not read it back: "
            "ISAPIAuthError: Invalid credentials, status=401), set it back by hand"])

    def test_a_device_that_stays_unreachable_is_reported(self):
        with self.assertRaises(ISAPIConnectionError):
            self.conflicts(fail_from=(30, LOST))
        self.assertTrue(self.report.failed)
        self.assertEqual(len([line for line in self.restores() if "NOT RESTORED" in line]), 3)

    def test_fewer_than_two_features_is_skipped(self):
        self.connect()
        settings = [s for s in self.settings if s.path in ("WDR/mode", "Color/brightnessLevel")]
        checkisapi.check_conflicts(self.client, self.report, 1, False, settings, self.lines.append)
        self.assertEqual(self.camera.calls, [])
        self.assertEqual(self.report.results[0][:2], ("conflicts", "SKIP"))


class TestWhatElseDiffers(DeviceTest):
    class ResetsTheWdrLevel(SimCamera):
        """Forgets its WDR level whenever WDR is switched."""

        def request(self, method, url, **kwargs):
            mode = get_text(self.xml, "WDR/mode")
            reply = super().request(method, url, **kwargs)
            if get_text(self.xml, "WDR/mode") != mode:
                self.xml = re.sub("<WDRLevel>[0-9]+</WDRLevel>", "<WDRLevel>50</WDRLevel>", self.xml)
            return reply

    NOTE = ("   note: also different from before, and not changed by pyhik as far as this check knows: "
            "WDR/WDRLevel was 41, is 50")

    def test_it_is_listed_after_a_write(self):
        self.write("WDR/mode", self.ResetsTheWdrLevel())
        self.assertIn(self.NOTE, self.lines)
        self.assertFalse(self.report.failed)

    def test_it_is_listed_after_the_conflicts(self):
        self.connect(self.ResetsTheWdrLevel())
        checkisapi.check_conflicts(self.client, self.report, 1, False, self.settings, self.lines.append)
        self.assertIn(self.NOTE, self.lines)

    def test_nothing_is_listed_when_nothing_else_differs(self):
        self.write("WDR/mode")
        self.assertFalse([line for line in self.lines if "note:" in line])


class TestRestoreSteps(unittest.TestCase):
    def steps(self, before, paths):
        client = unittest.mock.Mock()
        settings = [ImageSetting("BLC/BLCMode", T.SELECT, options=["CLOSE", "UP", "AUTO"], value="AUTO",
                                 linked_enabled_path="BLC/enabled", off_value="CLOSE")]
        steps = checkisapi.restore_steps(client, 1, False, settings, before, paths)
        for _, write in steps:
            write()
        return [wanted for wanted, _ in steps], client.mock_calls

    def test_what_was_off_comes_first_and_a_linked_pair_is_one_write(self):
        before = {"WDR/mode": "open", "HLC/enabled": "false", "BLC/enabled": "true", "BLC/BLCMode": "AUTO",
                  "Dehaze/DehazeMode": "close"}
        wanted, calls = self.steps(before, ["WDR/mode", "BLC/BLCMode", "HLC/enabled", "BLC/enabled", "Dehaze/DehazeMode"])
        self.assertEqual(wanted, [{"HLC/enabled": "false"}, {"Dehaze/DehazeMode": "close"},
                                  {"WDR/mode": "open"}, {"BLC/enabled": "true", "BLC/BLCMode": "AUTO"}])
        self.assertEqual([call[0] for call in calls], ["set_image_setting", "set_image_setting",
                                                       "set_image_setting", "set_image_linked_setting"])
        self.assertEqual(calls[-1].args[1], "AUTO")

    def test_a_linked_select_that_was_off_gets_its_exact_values_back(self):
        for before in ({"BLC/enabled": "false"}, {"BLC/enabled": "false", "BLC/BLCMode": "UP"},
                       {"BLC/enabled": "true", "BLC/BLCMode": "CLOSE"}, {"BLC/enabled": "true"}):
            with self.subTest(before):
                wanted, calls = self.steps(before, ["BLC/enabled"])
                self.assertEqual(wanted, [before])
                self.assertEqual(calls, [unittest.mock.call.put_image_settings(before, 1, proxy=False)])


class TestOtherValue(unittest.TestCase):
    def test_each_kind(self):
        by_path = {s.path: s for s in SETTINGS}
        self.assertEqual(checkisapi.other_value(by_path["Color/brightnessLevel"]), "51")
        self.assertEqual(checkisapi.other_value(by_path["Color/contrastLevel"]), "99")
        self.assertEqual(checkisapi.other_value(by_path["WDR/enabled"]), "true")
        self.assertEqual(checkisapi.other_value(by_path["HLC/enabled"]), "false")
        self.assertEqual(checkisapi.other_value(by_path["IrcutFilter/IrcutFilterType"]), "day")
        self.assertIsNone(checkisapi.other_value(by_path["OnlyOne/mode"]))
        self.assertIsNone(checkisapi.other_value(by_path["Unset/x"]))

    def test_a_number_stays_in_its_range(self):
        def number(value, low, high):
            return checkisapi.other_value(ImageSetting("x", T.NUMBER, min_value=low, max_value=high, value=value))

        self.assertEqual(number("0", 0.0, 1.0), "1")
        self.assertEqual(number("1", 0.0, 1.0), "0")
        self.assertIsNone(number("7", 7.0, 7.0))
        self.assertIsNone(number("120", 0.0, 100.0))
        self.assertIsNone(number("1.5", 0.0, 100.0))
        self.assertIsNone(number("7", None, None))


ENV = {"CAMERA_HOST": "env-host", "CAMERA_PORT": "8080", "CAMERA_USERNAME": "env-user", "CAMERA_PASSWORD": "pw"}


class TestSettings(unittest.TestCase):
    def test_environment_only(self):
        with patch.dict("os.environ", ENV, clear=True):
            cfg = checkisapi.settings_from_env()
        self.assertEqual((cfg["host"], cfg["port"], cfg["username"], cfg["password"]),
                         ("env-host", 8080, "env-user", "pw"))

    def test_defaults(self):
        with patch.dict("os.environ", {"CAMERA_HOST": "h", "CAMERA_PASSWORD": "pw"}, clear=True):
            cfg = checkisapi.settings_from_env()
        self.assertEqual((cfg["port"], cfg["username"], cfg["ssl"], cfg["verify_ssl"]), (80, "admin", False, True))

    def test_command_line_wins_over_the_environment(self):
        with patch.dict("os.environ", ENV, clear=True):
            cfg = checkisapi.settings_from_env(host="arg-host", port=81, username="arg-user")
        self.assertEqual((cfg["host"], cfg["port"], cfg["username"]), ("arg-host", 81, "arg-user"))

    def test_https_uses_port_443_unless_a_port_is_given(self):
        base = {"CAMERA_HOST": "h", "CAMERA_PASSWORD": "pw"}
        with patch.dict("os.environ", base, clear=True):
            self.assertEqual(checkisapi.settings_from_env(ssl=True)["port"], 443)
            self.assertEqual(checkisapi.settings_from_env(ssl=True, port=8443)["port"], 8443)
            self.assertEqual(checkisapi.settings_from_env()["port"], 80)
        with patch.dict("os.environ", dict(base, CAMERA_SSL="1"), clear=True):
            cfg = checkisapi.settings_from_env()
        self.assertEqual((cfg["ssl"], cfg["port"]), (True, 443))

    def test_ssl_and_certificate_options_win_over_the_environment(self):
        with patch.dict("os.environ", dict(ENV, CAMERA_SSL="0", CAMERA_VERIFY_SSL="1"), clear=True):
            cfg = checkisapi.settings_from_env(ssl=True, verify_ssl=False)
            self.assertEqual((cfg["ssl"], cfg["verify_ssl"]), (True, False))
            cfg = checkisapi.settings_from_env()
            self.assertEqual((cfg["ssl"], cfg["verify_ssl"]), (False, True))
        with patch.dict("os.environ", dict(ENV, CAMERA_VERIFY_SSL="0"), clear=True):
            self.assertFalse(checkisapi.settings_from_env()["verify_ssl"])

    def test_a_host_given_as_a_url(self):
        cases = (
            ("http://cam:8080", {}, {}, ("cam", 8080, False)),
            ("https://cam", {}, {}, ("cam", 443, True)),
            ("HTTPS://cam:8443/", {}, {}, ("cam", 8443, True)),
            ("cam:8080", {}, {}, ("cam", 8080, False)),
            ("https://cam", {"CAMERA_PORT": "9443"}, {}, ("cam", 9443, True)),
            ("http://cam:8080", {"CAMERA_PORT": "81"}, {}, ("cam", 8080, False)),
            ("http://cam", {"CAMERA_SSL": "1"}, {}, ("cam", 80, False)),
            ("http://cam:8080", {}, {"port": 81}, ("cam", 81, False)),
            ("https://cam", {}, {"ssl": False}, ("cam", 80, False)),
            ("http://cam", {}, {"ssl": True}, ("cam", 443, True)),
            ("http://[fe80::1]:8080", {}, {}, ("[fe80::1]", 8080, False)),
        )
        for host, env, given, expected in cases:
            with self.subTest(host=host, env=env, given=given):
                with patch.dict("os.environ", dict({"CAMERA_HOST": host, "CAMERA_PASSWORD": "pw"}, **env),
                                clear=True):
                    cfg = checkisapi.settings_from_env(**given)
                self.assertEqual((cfg["host"], cfg["port"], cfg["ssl"]), expected)

    def test_the_command_line_can_turn_https_and_the_certificate_check_back(self):
        with patch.dict("os.environ", dict(ENV, CAMERA_SSL="1", CAMERA_VERIFY_SSL="0"), clear=True):
            cfg = checkisapi.settings_from_env(ssl=False, verify_ssl=True)
        self.assertEqual((cfg["ssl"], cfg["verify_ssl"], cfg["port"]), (False, True, 8080))

    def test_yes_and_no_in_the_environment(self):
        for value, expected in (("1", True), ("TRUE", True), (" yes ", True), ("on", True),
                                ("0", False), ("false", False), ("No", False), ("off", False), ("", False)):
            with self.subTest(value=value):
                with patch.dict("os.environ", {"CAMERA_HOST": "h", "CAMERA_PASSWORD": "pw", "CAMERA_SSL": value},
                                clear=True):
                    self.assertIs(checkisapi.settings_from_env()["ssl"], expected)

    def test_a_wrong_value_in_the_environment_stops_with_a_message(self):
        for env, word in (({"CAMERA_PORT": "abc"}, "CAMERA_PORT"), ({"CAMERA_PORT": "0"}, "CAMERA_PORT"),
                          ({"CAMERA_PORT": "70000"}, "CAMERA_PORT"), ({"CAMERA_SSL": "maybe"}, "CAMERA_SSL"),
                          ({"CAMERA_VERIFY_SSL": "nope"}, "CAMERA_VERIFY_SSL"),
                          ({"CAMERA_HOST": "ftp://cam"}, "http://"), ({"CAMERA_HOST": "cam:abc"}, "port")):
            with self.subTest(env=env):
                with patch.dict("os.environ", dict({"CAMERA_HOST": "h", "CAMERA_PASSWORD": "pw"}, **env),
                                clear=True), self.assertRaises(SystemExit) as raised:
                    checkisapi.settings_from_env()
                self.assertIn(word, str(raised.exception))

    def test_a_password_given_needs_no_environment_variable(self):
        """python -m pyhik.dump asks for it when CAMERA_PASSWORD is not set."""
        with patch.dict("os.environ", {"CAMERA_HOST": "h"}, clear=True):
            self.assertEqual(checkisapi.settings_from_env(password="typed")["password"], "typed")
        with patch.dict("os.environ", {"CAMERA_HOST": "h"}, clear=True), self.assertRaises(SystemExit):
            checkisapi.settings_from_env()

    def test_an_empty_port_is_the_default(self):
        with patch.dict("os.environ", {"CAMERA_HOST": "h", "CAMERA_PASSWORD": "pw", "CAMERA_PORT": " "}, clear=True):
            self.assertEqual(checkisapi.settings_from_env()["port"], 80)

    def test_host_on_the_command_line_is_enough(self):
        with patch.dict("os.environ", {"CAMERA_PASSWORD": "pw"}, clear=True):
            self.assertEqual(checkisapi.settings_from_env(host="h")["host"], "h")

    def test_password_only_comes_from_the_environment(self):
        with patch.dict("os.environ", ENV, clear=True):
            self.assertEqual(checkisapi.settings_from_env(password="other")["password"], "other")
        with patch.dict("os.environ", {"CAMERA_HOST": "h"}, clear=True):
            with self.assertRaises(SystemExit) as raised:
                checkisapi.settings_from_env()
        self.assertIn("CAMERA_PASSWORD", str(raised.exception))


class RawDevice:
    """Answers request_raw from a {path: (status, body)} table; 404 otherwise."""

    def __init__(self, routes):
        self.routes = routes
        self.requests = []

    def request_raw(self, method, path, body=None, params=None):
        self.requests.append((method, path))
        status, content = self.routes.get(path, (404, b"<ResponseStatus><subStatusCode>notSupport"
                                                     b"</subStatusCode></ResponseStatus>"))
        return RawResponse(status, content)


HNS = b'xmlns="http://www.isapi.org/ver20/XMLSchema"'


def raw_holiday(holiday_id, name, enabled=b"false"):
    return (b"<holiday><id>%s</id><enabled>%s</enabled><holidayName>%s</holidayName>"
            b"<holidayMode>date</holidayMode><holidayDate><startDate>1970-01-01</startDate>"
            b"<endDate>1970-01-01</endDate></holidayDate><holidayWeek><startWeek><monthOfYear>1"
            b"</monthOfYear><sequence>1</sequence></startWeek></holidayWeek></holiday>"
            % (holiday_id, enabled, name))


class TestHolidays(unittest.TestCase):
    LIST = (b"<HolidayList " + HNS + b">" + raw_holiday(b"1", b"Mom birthday", b"true")
            + raw_holiday(b"2", b"Holiday2") + raw_holiday(b"3", b"") + b"</HolidayList>")

    def check(self, routes):
        device, lines = RawDevice(routes), []
        report = checkisapi.Report(lines.append)
        checkisapi.check_holidays(device, report, lines.append)
        return device, report, lines

    def test_each_slot_is_shown(self):
        device, report, lines = self.check({"/ISAPI/System/Holidays": (200, self.LIST)})
        text = "\n".join(lines)
        self.assertIn("   id=1 enabled=true name=a name of 12 characters mode=date", lines)
        self.assertIn("   id=2 enabled=false name='Holiday2' mode=date", lines)
        self.assertIn("   id=3 enabled=false name=empty mode=date", lines)
        self.assertIn("      holidayDate: startDate='1970-01-01', endDate='1970-01-01'", lines)
        self.assertIn("      holidayWeek: startWeek/monthOfYear='1', startWeek/sequence='1'", lines)
        self.assertNotIn("Mom", text, "a name that may be personal is not shown")
        # Only the list: pyHik does not use a holiday's own path.
        self.assertEqual(device.requests, [("GET", "/ISAPI/System/Holidays")])
        self.assertEqual(report.results, [("holidays", "PASS", "3 listed")])

    def test_a_device_without_holidays(self):
        _, report, _ = self.check({})
        self.assertEqual(report.results, [("holidays", "SKIP", "the list: HTTP 404, notSupport")])
        _, report, _ = self.check({"/ISAPI/System/Holidays": (200, b"<html>")})
        self.assertEqual(report.results, [("holidays", "FAIL", "the list: not XML")])

    def test_a_rejected_login_stops_at_once(self):
        with self.assertRaises(ISAPIAuthError) as raised:
            self.check({"/ISAPI/System/Holidays": (401, b"")})
        self.assertEqual(raised.exception.status_code, 401)

    def test_a_list_that_is_not_permitted_fails_the_report(self):
        """As in the other checks: a 403 fails the report, and the run goes on."""
        device, lines = RawDevice({"/ISAPI/System/Holidays": (403, b"")}), []
        report = checkisapi.Report(lines.append)
        checkisapi._unless_not_permitted(report, "holidays", checkisapi.check_holidays, device, report,
                                         lines.append)
        self.assertEqual(report.results, [("holidays", "FAIL", "not permitted: ISAPIAuthError: Forbidden, status=403")])

    def test_holiday_names(self):
        for name, shown in (("", "empty"), ("Holiday12", "'Holiday12'"), ("holiday 3", "'holiday 3'"),
                            ("7", "'7'"), ("Christmas", "a name of 9 characters")):
            with self.subTest(name=name):
                self.assertEqual(checkisapi._holiday_name(name), shown)


class TestIoProxy(unittest.TestCase):
    INPUTS = (b"<IOProxyInputPortList " + HNS + b"><IOProxyInputPort><id>201</id><inputIOPortID>1</inputIOPortID>"
              b"<sourceInputPortDescriptor><ipAddress>192.168.1.64</ipAddress><userName>admin</userName>"
              b"<password>cam-secret</password></sourceInputPortDescriptor></IOProxyInputPort>"
              b"<IOProxyInputPort><id>202</id></IOProxyInputPort><IOProxyInputPort><id>301</id>"
              b"</IOProxyInputPort></IOProxyInputPortList>")
    OUTPUTS = (b"<IOProxyOutputPortList " + HNS + b"><IOProxyOutputPort><id>201</id>"
               b"<password>cam-secret</password></IOProxyOutputPort></IOProxyOutputPortList>")
    STATUS = (b"<IOPortStatusList " + HNS + b"><IOPortStatus><ioPortID>201</ioPortID><ioState>inactive</ioState>"
              b"</IOPortStatus></IOPortStatusList>")

    def check(self, routes):
        device, lines = RawDevice(routes), []
        report = checkisapi.Report(lines.append)
        checkisapi.check_io_proxy(device, report, lines.append)
        return device, report, lines

    def test_ports_and_their_endpoints(self):
        device, report, lines = self.check({
            "/ISAPI/ContentMgmt/IOProxy/inputs": (200, self.INPUTS),
            "/ISAPI/ContentMgmt/IOProxy/outputs": (200, self.OUTPUTS),
            "/ISAPI/ContentMgmt/IOProxy/status": (200, self.STATUS),
            "/ISAPI/System/IO/inputs/201/status": (200, b"<IOPortStatus><ioState>active</ioState></IOPortStatus>"),
        })
        text = "\n".join(lines)
        for private in ("cam-secret", "admin", "192.168.1.64"):
            self.assertNotIn(private, text)
        self.assertIn("   /ISAPI/ContentMgmt/IOProxy/inputs: HTTP 200, ports 201, 202, 301", lines)
        self.assertIn("   /ISAPI/ContentMgmt/IOProxy/status: HTTP 200, states inactive", lines)
        self.assertIn("   /ISAPI/System/IO/inputs/201/status: HTTP 200, ioState active", lines)
        self.assertIn("   /ISAPI/System/IO/inputs/202: HTTP 404, notSupport", lines)
        # The first two ports of each kind, and only GETs.
        self.assertNotIn("/ISAPI/System/IO/inputs/301", text)
        self.assertEqual({method for method, _ in device.requests}, {"GET"})
        self.assertIn(("GET", "/ISAPI/System/IO/outputs/201/status"), device.requests)
        self.assertFalse(any("/trigger" in path for _, path in device.requests))
        self.assertEqual(report.results, [("io-proxy", "PASS", "3 input(s), 1 output(s)")])

    def test_no_camera_with_an_alarm_port(self):
        device, report, _ = self.check({})
        self.assertEqual(report.results, [("io-proxy", "SKIP", "no camera on this device has an alarm port "
                                           "(inputs: HTTP 404, notSupport, outputs: HTTP 404, notSupport)")])
        self.assertEqual(len(device.requests), 3)

    def test_a_list_that_is_not_permitted_fails_the_report(self):
        device, lines = RawDevice({"/ISAPI/ContentMgmt/IOProxy/inputs": (403, b"")}), []
        report = checkisapi.Report(lines.append)
        checkisapi._unless_not_permitted(report, "io-proxy", checkisapi.check_io_proxy, device, report,
                                         lines.append)
        self.assertEqual(report.results, [("io-proxy", "FAIL", "not permitted: ISAPIAuthError: Forbidden, status=403")])
        self.assertEqual(len(device.requests), 1)

    def test_a_port_endpoint_that_is_not_permitted_is_shown(self):
        """Whether the NVR answers them is what the report is for: a 403 is that answer."""
        _, report, lines = self.check({
            "/ISAPI/ContentMgmt/IOProxy/inputs": (200, self.INPUTS),
            "/ISAPI/System/IO/inputs/201": (403, b""),
        })
        self.assertIn("   /ISAPI/System/IO/inputs/201: HTTP 403", lines)
        self.assertEqual(report.results[0][:2], ("io-proxy", "PASS"))

    def test_a_rejected_login_stops_at_once(self):
        device = RawDevice({"/ISAPI/ContentMgmt/IOProxy/inputs": (401, b"")})
        with self.assertRaises(ISAPIAuthError):
            checkisapi.check_io_proxy(device, checkisapi.Report(lambda line: None), lambda line: None)
        self.assertEqual(len(device.requests), 1)


class TestMain(unittest.TestCase):
    def test_asks_for_the_environment_variables(self):
        with patch.dict("os.environ", {}, clear=True):
            with self.assertRaises(SystemExit) as raised:
                checkisapi.main([])
        self.assertIn("CAMERA_HOST", str(raised.exception))
        self.assertIn("--host", str(raised.exception))

    def test_host_port_and_username_reach_the_client_and_the_checks(self):
        with patch.object(checkisapi, "client_from_env") as client, \
                patch.object(checkisapi, "run", return_value=0) as run:
            self.assertEqual(checkisapi.main(["--host", "h", "--port", "81", "--username", "u", "--bad-password"]), 0)
        expected = {"host": "h", "port": 81, "username": "u", "ssl": None, "verify_ssl": None}
        client.assert_called_once_with(**expected)
        self.assertEqual(run.call_args.kwargs["overrides"], expected)

    def test_ssl_and_no_verify_reach_the_client_and_the_checks(self):
        with patch.object(checkisapi, "client_from_env") as client, \
                patch.object(checkisapi, "run", return_value=0) as run:
            checkisapi.main(["--ssl", "--no-verify"])
        expected = {"host": None, "port": None, "username": None, "ssl": True, "verify_ssl": False}
        client.assert_called_once_with(**expected)
        self.assertEqual(run.call_args.kwargs["overrides"], expected)

    def test_a_rejected_login_stops_with_the_reason(self):
        lines = []
        with patch.object(checkisapi, "client_from_env"), \
                patch.object(checkisapi, "run", side_effect=ISAPIAuthError("Invalid credentials", 401)), \
                patch("builtins.print", side_effect=lambda *a: lines.append(" ".join(map(str, a)))):
            self.assertEqual(checkisapi.main([]), 2)
        self.assertTrue(lines[-1].startswith("the device rejected the login, stopping"), lines)

    def test_holidays_and_io_proxy(self):
        for argv, expected in (([], (False, False)), (["--holidays"], (True, False)),
                               (["--io-proxy"], (False, True)), (["--all"], (True, True))):
            with self.subTest(argv=argv), patch.object(checkisapi, "client_from_env"), \
                    patch.object(checkisapi, "run", return_value=0) as run:
                checkisapi.main(argv)
                self.assertEqual((run.call_args.kwargs["holidays"], run.call_args.kwargs["io_proxy"]), expected)

    def test_no_ssl_and_verify_reach_the_client_and_the_checks(self):
        with patch.object(checkisapi, "client_from_env") as client, \
                patch.object(checkisapi, "run", return_value=0) as run:
            checkisapi.main(["--no-ssl", "--verify"])
        expected = {"host": None, "port": None, "username": None, "ssl": False, "verify_ssl": True}
        client.assert_called_once_with(**expected)
        self.assertEqual(run.call_args.kwargs["overrides"], expected)

    def test_a_port_that_is_not_a_number_is_refused(self):
        for port in ("abc", "0", "65536"):
            with self.subTest(port=port):
                with patch.object(checkisapi, "client_from_env") as client, patch("sys.stderr"), \
                        self.assertRaises(SystemExit) as raised:
                    checkisapi.main(["--port", port])
                self.assertEqual(raised.exception.code, 2)
                client.assert_not_called()

    def test_not_given_means_the_environment(self):
        with patch.object(checkisapi, "client_from_env") as client, \
                patch.object(checkisapi, "run", return_value=0):
            checkisapi.main([])
        client.assert_called_once_with(host=None, port=None, username=None, ssl=None, verify_ssl=None)

    def test_the_connection_is_closed_whatever_happens(self):
        for outcome, code in ((0, 0), (1, 1), (E401, 2), (E503, 2), (NO_CONNECTION, 2)):
            with self.subTest(outcome):
                with patch.object(checkisapi, "client_from_env") as client, patch("builtins.print"), \
                        patch.object(checkisapi, "run", side_effect=[outcome]):
                    self.assertEqual(checkisapi.main([]), code)
                client.return_value.close.assert_called_once_with()

    def test_path_without_write_is_refused(self):
        with patch.object(checkisapi, "client_from_env") as client, patch("sys.stderr"), \
                self.assertRaises(SystemExit) as raised:
            checkisapi.main(["--path", "WDR/mode"])
        self.assertEqual(raised.exception.code, 2)
        client.assert_not_called()

    def test_path_goes_with_write_or_all(self):
        for flag in ("--write", "--all"):
            with self.subTest(flag):
                with patch.object(checkisapi, "client_from_env"), \
                        patch.object(checkisapi, "run", return_value=0) as run:
                    checkisapi.main([flag, "--path", "WDR/mode"])
                self.assertEqual(run.call_args.args[3:5], (True, "WDR/mode"))


class TestBadPassword(unittest.TestCase):
    def check(self, client_error, camera_id, auth_failed):
        client = MagicMock()
        client.get_image_channels.side_effect = client_error
        camera = MagicMock(get_id=camera_id, auth_failed=auth_failed)
        report = checkisapi.Report(lambda line: None)
        with patch.dict("os.environ", ENV, clear=True), \
                patch.object(checkisapi, "ISAPIClient", return_value=client) as new_client, \
                patch("pyhik.hikvision.HikCamera", return_value=camera) as new_camera:
            checkisapi.check_bad_password(report, lambda line: None, {"host": "arg-host"})
        self.assertEqual(new_client.call_args.kwargs["password"], "pw-wrong")
        self.assertEqual(new_camera.call_args.args, ("http://arg-host", 8080, "env-user", "pw-wrong", True))
        client.close.assert_called_once_with()
        return [(name.split("(")[1].rstrip(")"), status) for name, status, _ in report.results]

    def test_both_clients_report_it(self):
        self.assertEqual(self.check(E401, None, True),
                         [("ISAPIClient", "PASS"), ("HikCamera.auth_failed", "PASS")])

    def test_a_device_that_accepts_the_wrong_password_fails(self):
        self.assertEqual(self.check(None, "DS-2CD2385G1-I20190101AAWRD12345678", False),
                         [("ISAPIClient", "FAIL"), ("HikCamera.auth_failed", "FAIL")])

    def test_a_host_given_as_a_url_gets_no_second_scheme(self):
        camera = MagicMock(get_id=None, auth_failed=True)
        with patch.dict("os.environ", dict(ENV, CAMERA_HOST="http://cam:8081"), clear=True), \
                patch.object(checkisapi, "ISAPIClient") as new_client, \
                patch("pyhik.hikvision.HikCamera", return_value=camera) as new_camera:
            new_client.return_value.get_image_channels.side_effect = E401
            checkisapi.check_bad_password(checkisapi.Report(lambda line: None), lambda line: None)
        self.assertEqual(new_client.call_args.kwargs["host"], "cam")
        self.assertEqual(new_client.call_args.kwargs["port"], 8081)
        self.assertEqual(new_camera.call_args.args[:2], ("http://cam", 8081))

    def test_another_error_is_not_an_authentication_failure(self):
        self.assertEqual(self.check(NO_CONNECTION, None, False),
                         [("ISAPIClient", "FAIL"), ("HikCamera.auth_failed", "FAIL")])


class LoginCounter(BaseHTTPRequestHandler):
    """A device on this machine that rejects every login, and counts them."""

    logins = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        scheme = self.headers.get("Authorization", "").split(" ")[0]
        if scheme:
            self.logins.append((scheme, self.path))
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Digest realm="IP Camera", qop="auth", nonce="0123abcd"')
        self.send_header("Content-Length", "0")
        self.end_headers()


class TestBadPasswordLogins(unittest.TestCase):
    """What the docs say --bad-password costs: each client tries Digest and Basic."""

    def test_four_failed_logins(self):
        server = HTTPServer(("127.0.0.1", 0), LoginCounter)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        LoginCounter.logins = []
        env = {"CAMERA_HOST": "127.0.0.1", "CAMERA_PORT": str(server.server_port), "CAMERA_PASSWORD": "pw"}
        report = checkisapi.Report(lambda line: None)
        with patch.dict("os.environ", env, clear=True), \
                patch.object(logging.getLogger("pyhik"), "disabled", True):
            checkisapi.check_bad_password(report, lambda line: None)
        self.assertEqual([status for _, status, _ in report.results], ["PASS", "PASS"])
        self.assertEqual(sorted(scheme for scheme, _ in LoginCounter.logins),
                         ["Basic", "Basic", "Digest", "Digest"])


class TestPackageCommand(unittest.TestCase):
    """python -m pyhik <command>"""

    def run_main(self, argv):
        with patch("builtins.print"):
            return pyhik_main.main(argv)

    def test_no_command_prints_the_usage(self):
        self.assertEqual(self.run_main([]), 2)
        self.assertEqual(self.run_main(["--help"]), 0)

    def test_unknown_command(self):
        self.assertEqual(self.run_main(["nope"]), 2)

    def test_checkisapi_gets_the_rest_of_the_arguments(self):
        with patch.object(checkisapi, "main", return_value=7) as run:
            self.assertEqual(pyhik_main.main(["checkisapi", "--write", "--path", "WDR/enabled"]), 7)
        run.assert_called_once_with(["--write", "--path", "WDR/enabled"])

    def test_checkisapi_help(self):
        with patch("sys.stdout"), self.assertRaises(SystemExit) as raised:
            pyhik_main.main(["checkisapi", "--help"])
        self.assertEqual(raised.exception.code, 0)


if __name__ == "__main__":
    unittest.main()
