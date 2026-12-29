"""Tests for python -m pyhik dump."""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import requests

from pyhik import dump as dump_module
from pyhik.dump import (
    EXIT_FAILED,
    EXIT_OK,
    EXIT_PARTIAL,
    clean_stream,
    complete_parts,
    dump,
    main,
    parse_channel_ids,
    parse_device_info,
    parse_proxy_cameras,
    record_stream,
    redact,
    safe_name,
    stream_boundary,
    strip_pictures,
)
from pyhik.isapi import ISAPIClient, ISAPIConnectionError, RawResponse
from test.test_hikvision import make_camera, stream_once

FIXTURES = Path(__file__).parent / "fixtures"
CAPS = (FIXTURES / "devices" / "DS-2CD2385G1-firmware-unknown" / "image_capabilities_fixed_basic-DS-2CD2385G1.xml").read_bytes()
VALUES = (FIXTURES / "devices" / "DS-2CD2385G1-firmware-unknown" / "image_values_fixed_basic-DS-2CD2385G1.xml").read_bytes()
NS = b'xmlns="http://www.hikvision.com/ver20/XMLSchema"'


def device_info(model=b"DS-2CD2385G1-I", device_type=b"IPCamera"):
    return (
        b'<?xml version="1.0" encoding="UTF-8"?><DeviceInfo version="2.0" ' + NS + b">"
        b"<deviceName>Front door</deviceName><deviceID>abc-123</deviceID>"
        b"<model>" + model + b"</model><serialNumber>DS-2CD2385G1-I20200101AAWRD12345678</serialNumber>"
        b"<macAddress>aa:bb:cc:dd:ee:ff</macAddress><firmwareVersion>V5.6.3</firmwareVersion>"
        b"<firmwareReleasedDate>build 200101</firmwareReleasedDate>"
        b"<deviceType>" + device_type + b"</deviceType></DeviceInfo>"
    )


def channel_list(*ids):
    entries = b"".join(b"<ImageChannel><id>%s</id></ImageChannel>" % i.encode() for i in ids)
    return b"<ImageChannellist " + NS + b">" + entries + b"</ImageChannellist>"


NOT_SUPPORTED = b"<ResponseStatus><statusCode>4</statusCode><subStatusCode>notSupport</subStatusCode></ResponseStatus>"


class FakeClient:
    """Answers GET requests from a {path: (status, body)} table; 404 otherwise.

    An exception in the table is raised instead, as a timeout would be.
    """

    # The client's own error mapping, as checkisapi.detect_proxy sees it.
    _get_raw_ok = ISAPIClient._get_raw_ok
    _raise_if_unauthorized = staticmethod(ISAPIClient._raise_if_unauthorized)

    def __init__(self, routes):
        self.routes = routes
        self.requests = []
        self.closed = False

    def request_raw(self, method, endpoint, body=None, params=None):
        self.requests.append((method, endpoint, body))
        answer = self.routes.get(endpoint, (404, NOT_SUPPORTED))
        if isinstance(answer, Exception):
            raise answer
        status, content = answer
        return RawResponse(status, content)

    def paths(self):
        return [endpoint for _, endpoint, _ in self.requests]

    def close(self):
        self.closed = True


def camera_routes(info=None):
    return {
        "/ISAPI/System/deviceInfo": (200, info or device_info()),
        "/ISAPI/Image/channels": (200, channel_list("1")),
        "/ISAPI/Image/channels/1/capabilities": (200, CAPS),
        "/ISAPI/Image/channels/1": (200, VALUES),
    }


class DumpTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.output = Path(self._tmp.name) / "out"
        self.messages = []

    def tearDown(self):
        self._tmp.cleanup()

    def run_dump(self, client, **kwargs):
        return dump(client, self.output, log=self.messages.append, **kwargs)

    def files(self):
        return sorted(p.name for p in self.output.iterdir())


class TestCamera(DumpTestCase):
    def test_saves_the_documents_byte_for_byte(self):
        client = FakeClient(camera_routes())
        self.assertEqual(self.run_dump(client), EXIT_OK)
        self.assertEqual(
            self.files(),
            [
                "device-DS-2CD2385G1-I.txt",
                "image_capabilities-DS-2CD2385G1-I-ch1.xml",
                "image_channels_list-DS-2CD2385G1-I.xml",
                "image_values-DS-2CD2385G1-I-ch1.xml",
            ],
        )
        self.assertEqual((self.output / "image_capabilities-DS-2CD2385G1-I-ch1.xml").read_bytes(), CAPS)
        self.assertEqual((self.output / "image_values-DS-2CD2385G1-I-ch1.xml").read_bytes(), VALUES)
        # The full path is shown, and where to send the files.
        self.assertIn(str(self.output.resolve()), self.messages[-2])
        self.assertIn("https://github.com/mezz64/pyHik/issues/new/choose", self.messages[-1])
        # Which form fits which case: a device that works shares its files for the tests.
        self.assertIn("\"Share a device's files\" if the device works", self.messages[-1])
        self.assertIn("\"Camera\" or \"NVR\" to report a problem", self.messages[-1])

    def test_names_in_image_documents_are_redacted(self):
        """However the channel list was read; every other byte is kept."""
        for proxy in (None, False):
            with self.subTest(proxy=proxy):
                routes = camera_routes()
                base = "/ISAPI/Image/channels"
                originals = {}
                for endpoint, stem in ((base, "image_channels_list-DS-2CD2385G1-I"),
                                       (base + "/1/capabilities", "image_capabilities-DS-2CD2385G1-I-ch1"),
                                       (base + "/1", "image_values-DS-2CD2385G1-I-ch1")):
                    content = routes[endpoint][1].replace(b"</id>", b"</id>\r\n<name>Entr\xe9e</name>", 1)
                    self.assertIn(b"<name>", content)
                    routes[endpoint] = (200, content)
                    originals[stem] = content
                self.run_dump(FakeClient(routes), proxy=proxy)
                for stem, content in originals.items():
                    self.assertEqual((self.output / (stem + ".xml")).read_bytes(),
                                     content.replace(b"Entr\xe9e", b"REDACTED"))

    def test_the_summary_does_not_name_the_host(self):
        for host in ("192.168.1.64", "front-door.example"):
            with self.subTest(host=host):
                routes = camera_routes()
                routes["/ISAPI/Image/channels/1"] = ISAPIConnectionError("Cannot connect to %s" % host)
                client = FakeClient(routes)
                client.host = host
                self.run_dump(client)
                summary = (self.output / "device-DS-2CD2385G1-I.txt").read_text()
                self.assertNotIn(host, summary)
                self.assertIn("not read: /ISAPI/Image/channels/1 (no answer (Cannot connect to the device))",
                              summary)

    def test_only_read_requests_are_sent(self):
        client = FakeClient(camera_routes())
        self.run_dump(client)
        self.assertEqual({method for method, _, _ in client.requests}, {"GET"})
        self.assertTrue(all(body is None for _, _, body in client.requests))

    def test_summary_leaves_out_identifying_fields(self):
        self.run_dump(FakeClient(camera_routes()))
        summary = (self.output / "device-DS-2CD2385G1-I.txt").read_text()
        for expected in ("model: DS-2CD2385G1-I", "deviceType: IPCamera", "firmwareVersion: V5.6.3",
                         "endpoints: camera", "channels: 1", "pyhik: "):
            self.assertIn(expected, summary)
        for private in ("Front door", "abc-123", "AAWRD12345678", "aa:bb:cc:dd:ee:ff"):
            self.assertNotIn(private, summary)

    def test_camera_without_a_channel_list_uses_channel_1(self):
        routes = camera_routes()
        del routes["/ISAPI/Image/channels"]
        self.assertEqual(self.run_dump(FakeClient(routes)), EXIT_PARTIAL)
        self.assertIn("image_capabilities-DS-2CD2385G1-I-ch1.xml", self.files())
        self.assertIn("not read: /ISAPI/Image/channels (HTTP 404 (notSupport))",
                      (self.output / "device-DS-2CD2385G1-I.txt").read_text())

    def test_missing_values_document_is_reported_and_the_rest_saved(self):
        routes = camera_routes()
        routes["/ISAPI/Image/channels/1"] = (403, b"<ResponseStatus><subStatusCode>lowPrivilege</subStatusCode></ResponseStatus>")
        self.assertEqual(self.run_dump(FakeClient(routes)), EXIT_PARTIAL)
        self.assertNotIn("image_values-DS-2CD2385G1-I-ch1.xml", self.files())
        self.assertIn("image_capabilities-DS-2CD2385G1-I-ch1.xml", self.files())
        self.assertTrue(any("HTTP 403 (lowPrivilege)" in m for m in self.messages))

    def test_rejected_login_stops_without_writing(self):
        client = FakeClient({"/ISAPI/System/deviceInfo": (401, b"")})
        self.assertEqual(self.run_dump(client), EXIT_FAILED)
        self.assertFalse(self.output.exists())
        self.assertEqual(len(client.requests), 1)

    def test_unreadable_device_info_still_saves_the_documents(self):
        routes = camera_routes()
        routes["/ISAPI/System/deviceInfo"] = (200, b"<html>login</html>")
        self.assertEqual(self.run_dump(FakeClient(routes)), EXIT_OK)
        self.assertIn("image_values-unknown-ch1.xml", self.files())
        self.assertIn("device-unknown.txt", self.files())

    def test_only_the_requested_channels(self):
        routes = camera_routes()
        routes["/ISAPI/Image/channels"] = (200, channel_list("1", "2"))
        self.run_dump(FakeClient(routes), channels=["1"])
        self.assertNotIn("image_values-DS-2CD2385G1-I-ch2.xml", self.files())


