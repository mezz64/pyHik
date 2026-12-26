#!/usr/bin/env python3
"""Sets up HikCamera from every device's files in test/fixtures/devices.

A folder that ``python -m pyhik dump --with-events`` made holds every document
HikCamera reads when it starts (the event triggers, the triggers capabilities
and the motion detection state), and its ``device-<model>.txt`` says which
endpoint each came from and which ones the device refused. A session that
answers from those files stands in for the device. The device info, whose
serial number, MAC address and name the dump leaves out, is made from the
model, type and firmware in ``device-<model>.txt``: HikCamera decides nothing
from the rest. A recorded event stream is then played through the camera, as
the stream thread reads a live one.

A folder without the event documents (one added before the dump existed, or
dumped without ``--with-events``) is not set up here; ``test_fixtures.py``
still checks its image documents and its stream.
"""

from pathlib import Path
from typing import Dict, List, Optional, Tuple
import logging
import re
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape

import requests

from pyhik.constants import CAM_DEVICE, NVR_DEVICE
from pyhik.dump import SUMMARY_FIELDS, dump
from pyhik.hikvision import HikCamera
from pyhik.isapi import ISAPIConnectionError
from test.test_dump import (
    INPUT_PROXY,
    MOTION,
    NOT_SUPPORTED,
    NS,
    TRIGGERS as TRIGGER_LIST,
    FakeClient,
    FakeStream,
    alert,
    camera_routes,
    multipart,
)
from test.test_fixtures import device_folders, read_stream

DEVICE_INFO = "/ISAPI/System/deviceInfo"
TRIGGERS = ("/ISAPI/Event/triggers", "/Event/triggers")
MOTION_DETECTION = "/ISAPI/System/Video/inputs/channels/1/motionDetection"
# An endpoint the device refused, in device-<model>.txt: "refused: /ISAPI/Event/triggers
# (HTTP 500 (deviceError))", or "not read: ..." for the last one tried.
_REFUSED = re.compile(r"^(/\S*) \(HTTP (\d{3})\b")
# The stream thread uses the Video Loss events as its keep-alive: no sensor takes them.
KEEP_ALIVE = "Video Loss"


class Device:
    """A device's folder: its files, and what its device-<model>.txt says."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.name = folder.name
        self.summary: List[Tuple[str, str]] = []
        for summary in sorted(folder.glob("device-*.txt"))[:1]:
            for line in summary.read_text(encoding="utf-8").splitlines():
                key, separator, value = line.partition(": ")
                if separator:
                    self.summary.append((key.strip(), value.strip()))
        self.routes = self._routes()

    def value(self, key: str) -> Optional[str]:
        """The first value of a field of device-<model>.txt, or None."""
        return next((value for name, value in self.summary if name == key), None)

    def _routes(self) -> Dict[str, Tuple[int, bytes]]:
        """{endpoint: (status, body)}, as the device answered when it was dumped."""
        routes: Dict[str, Tuple[int, bytes]] = {}
        for key, value in self.summary:
            # "event_triggers-<model>.xml: /ISAPI/Event/triggers"; for the stream,
            # "alert_stream-<model>.txt: /ISAPI/Event/notification/alertStream, 60 s, ..."
            endpoint = value.split(",")[0].strip()
            if "/" not in key and (self.folder / key).is_file() and endpoint.startswith("/"):
                routes[endpoint] = (200, (self.folder / key).read_bytes())
            elif key in ("refused", "not read"):
                refused = _REFUSED.match(value)
                if refused:
                    routes[refused.group(1)] = (int(refused.group(2)), b"")
        fields = "".join(
            "<%s>%s</%s>" % (name, escape(self.value(name)), name)
            for name in SUMMARY_FIELDS if self.value(name) is not None
        )
        routes[DEVICE_INFO] = (200, (
            '<?xml version="1.0" encoding="UTF-8"?><DeviceInfo version="2.0" '
            'xmlns="http://www.hikvision.com/ver20/XMLSchema">%s</DeviceInfo>' % fields
        ).encode("utf-8"))
        return routes

    @property
    def has_event_documents(self) -> bool:
        """Whether it was dumped with --with-events: the triggers were saved, or refused at
        the last endpoint too. When one gave no answer, it is not known what the device does."""
        return self.triggers_saved or TRIGGERS[-1] in self.routes

    @property
    def triggers_saved(self) -> bool:
        return any(self.routes.get(endpoint, (0,))[0] == 200 for endpoint in TRIGGERS)

    @property
    def streams(self) -> List[Path]:
        return sorted(self.folder.glob("alert_stream*.txt"))


class ReplaySession:
    """A requests session that answers from a device's files: 404 for anything else."""

    def __init__(self, routes: Dict[str, Tuple[int, bytes]]) -> None:
        self.routes = routes
        self.requested: List[str] = []
        self.headers: Dict[str, str] = {}

    def get(self, url: str, timeout: Optional[float] = None, **kwargs) -> requests.Response:
        endpoint = urlsplit(url).path
        self.requested.append(endpoint)
        status, body = self.routes.get(endpoint, (404, b""))
        response = requests.Response()
        response.status_code = status
        response._content = body
        response.encoding = "utf-8"
        response.url = url
        return response

    def close(self) -> None:
        pass


