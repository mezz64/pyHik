"""Tests for python -m pyhik.dump."""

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
    dump,
    is_nvr,
    main,
    parse_channel_ids,
    parse_device_info,
    parse_proxy_cameras,
    record_stream,
    redact,
    safe_name,
    strip_pictures,
)
from pyhik.isapi import ISAPIConnectionError, RawResponse
from test.test_hikvision import make_camera, stream_once

FIXTURES = Path(__file__).parent / "fixtures"
CAPS = (FIXTURES / "image_capabilities_fixed_basic-DS-2CD2385G1.xml").read_bytes()
VALUES = (FIXTURES / "image_values_fixed_basic-DS-2CD2385G1.xml").read_bytes()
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
    """Answers GET requests from a {path: (status, body)} table; 404 otherwise."""

    def __init__(self, routes):
        self.routes = routes
        self.requests = []
        self.closed = False

    def request_raw(self, method, endpoint, body=None, params=None):
        self.requests.append((method, endpoint, body))
        status, content = self.routes.get(endpoint, (404, NOT_SUPPORTED))
        return RawResponse(status, content)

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
    def __init__(self, status=200, chunks=(), error=None):
        self.status_code = status
        self.chunks = list(chunks)
        self.error = error
        self.closed = False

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
        self.assertIn("not read: /Event/triggers (HTTP 404 (notSupport))",
                      (self.output / "device-DS-2CD2385G1-I.txt").read_text())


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

    def test_recording_stops_after_the_given_time(self):
        times = iter([0, 10, 61, 70])
        stream = FakeStream(chunks=[alert(), alert(), alert(), alert()])
        content, used = record_stream(lambda e, t: stream, 60, clock=lambda: next(times))
        # Started at 0; the second chunk arrives at 61, past the end.
        self.assertEqual(content.count(b"<EventNotificationAlert"), 2)
        self.assertEqual(used, "/ISAPI/Event/notification/alertStream")
        self.assertTrue(stream.closed)


JSON_STREAM = (FIXTURES / "alert_stream_json-VDM10.txt").read_bytes()


def events_read_by_pyhik(stream):
    """The (event type, state) pairs HikCamera reads from a recorded stream."""
    camera = make_camera()
    with patch.object(camera, "process_stream", wraps=camera.process_stream) as process:
        stream_once(camera, stream.splitlines())
    return [(call.args[0].findtext("eventType"), call.args[0].findtext("eventState"))
            for call in process.call_args_list]


class TestHelpers(unittest.TestCase):
    def test_is_nvr(self):
        for device_type, expected in (("NVR", True), ("DVR", True), ("HybirdNVR", True),
                                      ("IPCamera", False), ("IPDome", False), ("", False)):
            with self.subTest(device_type=device_type):
                self.assertEqual(is_nvr(device_type), expected)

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
        cases = (
            ("one picture", multipart((b"application/xml", alert()), (b"IMAGE/JPEG", b"\x00\xff\r\n--x")),
             1, b"Content-Type: IMAGE/JPEG\r\nContent-Length: 0\r\n\r\n\r\n"),
            ("an empty picture part", multipart((b"image/jpeg", b"")), 0, b"Content-Length: 0\r\n\r\n\r\n"),
            ("no length: up to the boundary",
             b"--b\r\nContent-Type: image/jpeg\r\n\r\n\xff\xd8\xff\r\n--b\r\n" + alert(), 1,
             b"Content-Type: image/jpeg\r\n\r\n\r\n--b\r\n<EventNotificationAlert"),
            ("cut off at the end", b"--b\r\nContent-Type: image/jpeg\r\nContent-Length: 900\r\n\r\n\xff\xd8", 1,
             b"Content-Length: 0\r\n\r\n"),
            ("headers before the type", b"--b\r\nContent-Disposition: form-data; name=\"Picture\"\r\n"
             b"Content-Type: image/jpeg\r\nContent-Length: 2\r\n\r\nab\r\n--b--", 1,
             b'name="Picture"\r\nContent-Type: image/jpeg\r\nContent-Length: 0\r\n\r\n\r\n--b--'),
        )
        for name, stream, pictures, kept in cases:
            with self.subTest(name):
                stripped, count = strip_pictures(stream)
                self.assertEqual(count, pictures)
                self.assertIn(kept, stripped)
                self.assertNotIn(b"\xff", stripped)
        self.assertEqual(strip_pictures(alert()), (alert(), 0))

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
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.output = str(Path(self._tmp.name) / "out")

    def tearDown(self):
        self._tmp.cleanup()

    def test_prompts_and_reads_the_password_without_echo(self):
        fake = FakeClient(camera_routes())
        with patch("builtins.input", side_effect=["192.168.1.10", "admin"]) as ask, \
                patch.object(dump_module.getpass, "getpass", return_value="secret") as secret, \
                patch.dict("os.environ", {}, clear=True), \
                patch.object(dump_module, "ISAPIClient", return_value=fake) as client_cls, \
                patch("builtins.print"):
            self.assertEqual(main(["--output", self.output]), EXIT_OK)
        self.assertEqual(
            [call.args[0] for call in ask.call_args_list],
            ["Hostname or IP address: ", "Username: "],
        )
        secret.assert_called_once()
        client_cls.assert_called_once_with("192.168.1.10", 80, "admin", "secret", False, True)
        self.assertTrue(fake.closed)

    def test_arguments_and_password_from_the_environment(self):
        fake = FakeClient(camera_routes())
        with patch("builtins.input") as ask, \
                patch.object(dump_module.getpass, "getpass") as secret, \
                patch.dict("os.environ", {"PYHIK_PASSWORD": "env-secret"}), \
                patch.object(dump_module, "ISAPIClient", return_value=fake) as client_cls, \
                patch("builtins.print"):
            main(["--host", "cam", "--username", "viewer", "--ssl", "--no-verify", "--output", self.output])
        ask.assert_not_called()
        secret.assert_not_called()
        client_cls.assert_called_once_with("cam", 443, "viewer", "env-secret", True, False)

    def test_unreachable_device(self):
        class Unreachable(FakeClient):
            def request_raw(self, *args, **kwargs):
                raise ISAPIConnectionError("Cannot connect to cam")

        fake = Unreachable({})
        with patch.object(dump_module, "ISAPIClient", return_value=fake), \
                patch.dict("os.environ", {"PYHIK_PASSWORD": "x"}), \
                patch("builtins.print") as out:
            self.assertEqual(main(["--host", "cam", "--username", "u", "--output", self.output]), EXIT_FAILED)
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
                    patch.dict("os.environ", {"PYHIK_PASSWORD": "x"}), \
                    patch.object(dump_module, "ISAPIClient", return_value=FakeClient({})), \
                    patch.object(dump_module, "dump", return_value=EXIT_OK) as run:
                main(["--host", "cam", "--username", "u", "--output", self.output] + extra)
                self.assertEqual(run.call_args.kwargs["with_events"], with_events)
                self.assertEqual(run.call_args.kwargs["stream_seconds"], seconds)

    def test_stream_needs_positive_seconds(self):
        with patch("sys.stderr"), self.assertRaises(SystemExit):
            main(["--host", "cam", "--username", "u", "--stream", "0"])

    def test_missing_host_is_refused(self):
        with patch("builtins.input", side_effect=["", "admin"]), \
                patch.dict("os.environ", {"PYHIK_PASSWORD": "x"}), \
                patch.object(dump_module, "ISAPIClient") as client_cls, \
                patch("builtins.print"):
            self.assertEqual(main([]), EXIT_FAILED)
        client_cls.assert_not_called()


if __name__ == "__main__":
    unittest.main()