class TestNewFolder(unittest.TestCase):
    """Without --output, the folder is named as the test fixtures' folders are."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(tmp.name)

    def folders(self):
        return sorted(path.name for path in Path(".").iterdir())

    def run_dump(self, info=None, routes=None):
        messages = []
        code = dump(FakeClient(routes or camera_routes(info)), log=messages.append)
        return code, messages

    def test_named_after_the_model_and_the_firmware(self):
        code, messages = self.run_dump()
        self.assertEqual(code, EXIT_OK)
        self.assertEqual(self.folders(), ["DS-2CD2385G1-I-V5.6.3"])
        self.assertTrue((Path(self.folders()[0]) / "device-DS-2CD2385G1-I.txt").is_file())
        self.assertTrue(any(str(Path(self.folders()[0]).resolve()) in message for message in messages))

    def test_an_earlier_dump_is_not_written_over(self):
        self.run_dump()
        earlier = Path("DS-2CD2385G1-I-V5.6.3") / "device-DS-2CD2385G1-I.txt"
        earlier.write_text("earlier", encoding="utf-8")
        self.run_dump()
        self.run_dump()
        self.assertEqual(self.folders(), [
            "DS-2CD2385G1-I-V5.6.3", "DS-2CD2385G1-I-V5.6.3-2", "DS-2CD2385G1-I-V5.6.3-3"])
        self.assertEqual(earlier.read_text(encoding="utf-8"), "earlier")

    def test_what_a_folder_name_cannot_hold_is_replaced(self):
        self.run_dump(device_info(model=b"DS/2CD 2385").replace(b"V5.6.3", b"V5.6.3 build:1"))
        self.assertEqual(self.folders(), ["DS_2CD_2385-V5.6.3_build_1"])

    def test_without_a_firmware(self):
        self.run_dump(device_info().replace(b"<firmwareVersion>V5.6.3</firmwareVersion>", b""))
        self.assertEqual(self.folders(), ["DS-2CD2385G1-I-firmware-unknown"])

    def test_without_a_model_it_has_the_time(self):
        routes = camera_routes()
        routes["/ISAPI/System/deviceInfo"] = (403, b"")
        self.run_dump(routes=routes)
        [name] = self.folders()
        self.assertRegex(name, r"^pyhik-dump-\d{8}-\d{6}$")

    def test_a_rejected_login_makes_no_folder(self):
        code, _ = self.run_dump(routes={"/ISAPI/System/deviceInfo": (401, b"")})
        self.assertEqual(code, EXIT_FAILED)
        self.assertEqual(self.folders(), [])

    def test_the_command_uses_it_without_output(self):
        env = {"CAMERA_HOST": "192.168.1.64", "CAMERA_PASSWORD": "secret"}
        with patch.dict("os.environ", env, clear=True), patch("builtins.print"), \
                patch.object(dump_module.sys.stdin, "isatty", return_value=False), \
                patch.object(dump_module, "ISAPIClient", return_value=FakeClient(camera_routes())):
            self.assertEqual(main([]), EXIT_OK)
        self.assertEqual(self.folders(), ["DS-2CD2385G1-I-V5.6.3"])


class TestNvr(DumpTestCase):
    def routes(self):
        return {
            "/ISAPI/System/deviceInfo": (200, device_info(b"DS-7608NXI-K2", b"NVR")),
            "/ISAPI/ContentMgmt/ImageProxy/channels": (200, channel_list("1", "2", "2")),
            "/ISAPI/ContentMgmt/ImageProxy/channels/1/capabilities": (200, CAPS),
            "/ISAPI/ContentMgmt/ImageProxy/channels/1": (200, VALUES),
            # Channel 2's camera cannot be proxied.
        }

    def test_detected_and_read_through_the_proxy(self):
        client = FakeClient(self.routes())
        self.assertEqual(self.run_dump(client), EXIT_PARTIAL)
        self.assertEqual(
            self.files(),
            [
                "device-DS-7608NXI-K2.txt",
                "image_capabilities-DS-7608NXI-K2-ch1.xml",
                "image_channels_list-DS-7608NXI-K2.xml",
                "image_values-DS-7608NXI-K2-ch1.xml",
            ],
        )
        paths = [endpoint for _, endpoint, _ in client.requests]
        self.assertFalse(any(p.startswith("/ISAPI/Image/") for p in paths))
        # The repeated ID 2 is read once.
        self.assertEqual(paths.count("/ISAPI/ContentMgmt/ImageProxy/channels/2"), 1)
        summary = (self.output / "device-DS-7608NXI-K2.txt").read_text()
        self.assertIn("endpoints: NVR proxy", summary)
        self.assertIn("channels: 1, 2", summary)

    def test_the_camera_on_each_channel_is_named(self):
        routes = self.routes()
        routes["/ISAPI/ContentMgmt/InputProxy/channels"] = (200, INPUT_PROXY_LIST)
        client = FakeClient(routes)
        self.run_dump(client)
        summary = (self.output / "device-DS-7608NXI-K2.txt").read_text()
        self.assertIn("camera on channel 1: DS-2CD2385G1-I, firmware V5.6.5 build 190923\n", summary)
        self.assertIn("camera on channel 2: model not given, firmware not given\n", summary)
        for private in ("192.168.1.64", "admin", "secret", "Front door", "SERIAL123", "dev-id-9"):
            self.assertNotIn(private, summary)
        # Read only, and not saved.
        self.assertIn(("GET", "/ISAPI/ContentMgmt/InputProxy/channels", None), client.requests)
        self.assertFalse(any("InputProxy" in name or "input_proxy" in name for name in self.files()))

    def test_camera_models_that_cannot_be_read_are_noted_only(self):
        client = FakeClient(self.routes())
        self.assertEqual(self.run_dump(client), EXIT_PARTIAL, "channel 2 only, as before")
        summary = (self.output / "device-DS-7608NXI-K2.txt").read_text()
        self.assertIn("camera models: not read (HTTP 404 (notSupport))", summary)
        self.assertNotIn("not read: /ISAPI/ContentMgmt/InputProxy", summary)
        routes = self.routes()
        routes["/ISAPI/ContentMgmt/ImageProxy/channels/2/capabilities"] = (200, CAPS)
        routes["/ISAPI/ContentMgmt/ImageProxy/channels/2"] = (200, VALUES)
        self.assertEqual(self.run_dump(FakeClient(routes)), EXIT_OK)

    def test_a_camera_is_not_asked_for_camera_models(self):
        client = FakeClient(camera_routes())
        self.run_dump(client)
        self.assertNotIn(("GET", "/ISAPI/ContentMgmt/InputProxy/channels", None), client.requests)
        self.assertNotIn("camera", (self.output / "device-DS-2CD2385G1-I.txt").read_text().replace(
            "endpoints: camera", ""))

    def test_proxy_can_be_forced_either_way(self):
        client = FakeClient(camera_routes())
        self.run_dump(client, proxy=True)
        self.assertIn(("GET", "/ISAPI/ContentMgmt/ImageProxy/channels", None), client.requests)
        client = FakeClient(self.routes())
        self.run_dump(client, proxy=False)
        self.assertIn(("GET", "/ISAPI/Image/channels", None), client.requests)

    def test_a_recorder_that_does_not_say_nvr(self):
        """As checkisapi decides: the camera endpoints, then the proxy ones."""
        for info in (device_info(b"DS-7608NXI-K2", b"HVR"), device_info(b"DS-7608NXI-K2", b"IPC"),
                     b"<html>starting</html>"):
            with self.subTest(info=info[-40:]):
                routes = self.routes()
                routes["/ISAPI/System/deviceInfo"] = (200, info)
                routes["/ISAPI/Image/channels"] = (503, b"<ResponseStatus><subStatusCode>serviceUnavailable"
                                                         b"</subStatusCode></ResponseStatus>")
                client = FakeClient(routes)
                self.assertEqual(self.run_dump(client), EXIT_PARTIAL, "channel 2 only, as before")
                self.assertIn("proxy endpoints: yes (the proxy endpoints work)", self.messages)
                if info.startswith(b"<html>"):
                    self.assertTrue(any(m.startswith("device type: unknown (could not read it: ")
                                        for m in self.messages), self.messages)
                self.assertTrue(any(name.startswith("image_values-") and name.endswith("-ch1.xml")
                                    for name in self.files()))
                # Each channel list is read once, and the one the detection read is saved.
                self.assertEqual(client.paths().count("/ISAPI/ContentMgmt/ImageProxy/channels"), 1)
                self.assertEqual(client.paths().count("/ISAPI/Image/channels"), 1)
                self.assertEqual(client.paths().count("/ISAPI/System/deviceInfo"), 1)
                self.messages.clear()

    def test_a_device_that_lists_no_channel_at_all(self):
        routes = self.routes()
        routes["/ISAPI/System/deviceInfo"] = (200, device_info(b"X", b"IPC"))
        del routes["/ISAPI/ContentMgmt/ImageProxy/channels"]
        client = FakeClient(routes)
        self.assertEqual(self.run_dump(client), EXIT_PARTIAL)
        summary = (self.output / "device-X.txt").read_text()
        self.assertIn("not read: /ISAPI/Image/channels (HTTP 404 (notSupport))", summary)
        self.assertEqual(client.paths().count("/ISAPI/Image/channels"), 1, "not asked again")

    def test_an_offline_camera_does_not_stop_the_dump(self):
        """One channel times out: noted under "not read", the others saved, the summary written."""
        routes = self.routes()
        routes["/ISAPI/ContentMgmt/ImageProxy/channels"] = (200, channel_list("1", "2", "3"))
        routes["/ISAPI/ContentMgmt/ImageProxy/channels/2/capabilities"] = ISAPIConnectionError("Read timed out")
        routes["/ISAPI/ContentMgmt/ImageProxy/channels/3/capabilities"] = (200, CAPS)
        routes["/ISAPI/ContentMgmt/ImageProxy/channels/3"] = (200, VALUES)
        client = FakeClient(routes)
        self.assertEqual(self.run_dump(client), EXIT_PARTIAL)
        self.assertIn("image_values-DS-7608NXI-K2-ch3.xml", self.files())
        summary = (self.output / "device-DS-7608NXI-K2.txt").read_text()
        self.assertIn("not read: /ISAPI/ContentMgmt/ImageProxy/channels/2/capabilities (no answer (Read timed out))",
                      summary)
        self.assertIn("not read: /ISAPI/ContentMgmt/ImageProxy/channels/2 (skipped: the channel did not answer)",
                      summary)
        self.assertNotIn("/ISAPI/ContentMgmt/ImageProxy/channels/2", client.paths())

    def test_no_answer_anywhere_after_the_device_info(self):
        routes = self.routes()
        routes["/ISAPI/ContentMgmt/InputProxy/channels"] = ISAPIConnectionError("Read timed out")
        routes["/ISAPI/Event/triggers"] = ISAPIConnectionError("Read timed out")
        client = FakeClient(routes)
        self.assertEqual(self.run_dump(client, with_events=True), EXIT_PARTIAL)
        summary = (self.output / "device-DS-7608NXI-K2.txt").read_text()
        self.assertIn("camera models: not read (no answer)", summary)
        # Once: for the event documents, where the video channel list is not optional.
        self.assertEqual(summary.count("not read: /ISAPI/ContentMgmt/InputProxy/channels"), 1)
        self.assertIn("not read: /ISAPI/Event/triggers (no answer (Read timed out))", summary)
        self.assertNotIn("/Event/triggers", client.paths(), "the next endpoint would wait as long")

    def test_a_rejected_login_on_the_way_stops_at_once(self):
        routes = self.routes()
        routes["/ISAPI/ContentMgmt/ImageProxy/channels/1"] = (401, b"")
        client = FakeClient(routes)
        self.assertEqual(self.run_dump(client, with_events=True, stream_seconds=5,
                                       open_stream=lambda e, t: self.fail("stream opened")), EXIT_FAILED)
        self.assertEqual(client.paths()[-1], "/ISAPI/ContentMgmt/ImageProxy/channels/1")
        summary = (self.output / "device-DS-7608NXI-K2.txt").read_text()
        self.assertIn("stopped: the device rejected the login at /ISAPI/ContentMgmt/ImageProxy/channels/1 "
                      "(HTTP 401)", summary)

    def test_a_channel_list_that_is_not_permitted(self):
        routes = camera_routes(device_info(b"X", b"IPC"))
        routes["/ISAPI/Image/channels"] = (403, b"<ResponseStatus><subStatusCode>lowPrivilege</subStatusCode>"
                                                b"</ResponseStatus>")
        client = FakeClient(routes)
        self.assertEqual(self.run_dump(client), EXIT_PARTIAL)
        self.assertIn("not read: /ISAPI/Image/channels (HTTP 403 (lowPrivilege))",
                      (self.output / "device-X.txt").read_text())

    def test_a_rejected_login_while_detecting_writes_nothing(self):
        routes = camera_routes(device_info(b"X", b"IPC"))
        routes["/ISAPI/Image/channels"] = (401, b"")
        client = FakeClient(routes)
        self.assertEqual(self.run_dump(client), EXIT_FAILED)
        self.assertFalse(self.output.exists())
        self.assertEqual(client.paths(), ["/ISAPI/System/deviceInfo", "/ISAPI/Image/channels"])

    def test_nvr_without_a_channel_list_reads_nothing(self):
        routes = self.routes()
        del routes["/ISAPI/ContentMgmt/ImageProxy/channels"]
        self.assertEqual(self.run_dump(FakeClient(routes)), EXIT_PARTIAL)
        self.assertEqual(self.files(), ["device-DS-7608NXI-K2.txt"])
        self.assertIn("No channels to read.", self.messages)


TRIGGERS = (
    b'<EventTriggerList ' + NS + b'><EventTrigger><id>VMD-1</id><eventType>VMD</eventType>'
    b"<videoInputChannelID>1</videoInputChannelID><EventTriggerNotificationList>"
    b"<EventTriggerNotification><notificationMethod>center</notificationMethod>"
    b"</EventTriggerNotification></EventTriggerNotificationList></EventTrigger></EventTriggerList>"
)
INPUT_PROXY = (
    b"<InputProxyChannelList " + NS + b"><InputProxyChannel><id>1</id><name>Front door</name>"
    b"<sourceInputPortDescriptor><ipAddress>192.168.1.64</ipAddress><managePortNo>8000</managePortNo>"
    b"<userName>admin</userName></sourceInputPortDescriptor></InputProxyChannel></InputProxyChannelList>"
)
INPUT_PROXY_LIST = (
    b"<InputProxyChannelList " + NS + b"><InputProxyChannel><id>1</id><name>Front door</name>"
    b"<sourceInputPortDescriptor><ipAddress>192.168.1.64</ipAddress><userName>admin</userName>"
    b"<password>secret</password><deviceID>dev-id-9</deviceID><model>DS-2CD2385G1-I</model>"
    b"<serialNumber>SERIAL123</serialNumber><firmwareVersion>V5.6.5 build 190923</firmwareVersion>"
    b"</sourceInputPortDescriptor><enableAnr>false</enableAnr></InputProxyChannel>"
    b"<InputProxyChannel><id>2</id><sourceInputPortDescriptor><ipAddress>192.168.1.65</ipAddress>"
    b"</sourceInputPortDescriptor></InputProxyChannel>"
    b"<InputProxyChannel><name>no id</name></InputProxyChannel></InputProxyChannelList>"
)
MOTION = b"<MotionDetection " + NS + b"><enabled>true</enabled></MotionDetection>"


def alert(event_type=b"VMD", state=b"active"):
    return (
        b'<EventNotificationAlert version="2.0" ' + NS + b">"
        b"<ipAddress>192.168.1.64</ipAddress><portNo>80</portNo><macAddress>aa:bb:cc:dd:ee:ff</macAddress>"
        b"<channelID>1</channelID><dateTime>2026-10-28T21:00:00-04:00</dateTime><activePostCount>1</activePostCount>"
        b"<eventType>" + event_type + b"</eventType><eventState>" + state + b"</eventState>"
        b"<channelName>Front door</channelName><eventDescription>Motion alarm</eventDescription>"
        b"</EventNotificationAlert>"
    )


def multipart(*parts):
    body = b""
    for content_type, content in parts:
        body += (b"--boundary\r\nContent-Type: " + content_type + b"\r\nContent-Length: %d\r\n\r\n" % len(content)
                 + content + b"\r\n")
    return body


class FakeStream:
    def __init__(self, status=200, chunks=(), error=None, content_type="multipart/mixed; boundary=boundary"):
        self.status_code = status
        self.chunks = list(chunks)
        self.error = error
        self.closed = False
        self.headers = {"Content-Type": content_type}

    def iter_content(self, chunk_size=None):
        yield from self.chunks
        if self.error is not None:
            raise self.error

    def close(self):
        self.closed = True


class TestEvents(DumpTestCase):
    def routes(self):
        routes = camera_routes()
        routes.update({
            "/ISAPI/Event/triggers": (200, TRIGGERS),
            "/ISAPI/Event/triggersCap": (200, b"<EventTriggersCap " + NS + b"/>"),
            "/ISAPI/System/Video/inputs/channels": (404, NOT_SUPPORTED),
            "/ISAPI/ContentMgmt/InputProxy/channels": (200, INPUT_PROXY),
            "/ISAPI/System/Video/inputs/channels/1/motionDetection": (200, MOTION),
        })
        return routes

    def test_not_read_by_default(self):
        client = FakeClient(self.routes())
        self.run_dump(client)
        self.assertFalse(any("/Event/" in e or "/Video/" in e for _, e, _ in client.requests))

    def test_event_documents_are_saved_and_redacted(self):
        self.assertEqual(self.run_dump(FakeClient(self.routes()), with_events=True), EXIT_OK)
        files = self.files()
        for name in ("event_triggers-DS-2CD2385G1-I.xml", "event_triggers_cap-DS-2CD2385G1-I.xml",
                     "video_channels-DS-2CD2385G1-I.xml", "motion_detection-DS-2CD2385G1-I.xml"):
            self.assertIn(name, files)
        self.assertEqual((self.output / "event_triggers-DS-2CD2385G1-I.xml").read_bytes(), TRIGGERS)
        channels = (self.output / "video_channels-DS-2CD2385G1-I.xml").read_text()
        self.assertNotIn("192.168.1.64", channels)
        self.assertNotIn("<userName>admin<", channels)
        self.assertNotIn("Front door", channels)
        self.assertIn("<ipAddress>REDACTED</ipAddress>", channels)
        self.assertIn("<managePortNo>8000</managePortNo>", channels)
        summary = (self.output / "device-DS-2CD2385G1-I.txt").read_text()
        # The first endpoint that answered is noted; the one that did not is not a failure.
        self.assertIn("video_channels-DS-2CD2385G1-I.xml: /ISAPI/ContentMgmt/InputProxy/channels", summary)
        self.assertNotIn("not read", summary)

    def test_old_triggers_endpoint_is_tried(self):
        routes = self.routes()
        del routes["/ISAPI/Event/triggers"]
        routes["/Event/triggers"] = (200, TRIGGERS)
        self.assertEqual(self.run_dump(FakeClient(routes), with_events=True), EXIT_OK)
        self.assertIn("event_triggers-DS-2CD2385G1-I.xml: /Event/triggers",
                      (self.output / "device-DS-2CD2385G1-I.txt").read_text())

    def test_optional_documents_may_be_missing(self):
        routes = self.routes()
        del routes["/ISAPI/Event/triggersCap"]
        del routes["/ISAPI/System/Video/inputs/channels/1/motionDetection"]
        self.assertEqual(self.run_dump(FakeClient(routes), with_events=True), EXIT_OK)
        summary = (self.output / "device-DS-2CD2385G1-I.txt").read_text()
        self.assertIn("not offered: /ISAPI/Event/triggersCap", summary)
        self.assertIn("not offered: /ISAPI/System/Video/inputs/channels/1/motionDetection", summary)

    def test_missing_triggers_are_a_failure(self):
        routes = self.routes()
        del routes["/ISAPI/Event/triggers"]
        self.assertEqual(self.run_dump(FakeClient(routes), with_events=True), EXIT_PARTIAL)
        summary = (self.output / "device-DS-2CD2385G1-I.txt").read_text()
        self.assertIn("refused: /ISAPI/Event/triggers (HTTP 404 (notSupport))", summary)
        self.assertIn("not read: /Event/triggers (HTTP 404 (notSupport))", summary)


class TestStream(DumpTestCase):
    def run_stream(self, stream, seconds=60, **kwargs):
        opened = []

        def opener(endpoint, timeout):
            opened.append((endpoint, timeout))
            return stream(endpoint) if callable(stream) else stream

        code = self.run_dump(FakeClient(camera_routes()), stream_seconds=seconds, open_stream=opener, **kwargs)
        return code, opened

    def test_events_are_kept_redacted_and_pictures_left_out(self):
        body = multipart(
            (b"application/xml; charset=UTF-8", alert()),
            (b"image/jpeg", b"\xff\xd8\xff\xe0 picture of someone \xff\xd9"),
            (b"application/xml; charset=UTF-8", alert(b"videoloss", b"inactive")),
        )
        stream = FakeStream(chunks=[body[:50], body[50:]])
        code, opened = self.run_stream(stream)
        self.assertEqual(code, EXIT_OK)
        self.assertEqual(opened, [("/ISAPI/Event/notification/alertStream", 65)])
        self.assertTrue(stream.closed)
        saved = (self.output / "alert_stream-DS-2CD2385G1-I.txt").read_bytes()
        text = saved.decode()
        self.assertEqual(text.count("<EventNotificationAlert"), 2)
        for private in ("192.168.1.64", "aa:bb:cc:dd:ee:ff", "Front door", "picture of someone"):
            self.assertNotIn(private, text)
        self.assertIn("<eventType>VMD</eventType>", text)
        self.assertIn("<channelID>1</channelID>", text)
        # The stream as it came: boundaries and part headers, the picture's part empty.
        self.assertEqual(text.count("--boundary\r\n"), 3)
        self.assertIn("Content-Type: image/jpeg\r\nContent-Length: 0\r\n\r\n\r\n--boundary", text)
        self.assertEqual(saved, redact(body.decode("latin-1")).encode("latin-1").replace(
            b"Content-Length: 26\r\n\r\n\xff\xd8\xff\xe0 picture of someone \xff\xd9",
            b"Content-Length: 0\r\n\r\n"))
        self.assertIn(
            "alert_stream-DS-2CD2385G1-I.txt: /ISAPI/Event/notification/alertStream, 60 s, "
            "2 event(s), 1 picture(s) left out",
            (self.output / "device-DS-2CD2385G1-I.txt").read_text(),
        )

    def test_a_json_stream_is_kept_as_it_came(self):
        """A door station's stream (#157's fixture): JSON parts, odd framing, pictures."""
        stream = FakeStream(chunks=[JSON_STREAM[i:i + 700] for i in range(0, len(JSON_STREAM), 700)])
        code, _ = self.run_stream(stream)
        self.assertEqual(code, EXIT_OK)
        self.assertNotIn("alert_stream-DS-2CD2385G1-I.txt", self.files())
        saved = (self.output / "alert_stream_json-DS-2CD2385G1-I.txt").read_bytes()
        for private in (b"192.168.1.100", b'"Door"'):
            self.assertNotIn(private, saved)
        self.assertIn(b'"ipAddress":\t"REDACTED"', saved)
        self.assertIn(b'"serialNo":\t90001', saved, "an event's number is not about the device")
        # Only the redacted values differ, line endings included.
        self.assertEqual(saved.count(b"\n"), JSON_STREAM.count(b"\n"))
        self.assertEqual(saved.count(b"\r\n"), JSON_STREAM.count(b"\r\n"))
        self.assertIn(
            "alert_stream_json-DS-2CD2385G1-I.txt: /ISAPI/Event/notification/alertStream, 60 s, "
            "21 event(s) (JSON), 0 picture(s) left out",
            (self.output / "device-DS-2CD2385G1-I.txt").read_text(),
        )

    def test_pyhik_reads_the_saved_stream_as_the_original(self):
        """The saved stream is a fixture for the stream parser: the same events come out."""
        # pyhik reads an XML event that comes over several lines, as devices send it.
        lines = alert().replace(b"><", b">\r\n<")
        xml_stream = multipart((b"application/xml", lines), (b"image/jpeg", b"\xff\xd8x"),
                               (b"application/xml", lines.replace(b"VMD", b"videoloss")))
        for stream in (JSON_STREAM, xml_stream):
            with self.subTest(json=stream is JSON_STREAM):
                cleaned, _, _, _ = clean_stream(stream)
                self.assertEqual(events_read_by_pyhik(cleaned), events_read_by_pyhik(stream))
                self.assertTrue(events_read_by_pyhik(cleaned))

    def test_plain_stream_without_parts(self):
        code, _ = self.run_stream(FakeStream(chunks=[alert() + b"\r\n" + alert(b"VMD", b"inactive")]))
        self.assertEqual(code, EXIT_OK)
        text = (self.output / "alert_stream-DS-2CD2385G1-I.txt").read_text()
        self.assertEqual(text.count("</EventNotificationAlert>"), 2)

    def test_old_stream_endpoint_is_tried_on_404(self):
        streams = {
            "/ISAPI/Event/notification/alertStream": FakeStream(404),
            "/Event/notification/alertStream": FakeStream(chunks=[alert()]),
        }
        code, opened = self.run_stream(lambda endpoint: streams[endpoint], seconds=30)
        self.assertEqual(code, EXIT_OK)
        self.assertEqual([e for e, _ in opened], list(streams))
        self.assertTrue(streams["/ISAPI/Event/notification/alertStream"].closed)

    def test_a_stream_that_gets_no_answer(self):
        def opener(endpoint, timeout):
            raise ISAPIConnectionError("Cannot open the event stream: timed out")

        code = self.run_dump(FakeClient(camera_routes()), stream_seconds=5, open_stream=opener)
        self.assertEqual(code, EXIT_PARTIAL)
        self.assertIn("not read: event stream (no answer (Cannot open the event stream: timed out))",
                      (self.output / "device-DS-2CD2385G1-I.txt").read_text())

    def test_the_boundary_of_the_stream_header(self):
        """A picture whose bytes hold a short marker is left out up to the real boundary."""
        # It opens with a preamble, not the boundary: the header gives it.
        body = (b"preamble\r\n--MIME\r\nContent-Type: image/jpeg\r\n\r\n\xff\xd8 face \r\n--x \xff\xd9\r\n--MIME\r\n"
                b"Content-Type: application/xml\r\n\r\n" + alert() + b"\r\n--MIME\r\n")
        code, _ = self.run_stream(FakeStream(chunks=[body], content_type="multipart/mixed; boundary=MIME"))
        self.assertEqual(code, EXIT_OK)
        saved = (self.output / "alert_stream-DS-2CD2385G1-I.txt").read_bytes()
        self.assertNotIn(b"face", saved)
        self.assertIn(b"Content-Type: image/jpeg\r\n\r\n\r\n--MIME\r\n", saved)
        self.assertIn(b"<eventType>VMD</eventType>", saved)

    def test_stream_that_cannot_be_opened(self):
        code, _ = self.run_stream(FakeStream(401))
        self.assertEqual(code, EXIT_PARTIAL)
        self.assertNotIn("alert_stream-DS-2CD2385G1-I.txt", self.files())
        self.assertIn("not read: event stream (/ISAPI/Event/notification/alertStream: HTTP 401)",
                      (self.output / "device-DS-2CD2385G1-I.txt").read_text())

    def test_what_arrived_is_kept_when_the_stream_ends_early(self):
        stream = FakeStream(chunks=[alert()], error=requests.exceptions.ConnectionError("closed"))
        code, _ = self.run_stream(stream)
        self.assertEqual(code, EXIT_OK)
        self.assertIn("<eventType>VMD</eventType>",
                      (self.output / "alert_stream-DS-2CD2385G1-I.txt").read_text())

    def stream_note(self, name="alert_stream-DS-2CD2385G1-I.txt"):
        notes = (self.output / "device-DS-2CD2385G1-I.txt").read_text().splitlines()
        return next(line for line in notes if line.startswith(name + ":"))

    def test_a_stream_that_ends_in_an_event_is_kept_whole(self):
        body = multipart((b"application/xml", alert()), (b"application/xml", alert(b"videoloss")))
        self.run_stream(FakeStream(chunks=[body]))
        self.assertEqual(self.stream_note(), "alert_stream-DS-2CD2385G1-I.txt: /ISAPI/Event/notification/"
                                             "alertStream, 60 s, 2 event(s), 0 picture(s) left out")
        self.assertEqual((self.output / "alert_stream-DS-2CD2385G1-I.txt").read_bytes(),
                         redact(body.decode()).encode())

    def test_an_xml_stream_that_ends_in_the_middle_of_an_event(self):
        """The recording ends wherever the data is: the saved file is a whole fixture all the same."""
        lines = alert().replace(b"><", b">\r\n<")
        whole = multipart(*[(b"application/xml", lines)] * 3)
        body = whole + multipart((b"application/xml", lines))[:-120]
        code, _ = self.run_stream(FakeStream(chunks=[body[:300], body[300:]]))
        self.assertEqual(code, EXIT_OK)
        saved = (self.output / "alert_stream-DS-2CD2385G1-I.txt").read_bytes()
        self.assertEqual(saved, redact(whole[:-2].decode()).encode(), "up to the last boundary line")
        self.assertEqual(len(events_read_by_pyhik(saved)), 3)
        self.assertEqual(clean_stream(saved)[1], 3, "as the fixture test counts them")
        self.assertEqual(self.stream_note(), "alert_stream-DS-2CD2385G1-I.txt: /ISAPI/Event/notification/"
                                             "alertStream, 60 s, 3 event(s), 0 picture(s) left out, the last "
                                             "part left out as the recording ended in it")

    def test_a_json_stream_that_ends_in_the_middle_of_an_event(self):
        stream = FakeStream(chunks=[JSON_STREAM[:-40]], content_type='multipart/mixed; boundary="MIME_boundary"')
        self.run_stream(stream)
        saved = (self.output / "alert_stream_json-DS-2CD2385G1-I.txt").read_bytes()
        whole = JSON_STREAM[:JSON_STREAM.rindex(b"\r\n--MIME_boundary")]
        self.assertEqual(saved, redact(whole.decode()).encode())
        self.assertEqual(len(events_read_by_pyhik(saved)), 20)
        self.assertEqual(clean_stream(saved)[1], 20)
        self.assertTrue(self.stream_note("alert_stream_json-DS-2CD2385G1-I.txt").endswith(
            "20 event(s) (JSON), 0 picture(s) left out, the last part left out as the recording ended in it"))

    def test_recording_stops_after_the_given_time(self):
        times = iter([0, 10, 61, 70])
        stream = FakeStream(chunks=[alert(), alert(), alert(), alert()])
        content, used, content_type = record_stream(lambda e, t: stream, 60, clock=lambda: next(times))
        # Started at 0; the second chunk arrives at 61, past the end.
        self.assertEqual(content.count(b"<EventNotificationAlert"), 2)
        self.assertEqual(used, "/ISAPI/Event/notification/alertStream")
        self.assertEqual(content_type, "multipart/mixed; boundary=boundary")
        self.assertTrue(stream.closed)


# The door station's stream (#157's fixture) as the device sent it: the fixture is
# redacted, as every fixture is, so its address and name are put back here for the
# dump to take out again.
JSON_STREAM = (
    (FIXTURES / "devices" / "VDM10-VM-POE-2.0-V3.7.1" / "alert_stream_json-VDM10.txt").read_bytes()
    .replace(b'"ipAddress":\t"REDACTED"', b'"ipAddress":\t"192.168.1.100"')
    .replace(b'"deviceName":\t"REDACTED"', b'"deviceName":\t"Door"')
)


def events_read_by_pyhik(stream):
    """The (event type, state) pairs HikCamera reads from a recorded stream."""
    camera = make_camera()
    with patch.object(camera, "process_stream", wraps=camera.process_stream) as process:
        stream_once(camera, stream.splitlines())
    return [(call.args[0].findtext("eventType"), call.args[0].findtext("eventState"))
            for call in process.call_args_list]


class TestHelpers(unittest.TestCase):
    def test_safe_name(self):
        self.assertEqual(safe_name("DS-2CD2385G1-I"), "DS-2CD2385G1-I")
        self.assertNotIn("/", safe_name("../../etc/passwd"))
        self.assertEqual(safe_name(""), "unknown")
        self.assertEqual(safe_name("192.168.1.10"), "192.168.1.10")

    def test_parse_channel_ids(self):
        self.assertEqual(parse_channel_ids(channel_list("1", "3", "1")), ["1", "3"])
        self.assertEqual(parse_channel_ids(b"<ImageChannel><id>7</id></ImageChannel>"), ["7"])
        self.assertEqual(parse_channel_ids(b"not xml"), [])
        self.assertEqual(parse_channel_ids(b"<L><ImageChannel/></L>"), [])

    def test_redact(self):
        self.assertEqual(
            redact('<a><ipAddress>1.2.3.4</ipAddress><h:userName x="1">admin</h:userName>'
                   "<password/><portNo>80</portNo><name>Garage</name><eventType>VMD</eventType></a>"),
            '<a><ipAddress>REDACTED</ipAddress><h:userName x="1">REDACTED</h:userName>'
            "<password/><portNo>80</portNo><name>REDACTED</name><eventType>VMD</eventType></a>",
        )

    def test_redact_json_and_addresses(self):
        self.assertEqual(
            redact('{"ipAddress": "1.2.3.4", "name" : "Ann \\"A\\"", "cardNo": 1234, "serialNo": 5, '
                   '"picUrl": "http://10.0.0.5:80/pic", "mac": "AA-BB-CC-DD-EE-FF", "firmware": "V5.6.5", '
                   '"dateTime": "2026-11-12T17:24:57+01:00"}'),
            '{"ipAddress": "REDACTED", "name" : "REDACTED", "cardNo": "REDACTED", "serialNo": 5, '
            '"picUrl": "http://REDACTED:80/pic", "mac": "REDACTED", "firmware": "V5.6.5", '
            '"dateTime": "2026-11-12T17:24:57+01:00"}',
        )

    def test_strip_pictures(self):
        xml = (b"application/xml", alert())
        jpeg = b"\xff\xd8\xff\xe0 face \r\n--x\r\n-- \r\n--bound\r\n--boundaryish\r\n plate \xff\xd9"
        cases = (
            ("one picture, then an event", multipart(xml, (b"IMAGE/JPEG", jpeg), xml), 1,
             b"Content-Type: IMAGE/JPEG\r\nContent-Length: 0\r\n\r\n\r\n--boundary\r\n"),
            # Its bytes hold short markers: the picture still ends at the real boundary line.
            ("no length", b"--boundary\r\nContent-Type: image/jpeg\r\n\r\n" + jpeg + b"\r\n--boundary\r\n"
             + alert(), 1, b"Content-Type: image/jpeg\r\n\r\n\r\n--boundary\r\n<EventNotificationAlert"),
            ("a length shorter than the picture",
             b"--boundary\r\nContent-Type: image/jpeg\r\nContent-Length: 4\r\n\r\n" + jpeg
             + b"\r\n--boundary--\r\n", 1, b"Content-Length: 0\r\n\r\n\r\n--boundary--\r\n"),
            ("an empty picture part", multipart((b"image/jpeg", b""), xml), 0,
             b"image/jpeg\r\nContent-Length: 0\r\n\r\n\r\n--boundary\r\n"),
            # As in #157's door station stream: no picture, but a line of the device's own.
            ("length 0 and the device's own text",
             b"--boundary\r\nContent-Type: image/jpeg\nContent-Length: 0\r\n\r\n"
             b"Content-Type: multipart/form-data; boundary=boundary\r\n--boundary\r\n" + alert(), 0,
             b"Content-Length: 0\r\n\r\nContent-Type: multipart/form-data; boundary=boundary\r\n--boundary"),
            ("length 0, and a picture all the same",
             b"--boundary\r\nContent-Type: image/jpeg\r\nContent-Length: 0\r\n\r\n" + jpeg
             + b"\r\n--boundary\r\n", 1, b"Content-Length: 0\r\n\r\n\r\n--boundary\r\n"),
            ("cut off at the end", b"--boundary\r\nContent-Type: image/jpeg\r\nContent-Length: 900\r\n\r\n"
             + jpeg, 1, b"Content-Length: 0\r\n\r\n"),
            ("headers before the type", b"--b\r\nContent-Disposition: form-data; name=\"Picture\"\r\n"
             b"Content-Type: image/jpeg\r\nContent-Length: 2\r\n\r\nab\r\n--b--", 1,
             b'name="Picture"\r\nContent-Type: image/jpeg\r\nContent-Length: 0\r\n\r\n\r\n--b--'),
        )
        for name, stream, pictures, kept in cases:
            with self.subTest(name):
                stripped, count = strip_pictures(stream)
                self.assertEqual(count, pictures)
                self.assertIn(kept, stripped)
                for private in (b"\xff", b"face", b"plate"):
                    self.assertNotIn(private, stripped)
        self.assertEqual(strip_pictures(alert()), (alert(), 0))

    def test_strip_pictures_with_the_boundary_of_the_header(self):
        # The stream does not open with its boundary: the header gives it.
        stream = (b"Content-Type: image/jpeg\r\n\r\n\xff\xd8 face \r\n--x \xff\xd9\r\n--MIME_boundary\r\n"
                  + alert())
        stripped, count = strip_pictures(stream, b"MIME_boundary")
        self.assertEqual(count, 1)
        self.assertEqual(stripped, b"Content-Type: image/jpeg\r\n\r\n\r\n--MIME_boundary\r\n" + alert())

    def test_complete_parts(self):
        xml = multipart((b"application/xml", alert()))
        part = b"--boundary\r\nContent-Type: application/json\r\n\r\n"
        event = b'{\n\t"eventType":\t"VMD",\n\t"eventState":\t"active"\n}'
        jpeg = b"--boundary\r\nContent-Type: image/jpeg\r\nContent-Length: 900\r\n\r\n\xff\xd8\xff\xe0 face"
        kept = (
            ("ends with an event", xml * 2),
            ("ends with its boundary line", xml * 2 + b"--boundary\r\n"),
            ("ends with the closing boundary", xml * 2 + b"--boundary--\r\n"),
            ("ends with white space after the boundary", xml + b"--boundary\r\n\r\n"),
            ("a whole JSON event", part + event + b"\r\n" + part + event),
            ("a whole event in a namespace", xml + b"--boundary\r\n\r\n<a:EventNotificationAlert "
             b"xmlns:a='x'><a:eventType>VMD</a:eventType></a:EventNotificationAlert>"),
            ("no boundary, whole events", alert() + b"\r\n" + alert()),
            ("no boundary, nothing to read", b"garbage"),
        )
        for name, stream in kept:
            with self.subTest(name):
                self.assertEqual(complete_parts(stream), (stream, False))
        cut = (
            ("an XML event cut off", xml * 2 + xml[:-60], (xml * 2)[:-2]),
            ("a JSON event cut off", part + event + b"\r\n" + part + event[:-5], part + event),
            ("a JSON part with only its headers", part + event + b"\r\n" + part, part + event),
            ("cut off in the headers", xml + b"--boundary\r\nContent-Ty", xml[:-2]),
            ("JSON that is not UTF-8", xml + part + b'{"eventType": "\xff"}', xml[:-2]),
            ("cut off in a header that ends in a digit", xml + b"--boundary\r\nContent-Length: 2", xml[:-2]),
            ("an event cut off before the closing boundary", xml + part + event[:-5] + b"\r\n--boundary--\r\n",
             xml[:-2]),
            ("a picture cut off", xml + jpeg, xml[:-2]),
            ("the only part cut off", xml[:-60], b""),
            ("no boundary, an XML event cut off", alert() + b"\r\n" + alert()[:-30], alert() + b"\r\n"),
            ("no boundary, on one line", alert() + alert()[:-30], b""),
        )
        for name, stream, expected in cut:
            with self.subTest(name):
                self.assertEqual(complete_parts(stream), (expected, True))
        # The boundary of the stream's header, when the stream does not open with it.
        stream = b"preamble\r\n--MIME\r\n\r\n" + alert() + b"\r\n--MIME\r\n\r\n" + alert()[:40]
        self.assertEqual(complete_parts(stream, b"MIME"), (stream[:stream.rindex(b"\r\n--MIME")], True))
        # Without it, the XML event left open is cut off from the line it starts on.
        self.assertEqual(complete_parts(stream), (stream[:stream.rindex(b"<")], True))

    def test_strip_pictures_without_a_boundary(self):
        # Nothing says where a picture without a length ends: the rest goes with it.
        stream = b"Content-Type: image/jpeg\r\n\r\n\xff\xd8 face \r\n--x " + alert()
        self.assertEqual(strip_pictures(stream), (b"Content-Type: image/jpeg\r\n\r\n", 1))
        stream = b"Content-Type: image/jpeg\r\nContent-Length: 4\r\n\r\n\xff\xd8\xff\xd9" + alert()
        self.assertEqual(strip_pictures(stream),
                         (b"Content-Type: image/jpeg\r\nContent-Length: 0\r\n\r\n" + alert(), 1))

    def test_stream_boundary(self):
        for header, boundary in (("multipart/mixed; boundary=boundary", b"boundary"),
                                 ('multipart/mixed; Boundary="MIME_boundary"; charset=UTF-8', b"MIME_boundary"),
                                 ("multipart/form-data;boundary=abc;x=1", b"abc"),
                                 ("application/xml", None), ("", None)):
            with self.subTest(header=header):
                self.assertEqual(stream_boundary(header), boundary)

    def test_clean_stream(self):
        cleaned, events, pictures, is_json = clean_stream(JSON_STREAM)
        self.assertEqual((events, pictures, is_json), (21, 0, True))
        cleaned, events, pictures, is_json = clean_stream(alert() + alert() + b"\xc3")
        self.assertEqual((events, pictures, is_json), (2, 0, False))
        self.assertTrue(cleaned.endswith(b"\xc3"), "bytes that are not UTF-8 are kept as they are")
        # A JSON stream that has sent no event yet.
        _, events, _, is_json = clean_stream(multipart((b"application/json", b'{"heartbeat": 1}')))
        self.assertEqual((events, is_json), (0, True))

    def test_parse_proxy_cameras(self):
        self.assertEqual(parse_proxy_cameras(INPUT_PROXY_LIST),
                         [("1", "DS-2CD2385G1-I", "V5.6.5 build 190923"), ("2", "", "")])
        self.assertEqual(parse_proxy_cameras(b"not xml"), [])

    def test_parse_device_info(self):
        info = parse_device_info(device_info())
        self.assertEqual(set(info), {"model", "deviceType", "firmwareVersion", "firmwareReleasedDate"})
        self.assertEqual(parse_device_info(b"<html>"), {})


class TestMain(unittest.TestCase):
    """The same environment variables as checkisapi; asked in a terminal only."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.output = str(Path(self._tmp.name) / "out")

    def tearDown(self):
        self._tmp.cleanup()

    def run_main(self, args, env, tty=False, typed=(), password="secret"):
        fake = FakeClient(camera_routes())
        with patch("builtins.input", side_effect=list(typed)) as ask, \
                patch.object(dump_module.getpass, "getpass", return_value=password) as secret, \
                patch.object(dump_module.sys.stdin, "isatty", return_value=tty), \
                patch.dict("os.environ", env, clear=True), \
                patch.object(dump_module, "ISAPIClient", return_value=fake) as client_cls, \
                patch("builtins.print"):
            code = main(args + ["--output", self.output])
        return code, fake, client_cls, ask, secret

    def test_the_environment_of_checkisapi(self):
        env = {"CAMERA_HOST": "cam", "CAMERA_USERNAME": "viewer", "CAMERA_PASSWORD": "env-secret",
               "CAMERA_SSL": "1", "CAMERA_VERIFY_SSL": "0"}
        code, fake, client_cls, ask, secret = self.run_main([], env, tty=True)
        self.assertEqual(code, EXIT_OK)
        ask.assert_not_called()
        secret.assert_not_called()
        client_cls.assert_called_once_with(host="cam", port=443, username="viewer", password="env-secret",
                                           ssl=True, verify_ssl=False)
        self.assertTrue(fake.closed)

    def test_options_win_over_the_environment(self):
        env = {"CAMERA_HOST": "cam", "CAMERA_PASSWORD": "env-secret", "CAMERA_PORT": "8080"}
        _, _, client_cls, _, _ = self.run_main(
            ["--host", "other", "--username", "u", "--port", "81", "--ssl", "--no-verify"], env)
        client_cls.assert_called_once_with(host="other", port=81, username="u", password="env-secret",
                                           ssl=True, verify_ssl=False)

    def test_what_is_missing_is_asked_in_a_terminal(self):
        code, _, client_cls, ask, secret = self.run_main([], {}, tty=True, typed=["192.168.1.10", ""])
        self.assertEqual(code, EXIT_OK)
        self.assertEqual([call.args[0] for call in ask.call_args_list],
                         ["Hostname or IP address: ", "Username [admin]: "])
        secret.assert_called_once()
        client_cls.assert_called_once_with(host="192.168.1.10", port=80, username="admin", password="secret",
                                           ssl=False, verify_ssl=True)

    def test_without_a_terminal_nothing_is_asked(self):
        """docker exec without -it: a message, not EOFError."""
        for env in ({}, {"CAMERA_HOST": "cam"}, {"CAMERA_PASSWORD": "x"}):
            with self.subTest(env=env):
                code, _, client_cls, ask, secret = self.run_main([], env)
                self.assertEqual(code, EXIT_FAILED)
                ask.assert_not_called()
                secret.assert_not_called()
                client_cls.assert_not_called()

    def test_an_empty_password_is_refused(self):
        code, _, client_cls, _, _ = self.run_main(["--host", "cam"], {}, tty=True, typed=["u"], password="")
        self.assertEqual(code, EXIT_FAILED)
        client_cls.assert_not_called()

    def test_unreachable_device(self):
        class Unreachable(FakeClient):
            def request_raw(self, *args, **kwargs):
                raise ISAPIConnectionError("Cannot connect to cam")

        fake = Unreachable({})
        with patch.object(dump_module, "ISAPIClient", return_value=fake), \
                patch.dict("os.environ", {"CAMERA_HOST": "cam", "CAMERA_PASSWORD": "x"}, clear=True), \
                patch("builtins.print") as out:
            self.assertEqual(main(["--output", self.output]), EXIT_FAILED)
        self.assertTrue(fake.closed)
        self.assertIn("Could not reach cam", out.call_args.args[0])

    def test_event_options(self):
        cases = (
            ([], False, None),
            (["--with-events"], True, None),
            (["--stream"], False, 60),
            (["--stream", "15", "--with-events"], True, 15),
        )
        for extra, with_events, seconds in cases:
            with self.subTest(extra=extra), \
                    patch.dict("os.environ", {"CAMERA_HOST": "cam", "CAMERA_PASSWORD": "x"}, clear=True), \
                    patch.object(dump_module, "ISAPIClient", return_value=FakeClient({})), \
                    patch.object(dump_module, "dump", return_value=EXIT_OK) as run:
                main(["--output", self.output] + extra)
                self.assertEqual(run.call_args.kwargs["with_events"], with_events)
                self.assertEqual(run.call_args.kwargs["stream_seconds"], seconds)

    def test_stream_needs_positive_seconds(self):
        with patch("sys.stderr"), self.assertRaises(SystemExit):
            main(["--host", "cam", "--stream", "0"])

    def test_a_command_of_python_m_pyhik(self):
        """python -m pyhik dump, next to python -m pyhik checkisapi."""
        from pyhik import __main__ as commands

        self.assertIn("dump", commands.COMMANDS)
        with patch.object(dump_module, "main", return_value=EXIT_OK) as run:
            self.assertEqual(commands.main(["dump", "--with-events"]), EXIT_OK)
        run.assert_called_once_with(["--with-events"])


if __name__ == "__main__":
    unittest.main()