def set_up(device: Device) -> Tuple[HikCamera, ReplaySession]:
    """HikCamera as it starts against the device, with Home Assistant's arguments."""
    session = ReplaySession(device.routes)
    with patch("pyhik.hikvision.requests.Session", return_value=session):
        camera = HikCamera(host="localhost", port=80, usr="admin", pwd="password")
    return camera, session


def play(camera: HikCamera, stream: bytes) -> Tuple[int, Dict[Tuple[str, Optional[int]], int]]:
    """Play a recorded stream through the camera.

    Returns how many events it handled, and the events that no sensor took, as
    {(sensor type, channel): count}.
    """
    looked_up: List[Tuple[str, Optional[int], bool]] = []
    fetch_attributes = camera.fetch_attributes

    def spy(event, channel):
        found = fetch_attributes(event, channel)
        looked_up.append((event, channel, found is not None))
        return found

    camera.fetch_attributes = spy
    _, events, _ = read_stream(stream, camera)
    missed: Dict[Tuple[str, Optional[int]], int] = {}
    for event, channel, found in looked_up:
        if not found and event != KEEP_ALIVE:
            missed[(event, channel)] = missed.get((event, channel), 0) + 1
    return len(events), missed


def sensors(camera: HikCamera) -> List[str]:
    return sorted("%s on channel %s" % (event, entry[1])
                  for event, entries in (camera.event_states or {}).items() for entry in entries)


def dump_made_up_camera(folder: Path, routes=None, stream: bytes = b"") -> Device:
    """Run python -m pyhik dump --with-events (and --stream when there is one) on
    test_dump.py's made-up camera, a DS-2CD2385G1-I with motion detection on
    channel 1, into folder."""
    if routes is None:
        routes = camera_routes()
        routes.update({
            "/ISAPI/Event/triggers": (200, TRIGGER_LIST),
            "/ISAPI/Event/triggersCap": (200, b"<EventTriggersCap " + NS + b"/>"),
            "/ISAPI/System/Video/inputs/channels": (404, NOT_SUPPORTED),
            "/ISAPI/ContentMgmt/InputProxy/channels": (200, INPUT_PROXY),
            MOTION_DETECTION: (200, MOTION),
        })
    dump(FakeClient(routes), folder, log=lambda message: None, with_events=True,
         stream_seconds=60 if stream else None,
         open_stream=lambda endpoint, timeout: FakeStream(chunks=[stream]))
    return Device(folder)


def made_up_stream(*events: bytes) -> bytes:
    """An XML event stream, each event over several lines as devices send it."""
    return multipart(*((b"application/xml", event.replace(b"><", b">\r\n<")) for event in events))


DEVICES_WITH_EVENTS = [device for device in map(Device, device_folders()) if device.has_event_documents]


class TestFixtureReplay(unittest.TestCase):
    """HikCamera starts on every device and takes every event it recorded."""

    def setUp(self):
        if not DEVICES_WITH_EVENTS:
            self.skipTest("no device folder made by python -m pyhik dump --with-events yet")

    def test_setup_reads_the_device(self):
        for device in DEVICES_WITH_EVENTS:
            with self.subTest(device=device.name):
                if device.triggers_saved:
                    with self.assertNoLogs("pyhik.hikvision", logging.ERROR):
                        camera, session = set_up(device)
                else:
                    camera, session = set_up(device)
                self.assertIsNotNone(camera.event_states, "the device info was not read")
                self.assertIn(DEVICE_INFO, session.requested)

    def test_device_type_agrees_with_the_dump(self):
        """The dump tells cameras from recorders by itself, as checkisapi does."""
        for device in DEVICES_WITH_EVENTS:
            endpoints = device.value("endpoints")
            if endpoints is None:
                continue
            with self.subTest(device=device.name):
                camera, _ = set_up(device)
                self.assertEqual(
                    camera.device_type, NVR_DEVICE if endpoints == "NVR proxy" else CAM_DEVICE,
                    "python -m pyhik dump read it through the %s endpoints" % endpoints,
                )

    def test_motion_detection_is_read_when_offered(self):
        for device in DEVICES_WITH_EVENTS:
            with self.subTest(device=device.name):
                camera, _ = set_up(device)
                status, body = device.routes.get(MOTION_DETECTION, (404, b""))
                offered = status == 200 and ET.fromstring(body).find("{*}enabled") is not None
                if offered:
                    self.assertIn(camera.motion_detection, (True, False))
                else:
                    self.assertIsNone(camera.motion_detection)

    def test_every_recorded_event_lands_on_a_sensor(self):
        for device in DEVICES_WITH_EVENTS:
            for stream in device.streams:
                with self.subTest(device=device.name, stream=stream.name):
                    camera, _ = set_up(device)
                    events, missed = play(camera, stream.read_bytes())
                    self.assertTrue(events, "pyhik read no event")
                    self.assertEqual(
                        missed, {},
                        "events that no sensor takes, as {(type, channel): count}; the sensors "
                        "are: %s" % (", ".join(sensors(camera)) or "none"),
                    )


class TestFixtureReplayChecks(unittest.TestCase):
    """The replay does what it is for, with a folder that python -m pyhik dump
    writes here from a made-up camera."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self._tmp.name) / "DS-2CD2385G1-I-V5.6.3"

    def tearDown(self):
        self._tmp.cleanup()

    def dumped(self, routes=None, stream=b""):
        return dump_made_up_camera(self.folder, routes, stream)

    def stream(self, *events):
        return made_up_stream(*events)

    def test_a_dumped_camera_is_set_up_from_its_files(self):
        device = self.dumped()
        self.assertTrue(device.has_event_documents)
        camera, session = set_up(device)
        self.assertEqual(sensors(camera), ["Motion on channel 1"])
        self.assertEqual(camera.device_type, CAM_DEVICE)
        self.assertIs(camera.motion_detection, True)
        self.assertEqual((camera.device_model, camera.firmware_version, camera.firmware_build),
                         ("DS-2CD2385G1-I", "V5.6.3", "build 200101"))
        # The dump left them out: the device info is made without them.
        self.assertEqual((camera.serial_number, camera.mac_address, camera.name), ("", "", ""))
        self.assertEqual(session.requested[:3], [DEVICE_INFO, TRIGGERS[0], MOTION_DETECTION])

    def test_a_refused_document_is_refused_again(self):
        routes = camera_routes()
        routes.update({endpoint: (403, b"") for endpoint in TRIGGERS})
        device = self.dumped(routes)
        self.assertTrue(device.has_event_documents)
        self.assertFalse(device.triggers_saved)
        self.assertEqual(device.routes[TRIGGERS[1]], (403, b""))
        with self.assertLogs("pyhik.hikvision", logging.ERROR) as logged:
            camera, _ = set_up(device)
        self.assertIn("/Event/triggers -> 403", logged.output[0])
        self.assertEqual(camera.event_states, {})

    def test_each_refused_endpoint_is_refused_with_its_own_status(self):
        """HikCamera reads triggersCap when any triggers endpoint gave a server error."""
        for statuses in ((500, 404), (404, 500)):
            with self.subTest(statuses=statuses):
                routes = camera_routes()
                routes.update({endpoint: (status, b"") for endpoint, status in zip(TRIGGERS, statuses)})
                routes["/ISAPI/Event/triggersCap"] = (
                    200, b"<EventTriggersCap " + NS + b"><MotionDetectionTriggerCap/></EventTriggersCap>")
                device = self.dumped(routes)
                self.assertEqual([device.routes[endpoint][0] for endpoint in TRIGGERS], list(statuses))
                camera, _ = set_up(device)
                self.assertEqual(sensors(camera), ["Motion on channel 1"])

    def test_triggers_without_an_answer_are_not_replayed(self):
        routes = camera_routes()
        routes["/ISAPI/Event/triggers"] = (500, b"")
        routes["/Event/triggers"] = ISAPIConnectionError("Timeout connecting to 192.168.1.64")
        self.assertFalse(self.dumped(routes).has_event_documents)

    def test_recorded_events_reach_their_sensor(self):
        device = self.dumped(stream=self.stream(alert(), alert(b"videoloss"), alert(b"VMD", b"inactive")))
        self.assertEqual([path.name for path in device.streams], ["alert_stream-DS-2CD2385G1-I.txt"])
        camera, _ = set_up(device)
        events, missed = play(camera, device.streams[0].read_bytes())
        self.assertEqual((events, missed), (3, {}), "the keep-alive is not a miss")

    def test_an_event_no_sensor_takes_is_found(self):
        on_channel_2 = alert().replace(b"<channelID>1</channelID>", b"<channelID>2</channelID>")
        device = self.dumped(stream=self.stream(alert(), on_channel_2, on_channel_2))
        camera, _ = set_up(device)
        _, missed = play(camera, device.streams[0].read_bytes())
        self.assertEqual(missed, {("Motion", 2): 2})

    def test_a_folder_without_event_documents_is_left_to_test_fixtures(self):
        dump(FakeClient(camera_routes()), self.folder, log=lambda message: None)
        device = Device(self.folder)
        self.assertTrue(device.summary)
        self.assertFalse(device.has_event_documents)


if __name__ == "__main__":
    unittest.main()
