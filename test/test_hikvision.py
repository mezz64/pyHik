#!/usr/bin/env python3

import datetime
import io
import logging
import random
import requests
import threading
import time
import unittest
import urllib3
import uuid
import xml.etree.ElementTree as ET

from pathlib import Path
from unittest.mock import call, MagicMock, patch, PropertyMock
from pyhik.auth import HikAuth
from pyhik import hikvision
from pyhik.hikvision import (
    HikCamera, get_video_channels, inject_events_into_camera
)
from pyhik.constants import (
    CONNECT_TIMEOUT, DOWNLOAD_TIMEOUT, NVR_DEVICE, STREAM_AUTH_GRACE,
    STREAM_AUTH_RETRY_INTERVAL, STREAM_EMPTY_PAUSE, VALID_NOTIFICATION_METHODS,
    XML_NAMESPACE
)

XML = """<MotionDetection xmlns="http://www.hikvision.com/ver20/XMLSchema" version="2.0">
    <enabled>{}</enabled>
    <enableHighlight>true</enableHighlight>
    <samplingInterval>2</samplingInterval>
    <startTriggerTime>500</startTriggerTime>
    <endTriggerTime>500</endTriggerTime>
    <regionType>grid</regionType>
    <Grid>
        <rowGranularity>18</rowGranularity>
        <columnGranularity>22</columnGranularity>
    </Grid>
    <MotionDetectionLayout version="2.0">
        <sensitivityLevel>20</sensitivityLevel>
        <layout>
            <gridMap>000000000000000000000000000000000c007e0c007ffffc</gridMap>
        </layout>
    </MotionDetectionLayout>
</MotionDetection>"""


@patch("pyhik.hikvision.requests.Session")
class HikvisionTestCase(unittest.TestCase):
    @staticmethod
    def set_motion_detection_state(get, value):
        get.reset_mock()
        mock = get.return_value
        mock.reset_mock()
        type(mock).ok = PropertyMock(return_value=True)
        type(mock).status_code = PropertyMock(return_value=requests.codes.ok)
        type(mock).text = PropertyMock(
            return_value=XML.format("true" if value else "false")
        )
        return get

    @patch("pyhik.hikvision.HikCamera.get_device_info")
    @patch("pyhik.hikvision.HikCamera.get_event_triggers")
    def test_motion_detection(self, *args):

        session = args[-1].return_value
        get = session.get
        url = "http://localhost:80/ISAPI/System/Video/inputs/channels/1/motionDetection"

        # Motion detection disabled
        self.set_motion_detection_state(get, False)
        device = HikCamera(host="localhost")
        get.assert_called_once_with(url, timeout=CONNECT_TIMEOUT)
        self.assertIsNotNone(device)
        self.assertFalse(device.current_motion_detection_state)

        # Motion detection enabled
        self.set_motion_detection_state(get, True)
        device = HikCamera(host="localhost")
        self.assertIsNotNone(device)
        self.assertTrue(device.current_motion_detection_state)

        # Enable calls put with the expected data
        self.set_motion_detection_state(get, True)
        session.put.return_value = MagicMock(status_code=requests.codes.ok, ok=True)
        device.enable_motion_detection()
        put_url = "http://localhost:80/ISAPI/System/Video/inputs/channels/1/motionDetection"
        session.put.assert_called_once_with(put_url, data=XML.format("true").encode(), timeout=CONNECT_TIMEOUT)

        # Disable
        def change_get_response(url, data,timeout):
            self.set_motion_detection_state(get, False)
            return MagicMock(ok=True, status_code=requests.codes.ok)

        self.set_motion_detection_state(get, True)
        session.put = MagicMock(side_effect=change_get_response)
        device = HikCamera(host="localhost")
        self.assertTrue(device.current_motion_detection_state)
        device.disable_motion_detection()
        self.assertFalse(device.current_motion_detection_state)


@patch("pyhik.hikvision.requests.Session")
class MotionDetectionWriteFailureTestCase(unittest.TestCase):
    """A write the camera does not accept must not change the reported state."""

    def camera(self, mock_session_cls, enabled):
        session = mock_session_cls.return_value
        session.get.return_value = MagicMock(
            status_code=requests.codes.ok, text=XML.format(enabled)
        )
        with patch("pyhik.hikvision.HikCamera.get_device_info"), patch(
            "pyhik.hikvision.HikCamera.get_event_triggers"
        ):
            return HikCamera(host="localhost"), session

    def test_rejected_write_keeps_the_state(self, mock_session_cls):
        for status in (400, 403, 404, 500, 503):
            for enable, before in ((True, False), (False, True)):
                with self.subTest(status=status, enable=enable):
                    camera, session = self.camera(
                        mock_session_cls, "true" if before else "false"
                    )
                    session.put.return_value = MagicMock(
                        status_code=status, text="<ResponseStatus/>"
                    )
                    with self.assertLogs("pyhik.hikvision", "ERROR") as logs:
                        if enable:
                            camera.enable_motion_detection()
                        else:
                            camera.disable_motion_detection()
                    self.assertEqual(camera.current_motion_detection_state, before)
                    self.assertIn(str(status), logs.output[0])

    def test_unauthorized_write_keeps_the_state(self, mock_session_cls):
        camera, session = self.camera(mock_session_cls, "false")
        session.put.return_value = MagicMock(status_code=requests.codes.unauthorized)
        camera.enable_motion_detection()
        self.assertFalse(camera.current_motion_detection_state)

    def test_unreachable_camera_keeps_the_state(self, mock_session_cls):
        camera, session = self.camera(mock_session_cls, "false")
        session.put.side_effect = requests.exceptions.ConnectionError("down")
        camera.enable_motion_detection()
        self.assertFalse(camera.current_motion_detection_state)

    def test_accepted_write_changes_the_state(self, mock_session_cls):
        camera, session = self.camera(mock_session_cls, "false")
        session.put.return_value = MagicMock(status_code=requests.codes.ok)
        camera.enable_motion_detection()
        self.assertTrue(camera.current_motion_detection_state)


# XML for testing get_event_triggers with various notification methods
EVENT_TRIGGERS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<EventTriggerList xmlns="http://www.hikvision.com/ver20/XMLSchema" version="2.0">
    <EventTrigger version="2.0">
        <id>1</id>
        <eventType>VMD</eventType>
        <videoInputChannelID>1</videoInputChannelID>
        <EventTriggerNotificationList>
            <EventTriggerNotification>
                <id>1</id>
                <notificationMethod>record</notificationMethod>
            </EventTriggerNotification>
        </EventTriggerNotificationList>
    </EventTrigger>
    <EventTrigger version="2.0">
        <id>2</id>
        <eventType>linedetection</eventType>
        <videoInputChannelID>2</videoInputChannelID>
        <EventTriggerNotificationList>
            <EventTriggerNotification>
                <id>1</id>
                <notificationMethod>email</notificationMethod>
            </EventTriggerNotification>
        </EventTriggerNotificationList>
    </EventTrigger>
    <EventTrigger version="2.0">
        <id>3</id>
        <eventType>fielddetection</eventType>
        <videoInputChannelID>3</videoInputChannelID>
        <EventTriggerNotificationList>
            <EventTriggerNotification>
                <id>1</id>
                <notificationMethod>beep</notificationMethod>
            </EventTriggerNotification>
        </EventTriggerNotificationList>
    </EventTrigger>
    <EventTrigger version="2.0">
        <id>4</id>
        <eventType>VMD</eventType>
        <videoInputChannelID>4</videoInputChannelID>
        <EventTriggerNotificationList>
            <EventTriggerNotification>
                <id>1</id>
                <notificationMethod>center</notificationMethod>
            </EventTriggerNotification>
        </EventTriggerNotificationList>
    </EventTrigger>
    <EventTrigger version="2.0">
        <id>5</id>
        <eventType>VMD</eventType>
        <videoInputChannelID>5</videoInputChannelID>
        <EventTriggerNotificationList>
            <EventTriggerNotification>
                <id>1</id>
                <notificationMethod>HTTP</notificationMethod>
            </EventTriggerNotification>
        </EventTriggerNotificationList>
    </EventTrigger>
</EventTriggerList>"""


class GetEventTriggersTestCase(unittest.TestCase):
    @patch("pyhik.hikvision.requests.Session")
    @patch("pyhik.hikvision.HikCamera.get_device_info")
    def test_default_notification_methods(self, mock_info, mock_session):
        """Test that get_event_triggers defaults to center and HTTP only."""
        mock_info.return_value = {"deviceName": "Test", "deviceID": "12345678901"}
        session = mock_session.return_value
        response = MagicMock()
        response.status_code = requests.codes.ok
        response.text = EVENT_TRIGGERS_XML
        session.get.return_value = response

        camera = HikCamera(host="localhost")
        # Call get_event_triggers with default (no args)
        events = camera.get_event_triggers()

        # Should only find VMD on channels 4 and 5 (center and HTTP)
        self.assertIn("VMD", events)
        self.assertEqual(sorted(events["VMD"]), [4, 5])

        # Should NOT find events with record, email, beep notification methods
        self.assertNotIn("linedetection", events)
        self.assertNotIn("fielddetection", events)

    @patch("pyhik.hikvision.requests.Session")
    @patch("pyhik.hikvision.HikCamera.get_device_info")
    def test_custom_notification_methods(self, mock_info, mock_session):
        """Test that get_event_triggers accepts custom notification methods."""
        mock_info.return_value = {"deviceName": "Test", "deviceID": "12345678901"}
        session = mock_session.return_value
        response = MagicMock()
        response.status_code = requests.codes.ok
        response.text = EVENT_TRIGGERS_XML
        session.get.return_value = response

        camera = HikCamera(host="localhost")
        # Call get_event_triggers with expanded notification methods
        events = camera.get_event_triggers(
            notification_methods={'center', 'HTTP', 'record', 'email', 'beep'}
        )

        # Should find VMD on channels 1, 4, 5 (record, center, HTTP)
        self.assertIn("VMD", events)
        self.assertEqual(sorted(events["VMD"]), [1, 4, 5])

        # Should find linedetection on channel 2 (email)
        self.assertIn("linedetection", events)
        self.assertEqual(events["linedetection"], [2])

        # Should find fielddetection on channel 3 (beep)
        self.assertIn("fielddetection", events)
        self.assertEqual(events["fielddetection"], [3])

    @patch("pyhik.hikvision.requests.Session")
    @patch("pyhik.hikvision.HikCamera.get_device_info")
    def test_valid_notification_methods_constant(self, mock_info, mock_session):
        """Test using VALID_NOTIFICATION_METHODS constant."""
        mock_info.return_value = {"deviceName": "Test", "deviceID": "12345678901"}
        session = mock_session.return_value
        response = MagicMock()
        response.status_code = requests.codes.ok
        response.text = EVENT_TRIGGERS_XML
        session.get.return_value = response

        camera = HikCamera(host="localhost")
        # Use the exported constant
        events = camera.get_event_triggers(
            notification_methods=VALID_NOTIFICATION_METHODS
        )

        # Should find all events
        self.assertIn("VMD", events)
        self.assertEqual(sorted(events["VMD"]), [1, 4, 5])
        self.assertIn("linedetection", events)
        self.assertIn("fielddetection", events)

    @patch("pyhik.hikvision.requests.Session")
    @patch("pyhik.hikvision.HikCamera.get_device_info")
    def test_case_insensitive_notification_methods(self, mock_info, mock_session):
        """Test that notification method matching is case insensitive."""
        mock_info.return_value = {"deviceName": "Test", "deviceID": "12345678901"}
        session = mock_session.return_value
        response = MagicMock()
        response.status_code = requests.codes.ok
        response.text = EVENT_TRIGGERS_XML
        session.get.return_value = response

        camera = HikCamera(host="localhost")
        # Use uppercase - should still match lowercase in XML
        events = camera.get_event_triggers(
            notification_methods={'CENTER', 'http', 'RECORD'}
        )

        # Should find VMD on channels 1, 4, 5
        self.assertIn("VMD", events)
        self.assertEqual(sorted(events["VMD"]), [1, 4, 5])


    @patch("pyhik.hikvision.requests.Session")
    @patch("pyhik.hikvision.HikCamera.get_device_info")
    def test_failed_fetch_logs_status_codes(self, mock_info, mock_session):
        """Test that a failed triggers fetch logs each URL's HTTP status."""
        mock_info.return_value = {"deviceName": "Test", "deviceID": "12345678901"}
        session = mock_session.return_value
        session.get.return_value = MagicMock(status_code=404)
        camera = HikCamera(host="localhost")
        session.get.side_effect = [
            MagicMock(status_code=401),
            MagicMock(status_code=404),
        ]
        with self.assertLogs("pyhik.hikvision", level="ERROR") as logs:
            self.assertIsNone(camera.get_event_triggers())

        self.assertIn("/ISAPI/Event/triggers -> 401", logs.output[0])
        self.assertIn("/Event/triggers -> 404", logs.output[0])

class URLParsingTestCase(unittest.TestCase):
    """Test that URL parsing handles various host formats correctly."""

    @patch("pyhik.hikvision.requests.Session")
    @patch("pyhik.hikvision.HikCamera.initialize")
    def test_plain_host(self, mock_init, mock_session):
        """Test host as plain IP address."""
        camera = HikCamera(host="192.168.1.100", port=80)
        self.assertEqual(camera.host, "192.168.1.100")
        self.assertEqual(camera.root_url, "http://192.168.1.100:80")

    @patch("pyhik.hikvision.requests.Session")
    @patch("pyhik.hikvision.HikCamera.initialize")
    def test_host_with_scheme(self, mock_init, mock_session):
        """Test host as URL with http scheme."""
        camera = HikCamera(host="http://192.168.1.100", port=80)
        self.assertEqual(camera.host, "192.168.1.100")
        self.assertEqual(camera.root_url, "http://192.168.1.100:80")

    @patch("pyhik.hikvision.requests.Session")
    @patch("pyhik.hikvision.HikCamera.initialize")
    def test_host_with_scheme_and_port(self, mock_init, mock_session):
        """Test host as URL with scheme and port - port in URL takes precedence."""
        camera = HikCamera(host="http://192.168.1.100:8080", port=80)
        self.assertEqual(camera.host, "192.168.1.100")
        self.assertEqual(camera.root_url, "http://192.168.1.100:8080")

    @patch("pyhik.hikvision.requests.Session")
    @patch("pyhik.hikvision.HikCamera.initialize")
    def test_host_with_https(self, mock_init, mock_session):
        """Test host with https scheme."""
        camera = HikCamera(host="https://192.168.1.100", port=443)
        self.assertEqual(camera.host, "192.168.1.100")
        self.assertEqual(camera.root_url, "https://192.168.1.100:443")

    @patch("pyhik.hikvision.requests.Session")
    @patch("pyhik.hikvision.HikCamera.initialize")
    def test_hostname(self, mock_init, mock_session):
        """Test with hostname instead of IP."""
        camera = HikCamera(host="camera.local", port=80)
        self.assertEqual(camera.host, "camera.local")
        self.assertEqual(camera.root_url, "http://camera.local:80")


TRIGGERS_CAP_XML = """<?xml version="1.0" encoding="UTF-8"?>
<EventTriggersCap version="2.0" xmlns="http://www.hikvision.com/ver20/XMLSchema">
<NicbrokenTriggerCap>
</NicbrokenTriggerCap>
<IpconflictTriggerCap>
</IpconflictTriggerCap>
<IllaccesTriggerCap>
<isSupportCenter>true</isSupportCenter>
<isSupportEmail>true</isSupportEmail>
</IllaccesTriggerCap>
<MotionDetectionTriggerCap>
<isSupportCenter>true</isSupportCenter>
<isSupportFTP>true</isSupportFTP>
<isSupportEmail>true</isSupportEmail>
</MotionDetectionTriggerCap>
</EventTriggersCap>"""

DISKFULL_ERROR_XML = """<?xml version="1.0" encoding="UTF-8"?>
<ResponseStatus version="2.0" xmlns="http://www.hikvision.com/ver20/XMLSchema">
<statusCode>3</statusCode>
<statusString>Device Error</statusString>
<subStatusCode>deviceError</subStatusCode>
<description>isapi_get_event_triggerinfo error: diskfull ;</description>
</ResponseStatus>"""


def _fake_get(url_to_response):
    """Build a session.get that answers by URL path (404 if unlisted)."""
    def _get(url, **kwargs):
        path = url.split('localhost:80', 1)[-1]
        status, text = url_to_response.get(path, (404, ""))
        resp = MagicMock()
        resp.status_code = status
        resp.text = text
        return resp
    return _get


class TriggersCapFallbackTestCase(unittest.TestCase):
    def _camera(self, mock_session, responses):
        mock_session.return_value.get.side_effect = _fake_get(responses)
        return HikCamera(host="localhost")

    @patch("pyhik.hikvision.requests.Session")
    @patch("pyhik.hikvision.HikCamera.get_device_info")
    def test_fallback_when_triggers_return_500(self, mock_info, mock_session):
        mock_info.return_value = {"deviceName": "Test", "deviceID": "12345678901"}
        camera = self._camera(mock_session, {
            "/ISAPI/Event/triggers": (500, DISKFULL_ERROR_XML),
            "/Event/triggers": (500, DISKFULL_ERROR_XML),
            "/ISAPI/Event/triggersCap": (200, TRIGGERS_CAP_XML),
        })
        events = camera.get_event_triggers()
        self.assertEqual(events, {
            "VMD": [1], "nicbroken": [1], "ipconflict": [1], "illaccess": [1]})
        self.assertEqual(camera.device_type, "CAM")

    @patch("pyhik.hikvision.requests.Session")
    @patch("pyhik.hikvision.HikCamera.get_device_info")
    def test_initialize_creates_event_states(self, mock_info, mock_session):
        mock_info.return_value = {"deviceName": "Test", "deviceID": "12345678901"}
        camera = self._camera(mock_session, {
            "/ISAPI/Event/triggers": (500, DISKFULL_ERROR_XML),
            "/Event/triggers": (500, DISKFULL_ERROR_XML),
            "/ISAPI/Event/triggersCap": (200, TRIGGERS_CAP_XML),
            "/ISAPI/System/Video/inputs/channels/1/motionDetection": (404, ""),
        })
        camera.initialize()
        self.assertEqual(
            sorted(camera.event_states),
            ["IP Conflict", "Illegal Access", "Motion", "Net Interface Broken"])
        self.assertEqual(camera.event_states["Motion"][0][1], 1)

    @patch("pyhik.hikvision.requests.Session")
    @patch("pyhik.hikvision.HikCamera.get_device_info")
    def test_fallback_finds_line_and_field_detection(self, mock_info, mock_session):
        """Named as a DS-2CD2232-I5 (V5.3.0) and a DS-2CD3132-I (V5.2.5) name them."""
        mock_info.return_value = {"deviceName": "Test", "deviceID": "12345678901"}
        camera = self._camera(mock_session, {
            "/ISAPI/Event/triggers": (500, DISKFULL_ERROR_XML),
            "/Event/triggers": (500, DISKFULL_ERROR_XML),
            "/ISAPI/Event/triggersCap": (200, TRIGGERS_CAP_XML.replace(
                "</EventTriggersCap>",
                "<FiledDetectTriggerCap></FiledDetectTriggerCap>"
                "<LineDetectTriggerCap></LineDetectTriggerCap></EventTriggersCap>")),
        })
        self.assertIn("Field Detection", camera.event_states)
        self.assertIn("Line Crossing", camera.event_states)

    @patch("pyhik.hikvision.requests.Session")
    @patch("pyhik.hikvision.HikCamera.get_device_info")
    def test_no_events_when_triggers_cap_also_fails(self, mock_info, mock_session):
        mock_info.return_value = {"deviceName": "Test", "deviceID": "12345678901"}
        camera = self._camera(mock_session, {
            "/ISAPI/Event/triggers": (500, DISKFULL_ERROR_XML),
            "/Event/triggers": (500, DISKFULL_ERROR_XML),
            "/ISAPI/Event/triggersCap": (404, ""),
        })
        self.assertIsNone(camera.get_event_triggers())

    @patch("pyhik.hikvision.requests.Session")
    @patch("pyhik.hikvision.HikCamera.get_device_info")
    def test_triggers_cap_unused_when_triggers_work(self, mock_info, mock_session):
        mock_info.return_value = {"deviceName": "Test", "deviceID": "12345678901"}
        camera = self._camera(mock_session, {
            "/ISAPI/Event/triggers": (200, EVENT_TRIGGERS_XML),
        })
        events = camera.get_event_triggers()
        self.assertEqual(sorted(events["VMD"]), [4, 5])

    @patch("pyhik.hikvision.requests.Session")
    @patch("pyhik.hikvision.HikCamera.get_device_info")
    def test_nvr_keeps_type_and_urls_on_500(self, mock_info, mock_session):
        mock_info.return_value = {
            "deviceName": "Test", "deviceID": "12345678901",
            "deviceType": "NVR"}
        camera = self._camera(mock_session, {
            "/ISAPI/Event/triggers": (500, DISKFULL_ERROR_XML),
            "/Event/triggers": (500, DISKFULL_ERROR_XML),
            "/ISAPI/Event/triggersCap": (200, TRIGGERS_CAP_XML),
            "/ISAPI/System/Video/inputs/channels/1/motionDetection": (404, ""),
        })
        camera.usr, camera.pwd = "u", "p"
        camera.initialize()
        self.assertEqual(camera.device_type, "NVR")
        self.assertIn("Motion", camera.event_states)
        self.assertEqual(
            camera.get_stream_url(channel=2),
            "rtsp://u:p@localhost:554/Streaming/Channels/201")

    @patch("pyhik.hikvision.requests.Session")
    @patch("pyhik.hikvision.HikCamera.get_device_info")
    def test_nvr_with_one_channel_keeps_type_and_urls(self, mock_info, mock_session):
        triggers = """<EventNotification><EventTriggerList><EventTrigger>
            <eventType>VMD</eventType>
            <videoInputChannelID>1</videoInputChannelID>
            <EventTriggerNotificationList><EventTriggerNotification>
                <notificationMethod>center</notificationMethod>
            </EventTriggerNotification></EventTriggerNotificationList>
        </EventTrigger></EventTriggerList></EventNotification>"""
        for info_type, device_type, stream in (
                ("NVR", "NVR", 101), ("DVR", "NVR", 101), ("IPCamera", "CAM", 1)):
            with self.subTest(deviceType=info_type):
                mock_info.return_value = {
                    "deviceName": "Test", "deviceID": "12345678901",
                    "deviceType": info_type}
                camera = self._camera(mock_session, {
                    "/ISAPI/Event/triggers": (200, triggers),
                    "/ISAPI/System/Video/inputs/channels/1/motionDetection": (404, ""),
                })
                camera.usr, camera.pwd = "u", "p"
                camera.initialize()
                self.assertEqual(camera.event_states["Motion"][0][1], 1)
                self.assertEqual(camera.device_type, device_type)
                self.assertEqual(
                    camera.get_stream_url(channel=1),
                    "rtsp://u:p@localhost:554/Streaming/Channels/%d" % stream)

    @patch("pyhik.hikvision.requests.Session")
    @patch("pyhik.hikvision.HikCamera.get_device_info")
    def test_no_fallback_without_5xx(self, mock_info, mock_session):
        mock_info.return_value = {"deviceName": "Test", "deviceID": "12345678901"}
        for status in (401, 403, 404):
            camera = self._camera(mock_session, {
                "/ISAPI/Event/triggers": (status, ""),
                "/Event/triggers": (status, ""),
                "/ISAPI/Event/triggersCap": (200, TRIGGERS_CAP_XML),
            })
            self.assertIsNone(camera.get_event_triggers())
            self.assertIsNone(camera.device_type)


class InjectEventsTestCase(unittest.TestCase):
    def test_inject_events_adds_new_events(self):
        """Test that inject_events adds new events to camera event_states."""
        camera = MagicMock()
        camera.event_states = {}

        events = {
            "Motion": [1, 2],
            "Line Crossing": [3]
        }

        inject_events_into_camera(camera, events)

        camera.inject_events.assert_called_once_with(events)

    @patch("pyhik.hikvision.requests.Session")
    @patch("pyhik.hikvision.HikCamera.get_device_info")
    @patch("pyhik.hikvision.HikCamera.get_event_triggers")
    def test_inject_events_method(self, mock_triggers, mock_info, mock_session):
        """Test that HikCamera.inject_events correctly adds events."""
        mock_info.return_value = {"deviceName": "Test", "deviceID": "12345678901"}
        mock_triggers.return_value = {}
        session = mock_session.return_value
        session.get.return_value = MagicMock(status_code=requests.codes.not_found)

        camera = HikCamera(host="localhost")
        camera.event_states = {}

        # Inject events
        events = {
            "Motion": [1, 2],
            "Line Crossing": [3]
        }
        camera.inject_events(events)

        # Verify events were added
        self.assertIn("Motion", camera.event_states)
        self.assertEqual(len(camera.event_states["Motion"]), 2)
        self.assertEqual(camera.event_states["Motion"][0][1], 1)  # channel 1
        self.assertEqual(camera.event_states["Motion"][1][1], 2)  # channel 2
        self.assertFalse(camera.event_states["Motion"][0][0])  # not active

        self.assertIn("Line Crossing", camera.event_states)
        self.assertEqual(len(camera.event_states["Line Crossing"]), 1)
        self.assertEqual(camera.event_states["Line Crossing"][0][1], 3)  # channel 3

    @patch("pyhik.hikvision.requests.Session")
    @patch("pyhik.hikvision.HikCamera.get_device_info")
    @patch("pyhik.hikvision.HikCamera.get_event_triggers")
    def test_inject_events_does_not_duplicate(self, mock_triggers, mock_info, mock_session):
        """Test that inject_events doesn't add duplicate channel events."""
        mock_info.return_value = {"deviceName": "Test", "deviceID": "12345678901"}
        mock_triggers.return_value = {}
        session = mock_session.return_value
        session.get.return_value = MagicMock(status_code=requests.codes.not_found)

        camera = HikCamera(host="localhost")
        camera.event_states = {
            "Motion": [[False, 1, 0, None]]  # Already has channel 1
        }

        # Try to inject event for same channel
        events = {"Motion": [1, 2]}
        camera.inject_events(events)

        # Should only have 2 entries (original + channel 2, not duplicate of 1)
        self.assertEqual(len(camera.event_states["Motion"]), 2)
        channels = [sensor[1] for sensor in camera.event_states["Motion"]]
        self.assertEqual(sorted(channels), [1, 2])


class ThreadSafetyTestCase(unittest.TestCase):
    """Tests for thread-safe session separation between API and stream."""

    @patch("pyhik.hikvision.HikCamera.get_device_info")
    @patch("pyhik.hikvision.HikCamera.get_event_triggers")
    @patch("pyhik.hikvision.requests.Session")
    def test_separate_sessions_created(self, mock_session_cls, mock_triggers, mock_info):
        """Test that two separate sessions are created for API and stream."""
        mock_info.return_value = {"deviceName": "Test", "deviceID": "12345678901"}
        mock_triggers.return_value = {}

        api_session = MagicMock(name="api_session")
        stream_session = MagicMock(name="stream_session")
        api_session.get.return_value = MagicMock(status_code=requests.codes.not_found)
        mock_session_cls.side_effect = [api_session, stream_session]

        camera = HikCamera(host="localhost")

        # requests.Session() should be called twice
        self.assertEqual(mock_session_cls.call_count, 2)

        # The two sessions should be different objects
        self.assertIsNot(camera.hik_request, camera.hik_request_stream)
        self.assertIs(camera.hik_request, api_session)
        self.assertIs(camera.hik_request_stream, stream_session)

        # Both should have auth and headers configured
        api_session.headers.update.assert_called_once()
        stream_session.headers.update.assert_called_once()

    @patch("pyhik.hikvision.HikCamera.get_motion_detection")
    @patch("pyhik.hikvision.HikCamera.get_device_info")
    @patch("pyhik.hikvision.HikCamera.get_event_triggers")
    @patch("pyhik.hikvision.requests.Session")
    def test_both_sessions_share_one_authentication(
        self, mock_session_cls, mock_triggers, mock_info, mock_motion
    ):
        """Both sessions follow the same negotiation, so that a scheme the
        device asks for on one is used on the other too (#174)."""
        mock_info.return_value = {"deviceName": "Test", "deviceID": "12345678901"}
        mock_triggers.return_value = {}
        api_session = MagicMock(name="api_session")
        stream_session = MagicMock(name="stream_session")
        mock_session_cls.side_effect = [api_session, stream_session]

        HikCamera(host="localhost", usr="admin", pwd="pass")

        self.assertIsInstance(api_session.auth, HikAuth)
        self.assertIs(api_session.auth, stream_session.auth)

    @patch("pyhik.hikvision.HikCamera.get_motion_detection")
    @patch("pyhik.hikvision.HikCamera.get_device_info")
    @patch("pyhik.hikvision.HikCamera.get_event_triggers")
    @patch("pyhik.hikvision.requests.Session")
    def test_snapshot_uses_api_session(
        self, mock_session_cls, mock_triggers, mock_info, mock_motion
    ):
        """Test that get_snapshot uses the API session, not the stream session."""
        mock_info.return_value = {"deviceName": "Test", "deviceID": "12345678901"}
        mock_triggers.return_value = {}

        api_session = MagicMock(name="api_session")
        stream_session = MagicMock(name="stream_session")
        mock_session_cls.side_effect = [api_session, stream_session]

        camera = HikCamera(host="localhost")

        # Reset call counts from initialization, then set up snapshot response
        api_session.get.reset_mock()
        api_session.get.return_value = MagicMock(
            status_code=requests.codes.ok, content=b"image_data"
        )

        result = camera.get_snapshot()

        # API session should have been called for the snapshot
        snapshot_url = "http://localhost:80/ISAPI/Streaming/channels/1/picture"
        api_session.get.assert_called_with(snapshot_url, timeout=10)

        # Stream session should NOT have been called for the snapshot
        stream_session.get.assert_not_called()
        self.assertEqual(result, b"image_data")

    @staticmethod
    def nvr_camera():
        """Create an NVR without running unrelated initialization requests."""
        camera = object.__new__(HikCamera)
        camera.device_type = NVR_DEVICE
        camera.root_url = "http://localhost:80"
        camera.name = "Test"
        camera.hik_request = MagicMock(name="api_session")
        camera._snapshots = {}
        camera._snapshots_lock = threading.Lock()
        return camera

    def test_nvr_snapshot_falls_back_to_streaming_proxy(self):
        """Test that NVR snapshots fall back to the streaming proxy endpoint."""
        camera = self.nvr_camera()
        camera.hik_request.get.side_effect = [
            MagicMock(status_code=requests.codes.bad_request),
            MagicMock(status_code=requests.codes.ok, content=b"proxy_image"),
        ]

        self.assertEqual(camera.get_snapshot(channel=2), b"proxy_image")
        self.assertEqual(
            camera.hik_request.get.call_args_list,
            [
                call(
                    "http://localhost:80/ISAPI/Streaming/channels/201/picture",
                    timeout=10,
                ),
                call(
                    "http://localhost:80/ISAPI/ContentMgmt/StreamingProxy/channels/201/picture",
                    timeout=10,
                ),
            ],
        )

    def test_nvr_snapshot_keeps_working_streaming_endpoint(self):
        """Test that a working NVR snapshot endpoint is not retried."""
        camera = self.nvr_camera()
        camera.hik_request.get.return_value = MagicMock(
            status_code=requests.codes.ok, content=b"legacy_image"
        )

        self.assertEqual(camera.get_snapshot(), b"legacy_image")
        camera.hik_request.get.assert_called_once_with(
            "http://localhost:80/ISAPI/Streaming/channels/101/picture", timeout=10
        )

    def test_nvr_snapshot_does_not_fall_back_after_auth_failure(self):
        """Test that snapshot authentication failures are not retried."""
        camera = self.nvr_camera()
        camera.hik_request.get.return_value = MagicMock(
            status_code=requests.codes.unauthorized
        )

        self.assertIsNone(camera.get_snapshot())
        camera.hik_request.get.assert_called_once_with(
            "http://localhost:80/ISAPI/Streaming/channels/101/picture", timeout=10
        )

    @patch("pyhik.hikvision.HikCamera.get_device_info")
    @patch("pyhik.hikvision.HikCamera.get_event_triggers")
    @patch("pyhik.hikvision.requests.Session")
    def test_closing_stream_session_does_not_affect_api_session(
        self, mock_session_cls, mock_triggers, mock_info
    ):
        """Test that closing the stream session doesn't close the API session."""
        mock_info.return_value = {"deviceName": "Test", "deviceID": "12345678901"}
        mock_triggers.return_value = {}

        api_session = MagicMock(name="api_session")
        stream_session = MagicMock(name="stream_session")
        api_session.get.return_value = MagicMock(status_code=requests.codes.not_found)
        mock_session_cls.side_effect = [api_session, stream_session]

        camera = HikCamera(host="localhost")

        # Simulate what alert_stream does on reconnect
        camera.hik_request_stream.close()

        # Stream session should be closed
        stream_session.close.assert_called_once()

        # API session should NOT be closed
        api_session.close.assert_not_called()


ALERT_XML = """<EventNotificationAlert \
xmlns="http://www.hikvision.com/ver20/XMLSchema" version="2.0">
<ipAddress>192.168.1.100</ipAddress>
<protocolType>HTTP</protocolType>
<channelID>1</channelID>
<dateTime>2026-06-08T12:00:00+00:00</dateTime>
<activePostCount>1</activePostCount>
<eventType>{etype}</eventType>
<eventState>active</eventState>
<eventDescription>Motion alarm</eventDescription>
{extra}
</EventNotificationAlert>"""


def alert(etype="VMD", extra=""):
    """One alert packet. extra goes inside it, for the target elements."""
    return ET.fromstring(ALERT_XML.format(etype=etype, extra=extra))


def make_camera(triggers=None):
    """Build a HikCamera with a stubbed device and event trigger list."""
    with patch("pyhik.hikvision.requests.Session") as mock_session, \
            patch("pyhik.hikvision.HikCamera.get_device_info") as mock_info, \
            patch("pyhik.hikvision.HikCamera.get_event_triggers") as mock_triggers:
        mock_info.return_value = {
            "deviceName": "Test", "deviceID": "12345678901"}
        mock_triggers.return_value = triggers if triggers is not None else {"VMD": [1]}
        mock_session.return_value.get.return_value = MagicMock(
            status_code=requests.codes.not_found)
        return HikCamera(host="localhost")


class DeviceInfoLoggingTestCase(unittest.TestCase):
    """A device asked for its information again and again does not fill the log."""

    OFFLINE = requests.exceptions.ConnectionError("no route")
    REFUSED = MagicMock(status_code=401)
    NOT_XML = MagicMock(status_code=200, text="<html><br>login")
    ANSWER = MagicMock(
        status_code=200, text="<DeviceInfo><model>DS-X</model></DeviceInfo>")

    def levels(self, camera, *answers):
        """The level of what each answer logs, one record at most for each."""
        found = []
        for answer in answers:
            camera.hik_request.get.side_effect = [answer]
            with self.assertLogs("pyhik.hikvision", logging.DEBUG) as logged:
                logging.getLogger("pyhik.hikvision").debug("end")
                info = camera.get_device_info()
            self.assertEqual(info, {"model": "DS-X"} if answer is self.ANSWER else None)
            records = [r for r in logged.records if r.getMessage() != "end"]
            self.assertLessEqual(len(records), 1)
            found.append(records[0].levelname if records else None)
        return found

    def test_a_problem_is_an_error_once(self):
        for name in ("OFFLINE", "REFUSED", "NOT_XML"):
            with self.subTest(name):
                answer = getattr(self, name)
                self.assertEqual(self.levels(make_camera(), answer, answer, answer),
                                 ["ERROR", "DEBUG", "DEBUG"])

    def test_it_is_an_error_again_after_the_device_answered(self):
        self.assertEqual(
            self.levels(make_camera(), self.OFFLINE, self.OFFLINE, self.ANSWER, self.OFFLINE),
            ["ERROR", "DEBUG", None, "ERROR"])

    def test_another_problem_is_an_error_too(self):
        self.assertEqual(
            self.levels(make_camera(), self.OFFLINE, self.REFUSED, self.OFFLINE, self.REFUSED),
            ["ERROR", "ERROR", "DEBUG", "DEBUG"])

    def test_each_camera_logs_its_own(self):
        self.levels(make_camera(), self.OFFLINE)
        self.assertEqual(self.levels(make_camera(), self.OFFLINE), ["ERROR"])

    def test_auth_failed_is_set_every_time(self):
        camera = make_camera()
        self.levels(camera, self.REFUSED, self.REFUSED)
        self.assertTrue(camera.auth_failed)


class SharedSnapshotTestCase(unittest.TestCase):
    """A snapshot asked for while its channel's picture is taken shares it.

    The device holds each picture request until the test lets it answer, so the
    tests decide which calls come while a request is under way, with no sleeps.
    """

    def setUp(self):
        self.camera = ThreadSafetyTestCase.nvr_camera()
        self.camera.hik_request.get.side_effect = self._get
        self.sent = []
        self._sent = threading.Semaphore(0)
        self._joined = threading.Semaphore(0)
        self.answer = threading.Event()
        # Each picture is its URL, so a picture shows which request it is from.
        self.respond = lambda url: MagicMock(
            status_code=requests.codes.ok, content=url.encode())

        wait = hikvision._SharedRequest.wait

        def joined(request):
            self._joined.release()
            return wait(request)

        patcher = patch.object(hikvision._SharedRequest, "wait", joined)
        patcher.start()
        self.addCleanup(patcher.stop)
        # Never leave a thread waiting for an answer.
        self.addCleanup(self.answer.set)

    def _get(self, url, timeout):
        self.sent.append(url)
        self._sent.release()
        self.answer.wait(5)
        return self.respond(url)

    def _call(self, channel):
        """Call get_snapshot(channel) in a thread of its own."""
        outcome = {}

        def run():
            try:
                outcome["picture"] = self.camera.get_snapshot(channel)
            except Exception as err:  # pylint: disable=broad-except
                outcome["error"] = err

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return thread, outcome

    def _wait_sent(self, count):
        """Wait until `count` more requests are under way."""
        for _ in range(count):
            self.assertTrue(self._sent.acquire(timeout=5))

    def _wait_joined(self, count):
        """Wait until `count` more calls wait for a request under way."""
        for _ in range(count):
            self.assertTrue(self._joined.acquire(timeout=5))

    @staticmethod
    def _outcomes(*calls):
        outcomes = []
        for thread, outcome in calls:
            thread.join(5)
            assert not thread.is_alive()
            outcomes.append(outcome)
        return outcomes

    def test_calls_during_a_request_share_its_picture(self):
        first = self._call(1)
        self._wait_sent(1)
        others = [self._call(1) for _ in range(3)]
        self._wait_joined(3)
        self.answer.set()

        picture = b"http://localhost:80/ISAPI/Streaming/channels/101/picture"
        self.assertEqual(self._outcomes(first, *others),
                         [{"picture": picture}] * 4)
        self.assertEqual(len(self.sent), 1)

    def test_channels_of_an_nvr_do_not_wait_for_each_other(self):
        one = self._call(1)
        self._wait_sent(1)
        two = self._call(2)
        # Sent while the first one is still under way.
        self._wait_sent(1)
        self.answer.set()

        self.assertEqual(self._outcomes(one, two), [
            {"picture": b"http://localhost:80/ISAPI/Streaming/channels/101/picture"},
            {"picture": b"http://localhost:80/ISAPI/Streaming/channels/201/picture"},
        ])

    def test_a_call_after_the_answer_sends_a_new_request(self):
        self.answer.set()

        self.camera.get_snapshot(1)
        self.camera.get_snapshot(1)

        self.assertEqual(len(self.sent), 2)

    def test_a_failed_request_fails_for_its_waiters_too(self):
        """A 503, and the proxy fallback it leads to on an NVR, are sent once
        for every call that waits, not once per call."""
        self.respond = lambda url: MagicMock(
            status_code=requests.codes.service_unavailable)
        first = self._call(1)
        self._wait_sent(1)
        other = self._call(1)
        self._wait_joined(1)
        self.answer.set()

        self.assertEqual(self._outcomes(first, other), [{"picture": None}] * 2)
        self.assertEqual(self.sent, [
            "http://localhost:80/ISAPI/Streaming/channels/101/picture",
            "http://localhost:80/ISAPI/ContentMgmt/StreamingProxy/channels/101/picture",
        ])

    def test_an_error_goes_to_every_waiter_and_is_not_kept(self):
        error = RuntimeError("unexpected")

        def respond(url):
            raise error

        self.respond = respond
        first = self._call(1)
        self._wait_sent(1)
        other = self._call(1)
        self._wait_joined(1)
        self.answer.set()

        self.assertEqual(self._outcomes(first, other), [{"error": error}] * 2)

        self.respond = lambda url: MagicMock(
            status_code=requests.codes.ok, content=b"picture")
        self.assertEqual(self.camera.get_snapshot(1), b"picture")


class UnsupportedSensorTypeTestCase(unittest.TestCase):
    """Devices report event types pyHik doesn't model; that is normal and
    must not log a warning on every startup or an error on every packet."""

    def test_initialize_skips_unsupported_types_quietly(self):
        with self.assertNoLogs("pyhik.hikvision", level=logging.WARNING):
            camera = make_camera({"storageDetection": [1], "VMD": [1]})

        self.assertEqual(set(camera.event_states), {"Motion"})

    def test_process_stream_ignores_unsupported_event_type(self):
        camera = make_camera()
        tree = alert("storageDetection")

        with self.assertNoLogs("pyhik.hikvision", level=logging.ERROR):
            camera.process_stream(tree)

        self.assertFalse(camera.fetch_attributes("Motion", 1)[0])

    def test_process_stream_logs_packet_without_event_type(self):
        camera = make_camera()
        raw = (ALERT_XML.replace("<eventType>{etype}</eventType>", "")
               .format(extra="<channelName>doroga</channelName>"))
        tree = ET.fromstring(raw)

        with self.assertLogs("pyhik.hikvision", level=logging.DEBUG) as logs:
            camera.process_stream(tree, raw)
            # A device repeating the packet does not flood the log.
            camera.process_stream(tree, raw)

        ignored = [line for line in logs.output
                   if "carries no event type" in line]
        self.assertEqual(len(ignored), 1)
        # The raw packet, namespace declaration included, is in the log line.
        self.assertIn("doroga", ignored[0])
        self.assertIn('xmlns="http://www.hikvision.com/ver20/XMLSchema"',
                      ignored[0])
        self.assertFalse(camera.fetch_attributes("Motion", 1)[0])

    def test_process_stream_caps_logged_packet_length(self):
        camera = make_camera()
        raw = (ALERT_XML.replace("<eventType>{etype}</eventType>", "")
               .format(extra="<channelName>%s</channelName>" % ("x" * 5000)))

        with self.assertLogs("pyhik.hikvision", level=logging.DEBUG) as logs:
            camera.process_stream(ET.fromstring(raw), raw)

        ignored = [line for line in logs.output
                   if "carries no event type" in line]
        self.assertEqual(len(ignored), 1)
        self.assertLess(len(ignored[0]),
                        hikvision.UNTYPED_PACKET_LOG_LIMIT + 200)

    def test_process_stream_still_handles_known_event_type(self):
        camera = make_camera()
        camera.process_stream(alert())

        self.assertTrue(camera.fetch_attributes("Motion", 1)[0])
    
    def test_process_stream_handles_namespace_change(self):
        camera = make_camera()
    
        # First alert establishes the Hikvision namespace.
        camera.process_stream(alert())
    
        # Reset the event state so the second alert must be processed
        # successfully for the assertion below to pass.
        camera.process_stream(
            ET.fromstring(
                ALERT_XML.replace(
                    "<eventState>active</eventState>",
                    "<eventState>inactive</eventState>",
                ).format(etype="VMD", extra="")
            )
        )
        self.assertFalse(camera.fetch_attributes("Motion", 1)[0])
    
        # Newer cameras may switch namespace within the same alert stream.
        tree = ET.fromstring(
            ALERT_XML.replace(
                "http://www.hikvision.com/ver20/XMLSchema",
                "http://www.isapi.org/ver20/XMLSchema",
            ).format(etype="VMD", extra="")
        )
        camera.process_stream(tree)
    
        self.assertTrue(camera.fetch_attributes("Motion", 1)[0])
    
# One trigger carrying several accepted notification methods, and a second
# trigger repeating the same event type and channel.
DUPLICATE_TRIGGERS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<EventTriggerList xmlns="http://www.hikvision.com/ver20/XMLSchema" version="2.0">
    <EventTrigger version="2.0">
        <id>1</id>
        <eventType>VMD</eventType>
        <videoInputChannelID>1</videoInputChannelID>
        <EventTriggerNotificationList>
            <EventTriggerNotification>
                <id>1</id>
                <notificationMethod>center</notificationMethod>
            </EventTriggerNotification>
            <EventTriggerNotification>
                <id>2</id>
                <notificationMethod>HTTP</notificationMethod>
            </EventTriggerNotification>
            <EventTriggerNotification>
                <id>3</id>
                <notificationMethod>record</notificationMethod>
            </EventTriggerNotification>
        </EventTriggerNotificationList>
    </EventTrigger>
    <EventTrigger version="2.0">
        <id>2</id>
        <eventType>VMD</eventType>
        <videoInputChannelID>1</videoInputChannelID>
        <EventTriggerNotificationList>
            <EventTriggerNotification>
                <id>1</id>
                <notificationMethod>HTTP</notificationMethod>
            </EventTriggerNotification>
        </EventTriggerNotificationList>
    </EventTrigger>
</EventTriggerList>"""


class DuplicateChannelsTestCase(unittest.TestCase):
    """Duplicate (event, channel) pairs made Home Assistant reject the whole
    platform with "does not generate unique IDs"."""

    @patch("pyhik.hikvision.requests.Session")
    @patch("pyhik.hikvision.HikCamera.get_device_info")
    def test_get_event_triggers_deduplicates_channels(
            self, mock_info, mock_session):
        mock_info.return_value = {
            "deviceName": "Test", "deviceID": "12345678901"}
        response = MagicMock()
        response.status_code = requests.codes.ok
        response.text = DUPLICATE_TRIGGERS_XML
        mock_session.return_value.get.return_value = response

        camera = HikCamera(host="localhost")
        events = camera.get_event_triggers(
            notification_methods=VALID_NOTIFICATION_METHODS)

        self.assertEqual(events["VMD"], [1])

    def test_initialize_deduplicates_sensor_map_collisions(self):
        camera = make_camera({
            "tamperdetection": [1],
            "shelteralarm": [1, 2],
            "defocus": [1],
            "VMD": [1],
        })

        tamper_channels = [
            entry[1] for entry in camera.event_states["Tamper Detection"]]
        self.assertEqual(sorted(tamper_channels), [1, 2])
        self.assertEqual(len(camera.event_states["Motion"]), 1)


def killed_after(retries):
    """A kill event that answers 'not yet' to the backoff waits of the first
    `retries` attempts and stops the loop on the next one, so a test can run a
    fixed number of reconnects without waiting out the real backoff."""
    kill_event = MagicMock()
    kill_event.is_set.return_value = False
    kill_event.wait.side_effect = [False] * (2 * retries) + [True]
    return kill_event


def stream_response(blocks=(), at_end=None):
    """A 200 for the event stream whose reads return `blocks`, then b''.

    at_end, if given, is called at every read that finds the stream ended:
    once per connection the response is used for.
    """
    pending = list(reversed(blocks))

    def read1(amt=None, decode_content=None):
        if pending:
            return pending.pop()
        if at_end is not None:
            at_end()
        return b''

    response = MagicMock(status_code=requests.codes.ok)
    response.raw.read1.side_effect = read1
    return response



class UpdateCallbackTestCase(unittest.TestCase):
    def test_removed_callback_stops_receiving_events(self):
        """A consumer that drops an object has to be able to drop its
        callback with it, or the next event calls into the dead one."""
        camera = make_camera()
        seen = []
        camera.add_update_callback(seen.append, 'sensor')

        camera.remove_update_callback(seen.append, 'sensor')
        camera._do_update_callback('sensor')

        self.assertEqual(seen, [])

    def test_removing_leaves_the_other_callbacks_alone(self):
        camera = make_camera()
        kept = []
        dropped = []
        camera.add_update_callback(kept.append, 'sensor')
        camera.add_update_callback(dropped.append, 'sensor')

        camera.remove_update_callback(dropped.append, 'sensor')
        camera._do_update_callback('sensor')

        self.assertEqual(kept, ['sensor'])
        self.assertEqual(dropped, [])

    def test_removing_one_that_was_never_added_is_quiet(self):
        camera = make_camera()
        camera.remove_update_callback(print, 'sensor')

    def test_removing_during_a_broadcast_does_not_skip_a_callback(self):
        """The broadcast runs on the stream thread. If a callback removes
        itself, iterating the live list walks past its neighbour."""
        camera = make_camera()
        seen = []

        def unsubscribe(msg):
            camera.remove_update_callback(unsubscribe, 'sensor')

        camera.add_update_callback(unsubscribe, 'sensor')
        camera.add_update_callback(seen.append, 'sensor')

        camera._do_update_callback('sensor')

        self.assertEqual(seen, ['sensor'])

class StreamReliabilityTestCase(unittest.TestCase):
    def test_read_timeout_does_not_kill_the_thread(self):
        """A read timeout is how a silently dropped connection surfaces. If it
        escapes the loop the thread dies and events stop for good."""
        camera = make_camera()
        camera.hik_request_stream = MagicMock()
        camera.hik_request_stream.get.side_effect = \
            requests.exceptions.ReadTimeout("read timed out")

        camera.alert_stream(threading.Event(), killed_after(1))

        self.assertEqual(camera.hik_request_stream.get.call_count, 2)

    def test_alternate_stream_url_has_a_timeout(self):
        """Without a timeout the fallback request can block the thread
        forever on a device that accepts the connection and never answers."""
        camera = make_camera()
        camera.hik_request_stream = MagicMock()
        camera.hik_request_stream.get.return_value = MagicMock(
            status_code=requests.codes.not_found)

        camera.alert_stream(threading.Event(), killed_after(0))

        alternate_call = camera.hik_request_stream.get.call_args_list[1]
        self.assertIn("timeout", alternate_call.kwargs)

    def test_disconnect_does_not_wait_out_the_backoff(self):
        """disconnect() joins this thread with no timeout, so a backoff that
        ignores the kill event is a wait its caller cannot escape. A host
        shutting down while the camera is unreachable would block on it."""
        camera = make_camera()
        camera.hik_request_stream = MagicMock()
        failing = threading.Event()

        def unreachable(*args, **kwargs):
            failing.set()
            raise requests.exceptions.ConnectionError("no route to host")

        camera.hik_request_stream.get.side_effect = unreachable

        camera.start_stream()
        self.assertTrue(failing.wait(5))
        started = time.monotonic()
        camera.disconnect()

        # The backoff it was sitting in is 5s, and grows with every failure.
        self.assertLess(time.monotonic() - started, 4)

    def test_stream_ended_by_device_leaves_one_watchdog_timer(self):
        """Some NVRs end the response normally and the loop reconnects at
        once. Each connection starts the watchdog; a timer left behind by the
        previous one would reset the stream 300s later (#149)."""
        camera = make_camera()
        camera.hik_request_stream = MagicMock()
        kill_event = threading.Event()
        connections = []

        def ended():
            connections.append(1)
            if len(connections) == 2:
                kill_event.set()

        camera.hik_request_stream.get.return_value = stream_response(
            at_end=ended)

        timers = []

        def new_timer(*args, **kwargs):
            timers.append(MagicMock())
            return timers[-1]

        with patch("pyhik.watchdog.Timer", side_effect=new_timer):
            camera.alert_stream(threading.Event(), kill_event)

        self.assertEqual(len(timers), 2)
        for timer in timers:
            timer.cancel.assert_called()

    def test_a_killed_stream_does_not_reconnect(self):
        """The kill event can arrive while the thread is between attempts.
        Reconnecting then leaves a thread nobody is going to join again."""
        camera = make_camera()
        camera.hik_request_stream = MagicMock()
        kill_event = threading.Event()
        kill_event.set()

        camera.alert_stream(threading.Event(), kill_event)

        camera.hik_request_stream.get.assert_not_called()


class StreamCredentialsTestCase(unittest.TestCase):
    """A device that rejects the credentials is not asked again and again."""

    @staticmethod
    def refused():
        return MagicMock(status_code=requests.codes.unauthorized)

    def test_two_refusals_in_a_row_slow_the_stream_down(self):
        camera = make_camera()
        camera.hik_request_stream = MagicMock()
        camera.hik_request_stream.get.return_value = self.refused()
        callback = MagicMock()
        camera.add_update_callback(callback, "sensor")
        kill_event = MagicMock()
        kill_event.is_set.return_value = False
        kill_event.wait.side_effect = [False] * 3 + [True]

        camera.alert_stream(threading.Event(), kill_event)

        self.assertEqual(camera.hik_request_stream.get.call_count, 2)
        self.assertTrue(camera.stream_auth_failed)
        self.assertFalse(camera.stream_connected)
        # Told once, even though the stream was never connected.
        callback.assert_called_once_with("sensor")
        # The usual short wait after each refusal, then the backoff: the long
        # one after the second refusal.
        self.assertEqual(
            [c.args for c in kill_event.wait.call_args_list],
            [(5,), (5,), (5,), (STREAM_AUTH_RETRY_INTERVAL,)],
        )

    def test_the_stream_is_not_given_up(self):
        """A locked account opens again by itself, and a password that is put
        back works again, so the thread keeps trying, slowly."""
        camera = make_camera()
        camera.hik_request_stream = MagicMock()
        camera.hik_request_stream.get.return_value = self.refused()
        callback = MagicMock()
        camera.add_update_callback(callback, "sensor")
        kill_event = MagicMock()
        kill_event.is_set.return_value = False
        # two waits after each refusal: the short one, then the backoff
        kill_event.wait.side_effect = [False] * 7 + [True]

        camera.alert_stream(threading.Event(), kill_event)

        self.assertEqual(camera.hik_request_stream.get.call_count, 4)
        self.assertEqual(
            [c.args for c in kill_event.wait.call_args_list],
            [(5,), (5,)] + [(5,), (STREAM_AUTH_RETRY_INTERVAL,)] * 3,
        )
        self.assertTrue(camera.stream_auth_failed)
        # Told when it began, not at every attempt.
        callback.assert_called_once_with("sensor")

    def test_the_flag_is_cleared_when_the_stream_connects_again(self):
        camera = make_camera()
        camera.hik_request_stream = MagicMock()
        connected = stream_response()
        camera.hik_request_stream.get.side_effect = [
            self.refused(), self.refused(), connected,
            requests.exceptions.ConnectionError("no route to host")]
        seen = []
        camera.add_update_callback(
            lambda msg: seen.append(
                (camera.stream_auth_failed, camera.stream_connected)), "sensor")
        kill_event = MagicMock()
        kill_event.is_set.return_value = False
        kill_event.wait.side_effect = [False, False, False, False, True]

        camera.alert_stream(threading.Event(), kill_event)

        # refused (flag set), connected (flag cleared before the call), down again
        self.assertEqual(seen[0], (True, False))
        self.assertEqual(seen[1], (False, True))
        self.assertFalse(camera.stream_auth_failed)

    def test_one_refusal_is_retried_at_the_usual_pace(self):
        """A device can answer 401 once for other reasons, such as a reboot."""
        camera = make_camera()
        camera.hik_request_stream = MagicMock()
        camera.hik_request_stream.get.return_value = self.refused()
        kill_event = killed_after(0)

        camera.alert_stream(threading.Event(), kill_event)

        self.assertEqual(camera.hik_request_stream.get.call_count, 1)
        self.assertFalse(camera.stream_auth_failed)
        kill_event.wait.assert_called_with(5)

    def test_a_connection_in_between_starts_the_count_again(self):
        camera = make_camera()
        camera.hik_request_stream = MagicMock()
        connected = stream_response()
        camera.hik_request_stream.get.side_effect = [
            self.refused(), connected, self.refused(),
            requests.exceptions.ConnectionError("no route to host")]

        camera.alert_stream(threading.Event(), killed_after(2))

        self.assertFalse(camera.stream_auth_failed)

    def test_a_connected_stream_that_is_refused_is_reported_as_down(self):
        """A password changed on the device ends a stream that worked."""
        camera = make_camera()
        camera._set_stream_connected(True)
        camera.hik_request_stream = MagicMock()
        camera.hik_request_stream.get.return_value = self.refused()
        callback = MagicMock()
        camera.add_update_callback(callback, "sensor")

        camera.alert_stream(threading.Event(), killed_after(1))

        self.assertTrue(camera.stream_auth_failed)
        self.assertFalse(camera.stream_connected)
        # Once for the first refusal ending the connection, once for the second
        # one, which is when the flag is set.
        self.assertEqual(callback.call_count, 2)

    def test_a_refusal_gets_the_same_cleanup_as_any_failure(self):
        """An event still active when the refusals begin is ended, and the
        stream session is reset between attempts."""
        camera = make_camera()
        camera.hik_request_stream = MagicMock()
        camera.hik_request_stream.get.return_value = self.refused()
        long_ago = datetime.datetime.now() - datetime.timedelta(minutes=1)
        camera.update_attributes("Motion", 1, [True, 1, 0, long_ago, None])
        self.assertTrue(camera.fetch_attributes("Motion", 1)[0])
        camera.watchdog = MagicMock()
        kill_event = MagicMock()
        kill_event.is_set.return_value = False
        kill_event.wait.side_effect = [False] * 3 + [True]

        camera.alert_stream(threading.Event(), kill_event)

        self.assertTrue(camera.stream_auth_failed)
        self.assertFalse(camera.fetch_attributes("Motion", 1)[0])
        # Once after each refusal, and once when the thread stops.
        self.assertEqual(camera.hik_request_stream.close.call_count, 3)
        camera.watchdog.stop.assert_called()

    def test_another_failure_clears_the_flag(self):
        """Once the password is fixed, a device that is then offline is not
        reported as refusing the credentials."""
        camera = make_camera()
        camera.hik_request_stream = MagicMock()
        camera.hik_request_stream.get.side_effect = [
            self.refused(), self.refused(),
            requests.exceptions.ConnectTimeout("timed out"),
            MagicMock(status_code=503)]
        seen = []
        camera.add_update_callback(
            lambda msg: seen.append(camera.stream_auth_failed), "sensor")
        kill_event = MagicMock()
        kill_event.is_set.return_value = False
        kill_event.wait.side_effect = [False] * 7 + [True]

        camera.alert_stream(threading.Event(), kill_event)

        self.assertFalse(camera.stream_auth_failed)
        # Told when it was set, and when it was cleared; not again after that.
        self.assertEqual(seen, [True, False])
        # Back at the usual pace once cleared.
        self.assertEqual(
            [c.args for c in kill_event.wait.call_args_list[4:]],
            [(5,), (15,), (5,), (20,)],
        )

    def test_a_refusal_after_another_failure_sets_it_again(self):
        """The refusals are counted until the stream connects: a failure in
        between does not bring back attempts at the usual pace."""
        camera = make_camera()
        camera.hik_request_stream = MagicMock()
        camera.hik_request_stream.get.side_effect = [
            self.refused(), self.refused(),
            requests.exceptions.ConnectTimeout("timed out"), self.refused()]
        kill_event = MagicMock()
        kill_event.is_set.return_value = False
        kill_event.wait.side_effect = [False] * 7 + [True]

        camera.alert_stream(threading.Event(), kill_event)

        self.assertTrue(camera.stream_auth_failed)
        kill_event.wait.assert_called_with(STREAM_AUTH_RETRY_INTERVAL)

    def test_the_404_is_closed_before_the_alternate_url(self):
        """A streamed response holds its pooled connection until it is
        closed."""
        camera = make_camera()
        camera.hik_request_stream = MagicMock()
        not_found = MagicMock(status_code=requests.codes.not_found)
        connected = stream_response()
        camera.hik_request_stream.get.side_effect = [
            not_found, connected,
            requests.exceptions.ConnectionError("no route to host")]

        camera.alert_stream(threading.Event(), killed_after(0))

        not_found.close.assert_called_once()
        self.assertTrue(
            camera.hik_request_stream.get.call_args_list[1].args[0].endswith(
                "/Event/notification/alertStream"))

    def test_other_failures_never_set_the_flag(self):
        camera = make_camera()
        camera.hik_request_stream = MagicMock()
        camera.hik_request_stream.get.return_value = MagicMock(status_code=503)

        camera.alert_stream(threading.Event(), killed_after(3))

        self.assertEqual(camera.hik_request_stream.get.call_count, 4)
        self.assertFalse(camera.stream_auth_failed)


class _StreamRunner:
    """Runs the event stream loop over a list of answers from the device."""

    @staticmethod
    def refused(body=b""):
        response = MagicMock(status_code=requests.codes.unauthorized)
        response.raw.read.return_value = body
        return response

    @staticmethod
    def connected():
        return stream_response()

    @staticmethod
    def waits(kill_event):
        return [c.args[0] for c in kill_event.wait.call_args_list]

    def run_stream(self, responses, now=0.0, reset_event=None):
        """Run the stream loop over `responses`, then stop it.

        `now` is what time.monotonic() returns, or a list of what it returns
        when a stream opens, when it closes without an event, and at each
        failure."""
        camera = make_camera()
        camera.hik_request_stream = MagicMock()
        camera.hik_request_stream.get.side_effect = responses
        # Stops once every response was used, after the waits that follow it.
        kill_event = MagicMock()
        kill_event.wait.return_value = False
        kill_event.is_set.side_effect = lambda: (
            camera.hik_request_stream.get.call_count >= len(responses))
        with patch("pyhik.hikvision.time") as clock:
            if isinstance(now, list):
                clock.monotonic.side_effect = now
            else:
                clock.monotonic.return_value = now
            camera.alert_stream(reset_event or threading.Event(), kill_event)
        return camera, kill_event


class StreamRefusalAfterADropTestCase(_StreamRunner, unittest.TestCase):
    """A device that has just rebooted can refuse logins for a while (#174).
    That is not taken for refused credentials, so the stream comes back as
    soon as the device takes them again."""

    def test_refusals_soon_after_a_drop_keep_the_usual_pace(self):
        camera, kill_event = self.run_stream([
            self.connected(),
            requests.exceptions.ConnectionError("connection refused"),
            self.refused(), self.refused(), self.refused()])

        self.assertFalse(camera.stream_auth_failed)
        self.assertNotIn(STREAM_AUTH_RETRY_INTERVAL, self.waits(kill_event))
        # After the pause for the empty stream, two waits for each failure. The
        # second is the usual backoff, which grows with each failure.
        self.assertEqual(self.waits(kill_event)[2::2], [5, 10, 15, 20])

    def test_the_stream_comes_back_once_the_device_takes_the_credentials(self):
        camera, kill_event = self.run_stream([
            self.connected(),
            requests.exceptions.ReadTimeout("read timed out"),
            self.refused(), self.refused(), self.refused(),
            self.connected()])

        self.assertFalse(camera.stream_auth_failed)
        self.assertEqual(camera.hik_request_stream.get.call_count, 6)
        # Without a long wait in between, and never reported as refused.
        self.assertNotIn(STREAM_AUTH_RETRY_INTERVAL, self.waits(kill_event))

    def test_refusals_count_again_once_the_grace_is_over(self):
        """A password changed while the device was down is still noticed."""
        camera, kill_event = self.run_stream(
            [self.connected(),
             requests.exceptions.ConnectionError("connection refused"),
             self.refused(), self.refused(), self.refused()],
            # The first two are the stream's own: opened, and closed.
            now=[0.0, 0.0, 0.0, STREAM_AUTH_GRACE - 1, STREAM_AUTH_GRACE + 1,
                 STREAM_AUTH_GRACE + 30])

        self.assertTrue(camera.stream_auth_failed)
        self.assertEqual(self.waits(kill_event)[-1], STREAM_AUTH_RETRY_INTERVAL)

    def test_no_grace_when_refusals_came_before_the_drop(self):
        """The credentials were already being refused: the drop does not
        bring back attempts at the usual pace (#158)."""
        camera, kill_event = self.run_stream([
            self.refused(),
            requests.exceptions.ConnectionError("connection refused"),
            self.refused()])

        self.assertTrue(camera.stream_auth_failed)
        self.assertEqual(self.waits(kill_event)[-1], STREAM_AUTH_RETRY_INTERVAL)

    def test_a_watchdog_reset_starts_no_grace(self):
        """A reset of a quiet stream says nothing about the device."""
        reset_event = threading.Event()
        reset_event.set()
        camera, kill_event = self.run_stream(
            [requests.exceptions.ReadTimeout("read timed out"),
             self.refused(), self.refused()],
            reset_event=reset_event)

        self.assertTrue(camera.stream_auth_failed)
        self.assertEqual(self.waits(kill_event)[-1], STREAM_AUTH_RETRY_INTERVAL)


class EmptyStreamTestCase(unittest.TestCase):
    """Some devices, door stations mostly, have no working event stream: they
    answer 200 with 40 bytes and close it, every time. They are not asked again
    hundreds of times a second."""

    EMPTY = b'<?xml version="1.0" encoding="UTF-8"?>\r\n'
    XML_EVENT = (
        b'<EventNotificationAlert xmlns="%s">\r\n<channelID>1</channelID>\r\n'
        b'<eventType>%%s</eventType>\r\n<eventState>active</eventState>\r\n'
        b'</EventNotificationAlert>\r\n' % XML_NAMESPACE.encode())
    JSON_EVENT = (b'{\r\n"eventType": "VMD",\r\n"channelID": 1,\r\n'
                  b'"eventState": "active"\r\n}\r\n')

    def run_stream(self, *streams, camera=None, stop_in_pause=False):
        """Run the stream loop over (body, seconds open) streams, one after the
        other, and stop it when the last one is used. Returns the camera and
        the waits. The clock only moves with the streams and the waits.
        """
        camera = camera or make_camera()
        clock = [0.0]
        waits = []
        answers = []
        for body, seconds in streams:
            answers.append(self._stream(body, seconds, clock))
        camera.hik_request_stream = MagicMock()
        # A finite list: a request too many ends the test with an error.
        camera.hik_request_stream.get.side_effect = answers

        def wait(seconds):
            waits.append(seconds)
            clock[0] += seconds
            return stop_in_pause

        kill_event = MagicMock()
        kill_event.wait.side_effect = wait
        kill_event.is_set.side_effect = lambda: (
            camera.hik_request_stream.get.call_count >= len(answers)
            and not answers[-1].unread)
        with patch("pyhik.hikvision.time") as fake_time:
            fake_time.monotonic.side_effect = lambda: clock[0]
            camera.alert_stream(threading.Event(), kill_event)
        return camera, waits

    @staticmethod
    def _stream(body, seconds, clock):
        response = MagicMock(status_code=requests.codes.ok, unread=[body])

        def read1(*args, **kwargs):
            if response.unread:
                return response.unread.pop()
            clock[0] += seconds
            return b""

        def iter_lines():
            yield from response.unread.pop().splitlines()
            clock[0] += seconds

        response.iter_lines = iter_lines
        response.raw.read1.side_effect = read1
        return response

    def test_a_stream_closed_at_once_is_not_opened_again_at_once(self):
        camera = make_camera()
        states = []
        camera.add_update_callback(
            lambda msg: states.append(camera.stream_connected), "sensor")
        # The last stream stops the loop, before its own pause.
        _, waits = self.run_stream(*[(self.EMPTY, 0.1)] * 4, camera=camera)

        self.assertEqual(waits, [STREAM_EMPTY_PAUSE] * 3)
        # Connected once, and never reported down until the loop was stopped.
        self.assertEqual(states, [True, False])

    def test_a_stream_that_gave_an_event_is_opened_again_at_once(self):
        for name, event in (("motion", self.XML_EVENT % b"VMD"),
                            ("keep-alive", self.XML_EVENT % b"videoloss"),
                            ("unknown type", self.XML_EVENT % b"storageDetection"),
                            ("JSON", self.JSON_EVENT)):
            with self.subTest(name):
                camera, waits = self.run_stream(*[(event, 0.1)] * 3)
                self.assertEqual(waits, [])
                self.assertEqual(camera.hik_request_stream.get.call_count, 3)

    def test_a_quiet_stream_closed_after_a_while_is_opened_again_at_once(self):
        """Some recorders and proxies close an idle stream on a timer."""
        _, waits = self.run_stream(*[(b"\r\n", STREAM_EMPTY_PAUSE + 1)] * 3)

        self.assertEqual(waits, [])

    def test_an_event_does_not_count_for_the_next_stream(self):
        _, waits = self.run_stream(
            (self.XML_EVENT % b"VMD", 0.1), (self.EMPTY, 0.1), (self.EMPTY, 0.1))

        self.assertEqual(waits, [STREAM_EMPTY_PAUSE])

    def test_the_pause_ends_when_the_stream_is_stopped(self):
        camera, waits = self.run_stream(
            *[(self.EMPTY, 0.1)] * 3, stop_in_pause=True)

        self.assertEqual(waits, [STREAM_EMPTY_PAUSE])
        self.assertEqual(camera.hik_request_stream.get.call_count, 1)
        self.assertFalse(camera.stream_connected)

    def test_a_sensor_does_not_stay_on_while_no_events_come(self):
        camera = make_camera()
        camera.event_states["Motion"][0][0] = True
        camera.event_states["Motion"][0][3] = (
            datetime.datetime.now() - datetime.timedelta(seconds=60))

        self.run_stream(*[(self.EMPTY, 0.1)] * 2, camera=camera)

        self.assertFalse(camera.event_states["Motion"][0][0])


class SilentStreamTestCase(unittest.TestCase):
    """A device that loses power leaves the stream open, but silent."""

    MOTION = ALERT_XML.format(etype="VMD", extra="")
    MOTION_ENDED = MOTION.replace(">active<", ">inactive<")
    HEARTBEAT = ALERT_XML.format(etype="videoloss", extra="").replace(
        ">active<", ">inactive<")

    def setUp(self):
        self.camera = make_camera({"VMD": [1]})
        self.camera.hik_request_stream = MagicMock()
        self.camera._silence_timer.time = 0.2
        self.addCleanup(self.camera._silence_timer.stop)
        self.cleared = threading.Event()
        self.updates = []
        self.camera.add_update_callback(
            self.updated, "{}.Motion.1".format(self.camera.get_id))

    def motion(self):
        return self.camera.fetch_attributes("Motion", 1)[0]

    def updated(self, _):
        self.updates.append((self.motion(), self.camera.stream_connected))
        if self.updates[-1] == (False, True) and (True, True) in self.updates:
            self.cleared.set()

    def run_silent(self, events, silence):
        """Send the events, then nothing until `silence` returns."""
        kill_event = threading.Event()

        def silent():
            # As if the last events came more than 5 seconds ago.
            for state in self.camera.event_states["Motion"]:
                state[3] -= datetime.timedelta(seconds=6)
            silence()
            kill_event.set()

        self.camera.hik_request_stream.get.return_value = stream_response(
            [event.encode() + b"\r\n" for event in events], at_end=silent)
        self.camera.alert_stream(threading.Event(), kill_event)

    def test_motion_is_cleared_while_the_stream_is_silent(self):
        seen = []
        self.run_silent([self.HEARTBEAT, self.MOTION],
                        lambda: seen.append(self.cleared.wait(5)))

        # Cleared before the read ended, and the stream still counts as up.
        self.assertEqual(seen, [True])
        self.assertEqual([u for u in self.updates if u[1]],
                         [(False, True), (True, True), (False, True)])

    def test_without_heartbeats_silence_is_normal(self):
        """Such a device may post an event only when it starts and ends."""
        seen = []
        self.run_silent([self.MOTION],
                        lambda: seen.append(self.cleared.wait(0.6)))

        self.assertEqual(seen, [False])
        self.assertTrue(self.motion())

    def test_an_event_starts_the_wait_again(self):
        timer = self.camera._silence_timer = MagicMock()
        self.run_silent([self.HEARTBEAT, self.MOTION, self.MOTION, self.HEARTBEAT],
                        lambda: None)

        self.assertEqual(timer.pet.call_count, 3)

    def test_nothing_to_clear_leaves_no_timer(self):
        timer = self.camera._silence_timer = MagicMock()
        self.run_silent([self.HEARTBEAT, self.MOTION, self.MOTION_ENDED],
                        lambda: timer.stop.assert_called())

        self.assertEqual(timer.pet.call_count, 1)
        self.assertEqual(timer.mock_calls[-1], call.stop())

    def test_the_end_of_the_stream_stops_the_timer(self):
        self.camera._silence_timer.time = 60
        self.run_silent([self.HEARTBEAT, self.MOTION], lambda: None)

        self.assertIsNone(self.camera._silence_timer._timer)

    def test_a_callback_may_disconnect_when_the_timer_clears(self):
        """The states lock must not be held then: disconnect() waits for the
        stream thread, which may be waiting for the lock."""
        free = []

        def callback(_):
            if self.cleared.is_set() and not free:
                free.append(self.camera._states_lock.acquire(timeout=1))
                self.camera._states_lock.release()

        self.camera.add_update_callback(
            callback, "{}.Motion.1".format(self.camera.get_id))
        self.run_silent([self.HEARTBEAT, self.MOTION],
                        lambda: (self.cleared.wait(5), time.sleep(0.1)))

        self.assertEqual(free, [True])


class StreamLockoutTestCase(_StreamRunner, unittest.TestCase):
    """A Hikvision device that has locked the user out says so in its 401,
    and for how long. The stream waits that out."""

    LOCKED = (b'<?xml version="1.0" encoding="UTF-8"?>\n'
              b'<userCheck>\n<statusValue>401</statusValue>\n'
              b'<statusString>Unauthorized</statusString>\n'
              b'<lockStatus>lock</lockStatus>\n<unlockTime>%d</unlockTime>\n'
              b'<retryLoginTime>0</retryLoginTime>\n</userCheck>\n')

    def test_waits_until_the_lock_ends(self):
        with self.assertLogs("pyhik.hikvision", level=logging.WARNING) as logs:
            camera, kill_event = self.run_stream([
                self.refused(self.LOCKED % 600), self.refused(self.LOCKED % 120)])

        self.assertEqual(self.waits(kill_event), [5, 600, 5, 120])
        self.assertTrue(any("locked out" in line for line in logs.output))
        # A lockout is not proof that the credentials are wrong.
        self.assertFalse(camera.stream_auth_failed)

    def test_a_lock_of_unknown_length_waits_the_long_interval(self):
        _, kill_event = self.run_stream([
            self.refused(b"<userCheck><lockStatus>lock</lockStatus></userCheck>")])

        self.assertEqual(self.waits(kill_event), [5, STREAM_AUTH_RETRY_INTERVAL])

    def test_a_long_lock_waits_no_longer_than_the_long_interval(self):
        _, kill_event = self.run_stream([self.refused(self.LOCKED % 86400)])

        self.assertEqual(self.waits(kill_event), [5, STREAM_AUTH_RETRY_INTERVAL])

    def test_an_unlocked_user_check_is_an_ordinary_refusal(self):
        unlocked = (b"<userCheck><lockStatus>unlock</lockStatus>"
                    b"<unlockTime>0</unlockTime><retryLoginTime>4</retryLoginTime>"
                    b"</userCheck>")
        camera, kill_event = self.run_stream([
            self.refused(unlocked), self.refused(unlocked)])

        self.assertTrue(camera.stream_auth_failed)
        self.assertEqual(self.waits(kill_event)[-1], STREAM_AUTH_RETRY_INTERVAL)


class StreamConnectedTestCase(unittest.TestCase):
    def test_state_changes_notify_every_callback_once(self):
        camera = make_camera({"VMD": [1], "tamperdetection": [1]})
        motion_callback = MagicMock()
        tamper_callback = MagicMock()
        camera.add_update_callback(motion_callback, "id.Motion.1")
        camera.add_update_callback(tamper_callback, "id.Tamper Detection.1")

        self.assertFalse(camera.stream_connected)

        camera._set_stream_connected(True)
        self.assertTrue(camera.stream_connected)
        motion_callback.assert_called_once_with("id.Motion.1")
        tamper_callback.assert_called_once_with("id.Tamper Detection.1")

        # Setting the same state again notifies nobody.
        camera._set_stream_connected(True)
        motion_callback.assert_called_once_with("id.Motion.1")

        camera._set_stream_connected(False)
        self.assertFalse(camera.stream_connected)
        self.assertEqual(motion_callback.call_count, 2)
        
        
class DetectionTargetTestCase(unittest.TestCase):
    def test_top_level_target_type(self):
        camera = make_camera()
        camera.process_stream(
            alert(extra="<targetType>human</targetType>"))

        attributes = camera.fetch_attributes("Motion", 1)
        self.assertTrue(attributes[0])
        self.assertEqual(attributes[4], "human")

    def test_nested_detection_target(self):
        camera = make_camera()
        camera.process_stream(alert(
            extra="<DetectionRegionList><DetectionRegionEntry>"
                  "<detectionTarget>vehicle</detectionTarget>"
                  "</DetectionRegionEntry></DetectionRegionList>"))

        self.assertEqual(camera.fetch_attributes("Motion", 1)[4], "vehicle")

    def test_alert_without_a_target(self):
        camera = make_camera()
        camera.process_stream(alert())

        self.assertIsNone(camera.fetch_attributes("Motion", 1)[4])

    def test_stale_update_keeps_the_last_target(self):
        camera = make_camera()
        camera.process_stream(
            alert(extra="<targetType>human</targetType>"))
        # Pretend the last update was long enough ago to go stale.
        camera.event_states["Motion"][0][3] -= datetime.timedelta(seconds=30)
        camera.update_stale()

        attributes = camera.fetch_attributes("Motion", 1)
        self.assertFalse(attributes[0])
        self.assertEqual(attributes[4], "human")
        
        
INPUT_PROXY_CHANNELS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<InputProxyChannelList version="1.0" xmlns="http://www.hikvision.com/ver20/XMLSchema">
    <InputProxyChannel>
        <id>1</id>
        <name>Front Door</name>
    </InputProxyChannel>
    <InputProxyChannel>
        <id>2</id>
        <name>Driveway</name>
    </InputProxyChannel>
</InputProxyChannelList>"""


class VideoChannelsVerifySslTestCase(unittest.TestCase):
    """Certificate verification in get_video_channels().

    An NVR ships with a self-signed certificate, so a caller has to be able
    to use HTTPS without verifying it, as HikCamera(verify_ssl=False) allows.
    """

    def _fetch(self, **kwargs):
        """Call get_video_channels() against a session that answers 200."""
        with patch('pyhik.hikvision.requests.Session') as session_class:
            session = session_class.return_value
            session.get.return_value = MagicMock(
                status_code=requests.codes.ok, text=INPUT_PROXY_CHANNELS_XML)
            channels = get_video_channels(
                '192.168.1.10', 443, 'admin', 'password', **kwargs)
        return session, channels

    def test_http_does_not_verify(self):
        session, channels = self._fetch()

        self.assertIs(session.verify, False)
        self.assertTrue(
            session.get.call_args[0][0].startswith('http://192.168.1.10:443/'))
        self.assertEqual([channel.id for channel in channels], [1, 2])

    def test_https_verifies_by_default(self):
        """Callers that only pass ssl keep the behaviour they had."""
        session, channels = self._fetch(ssl=True)

        self.assertIs(session.verify, True)
        self.assertTrue(
            session.get.call_args[0][0].startswith('https://192.168.1.10:443/'))
        self.assertEqual([channel.id for channel in channels], [1, 2])

    def test_https_without_verification(self):
        session, channels = self._fetch(ssl=True, verify_ssl=False)

        self.assertIs(session.verify, False)
        self.assertTrue(
            session.get.call_args[0][0].startswith('https://192.168.1.10:443/'))
        self.assertEqual(
            [channel.name for channel in channels], ['Front Door', 'Driveway'])

    def test_https_with_explicit_verification(self):
        session, _ = self._fetch(ssl=True, verify_ssl=True)

        self.assertIs(session.verify, True)


class DownloadRecordingTestCase(unittest.TestCase):
    """Tests for the download_recording method."""

    @patch("pyhik.hikvision.requests.Session")
    @patch("pyhik.hikvision.HikCamera.get_device_info")
    @patch("pyhik.hikvision.HikCamera.get_event_triggers")
    def test_download_to_stream(self, mock_triggers, mock_info, mock_session):
        """Test downloading a recording to a file-like object."""
        mock_info.return_value = {"deviceName": "Test", "deviceID": "12345678901"}
        mock_triggers.return_value = {}
        session = mock_session.return_value
        session.get.return_value = MagicMock(status_code=requests.codes.not_found)

        # Mock the POST response for download
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.raise_for_status = MagicMock()
        mock_response.iter_content.return_value = [b'chunk1', b'chunk2', b'chunk3']
        session.post.return_value = mock_response

        camera = HikCamera(host="localhost")
        output = io.BytesIO()
        playback_uri = "rtsp://10.0.0.1/Streaming/tracks/101?starttime=20240101"

        total = camera.download_recording(playback_uri, output)

        self.assertEqual(output.getvalue(), b'chunk1chunk2chunk3')
        self.assertEqual(total, 18)
        mock_response.raise_for_status.assert_called_once()

        # Verify the POST was called with correct URL and XML payload
        post_call = session.post.call_args
        self.assertIn('/ISAPI/ContentMgmt/download', post_call[0][0])
        self.assertIn('<playbackURI>', post_call[1].get('data', post_call[0][1] if len(post_call[0]) > 1 else ''))
        self.assertIn(playback_uri, post_call[1].get('data', ''))
        self.assertTrue(post_call[1].get('stream', False))

    @patch("pyhik.hikvision.requests.Session")
    @patch("pyhik.hikvision.HikCamera.get_device_info")
    @patch("pyhik.hikvision.HikCamera.get_event_triggers")
    def test_download_iterator_mode(self, mock_triggers, mock_info, mock_session):
        """Test downloading a recording as an iterator."""
        mock_info.return_value = {"deviceName": "Test", "deviceID": "12345678901"}
        mock_triggers.return_value = {}
        session = mock_session.return_value
        session.get.return_value = MagicMock(status_code=requests.codes.not_found)

        chunks = [b'data1', b'data2']
        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        mock_response.iter_content.return_value = iter(chunks)
        session.post.return_value = mock_response

        camera = HikCamera(host="localhost")
        playback_uri = "rtsp://10.0.0.1/Streaming/tracks/101"

        result = camera.download_recording(playback_uri)

        # Result should be an iterator
        collected = list(result)
        self.assertEqual(collected, chunks)
        mock_response.iter_content.assert_called_once_with(chunk_size=65536)

    @patch("pyhik.hikvision.requests.Session")
    @patch("pyhik.hikvision.HikCamera.get_device_info")
    @patch("pyhik.hikvision.HikCamera.get_event_triggers")
    def test_download_xml_payload(self, mock_triggers, mock_info, mock_session):
        """Test that the XML payload is correctly constructed."""
        mock_info.return_value = {"deviceName": "Test", "deviceID": "12345678901"}
        mock_triggers.return_value = {}
        session = mock_session.return_value
        session.get.return_value = MagicMock(status_code=requests.codes.not_found)

        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        mock_response.iter_content.return_value = []
        session.post.return_value = mock_response

        camera = HikCamera(host="localhost")
        playback_uri = "rtsp://10.0.0.1/tracks/101?starttime=20240101T000000Z"

        camera.download_recording(playback_uri, io.BytesIO())

        post_call = session.post.call_args
        xml_data = post_call[1].get('data', '')
        self.assertIn('<?xml version="1.0" encoding="utf-8"?>', xml_data)
        self.assertIn('<downloadRequest>', xml_data)
        self.assertIn('<playbackURI>%s</playbackURI>' % playback_uri, xml_data)
        self.assertIn('</downloadRequest>', xml_data)

        # Verify headers
        headers = post_call[1].get('headers', {})
        self.assertEqual(headers.get('Content-Type'), 'application/xml')

        # Verify timeout
        timeout = post_call[1].get('timeout')
        self.assertEqual(timeout, (CONNECT_TIMEOUT, DOWNLOAD_TIMEOUT))

    @patch("pyhik.hikvision.requests.Session")
    @patch("pyhik.hikvision.HikCamera.get_device_info")
    @patch("pyhik.hikvision.HikCamera.get_event_triggers")
    def test_download_http_error(self, mock_triggers, mock_info, mock_session):
        """Test that HTTP errors are propagated."""
        mock_info.return_value = {"deviceName": "Test", "deviceID": "12345678901"}
        mock_triggers.return_value = {}
        session = mock_session.return_value
        session.get.return_value = MagicMock(status_code=requests.codes.not_found)

        mock_response = MagicMock()
        mock_response.raise_for_status.side_effect = requests.exceptions.HTTPError(
            "404 Not Found"
        )
        session.post.return_value = mock_response

        camera = HikCamera(host="localhost")

        with self.assertRaises(requests.exceptions.HTTPError):
            camera.download_recording("rtsp://bad/uri", io.BytesIO())

    @patch("pyhik.hikvision.requests.Session")
    @patch("pyhik.hikvision.HikCamera.get_device_info")
    @patch("pyhik.hikvision.HikCamera.get_event_triggers")
    def test_download_custom_chunk_size(self, mock_triggers, mock_info, mock_session):
        """Test that custom chunk_size is respected."""
        mock_info.return_value = {"deviceName": "Test", "deviceID": "12345678901"}
        mock_triggers.return_value = {}
        session = mock_session.return_value
        session.get.return_value = MagicMock(status_code=requests.codes.not_found)

        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        mock_response.iter_content.return_value = iter([])
        session.post.return_value = mock_response

        camera = HikCamera(host="localhost")
        list(camera.download_recording("rtsp://test/uri", chunk_size=1024))

        mock_response.iter_content.assert_called_once_with(chunk_size=1024)
        
        
class MotionDetectionUnsupportedTestCase(unittest.TestCase):
    """NVRs answer the motionDetection endpoint with 200 and a document that
    has no 'enabled' element. That is unsupported, not an error."""

    @staticmethod
    def _camera_answering(text):
        with patch("pyhik.hikvision.requests.Session") as mock_session, \
                patch("pyhik.hikvision.HikCamera.get_device_info") as mock_info, \
                patch("pyhik.hikvision.HikCamera.get_event_triggers") as mock_triggers:
            mock_info.return_value = {
                "deviceName": "Test", "deviceID": "12345678901"}
            mock_triggers.return_value = {"VMD": [1]}
            response = MagicMock()
            response.status_code = requests.codes.ok
            response.ok = True
            response.text = text
            mock_session.return_value.get.return_value = response
            return HikCamera(host="localhost")

    def test_document_without_enabled_element(self):
        with self.assertNoLogs("pyhik.hikvision", level=logging.ERROR):
            camera = self._camera_answering(
                '<SomeOtherDocument '
                'xmlns="http://www.hikvision.com/ver20/XMLSchema"/>')

        self.assertIsNone(camera.current_motion_detection_state)

    def test_switching_it_is_an_error_not_a_crash(self):
        camera = self._camera_answering(
            '<SomeOtherDocument '
            'xmlns="http://www.hikvision.com/ver20/XMLSchema"/>')

        for switch in (camera.enable_motion_detection,
                       camera.disable_motion_detection):
            with self.subTest(switch=switch.__name__):
                with self.assertLogs("pyhik.hikvision", "ERROR"):
                    switch()
                camera.hik_request.put.assert_not_called()
                self.assertIsNone(camera.current_motion_detection_state)

    def test_response_that_is_not_xml(self):
        with self.assertNoLogs("pyhik.hikvision", level=logging.ERROR):
            camera = self._camera_answering("not xml at all")

        self.assertIsNone(camera.current_motion_detection_state)


class PartialAlertPacketTestCase(unittest.TestCase):
    """Devices leave optional fields out of alert packets. The event they do
    describe still has to reach the consumer."""

    NS = "{http://www.hikvision.com/ver20/XMLSchema}"

    def _packet(self, drop=(), blank=()):
        tree = alert()
        for name in drop:
            tree.remove(tree.find(self.NS + name))
        for name in blank:
            tree.find(self.NS + name).text = ""
        return tree

    def _process(self, tree):
        camera = make_camera()
        published = []
        camera.add_update_callback(published.append,
                                   "%s.Motion.1" % camera.cam_id)
        with self.assertNoLogs("pyhik.hikvision", level=logging.ERROR):
            camera.process_stream(tree)
        return camera, published

    def test_missing_event_state_reports_the_event_as_active(self):
        # Only 'active' packets are posted by devices that omit the state;
        # update_stale() is what clears them.
        camera, published = self._process(self._packet(drop=["eventState"]))

        self.assertTrue(camera.fetch_attributes("Motion", 1)[0])
        self.assertEqual(len(published), 1)

    def test_missing_post_count_still_publishes_the_event(self):
        camera, published = self._process(
            self._packet(drop=["activePostCount"]))

        self.assertTrue(camera.fetch_attributes("Motion", 1)[0])
        self.assertEqual(camera.fetch_attributes("Motion", 1)[2], 0)
        self.assertEqual(len(published), 1)

    def test_unparseable_post_count_does_not_escape(self):
        # process_stream() runs inside alert_stream()'s except ValueError,
        # so an exception here is read as a dropped connection and costs the
        # whole stream a reconnect.
        camera, published = self._process(
            self._packet(blank=["activePostCount"]))

        self.assertTrue(camera.fetch_attributes("Motion", 1)[0])
        self.assertEqual(len(published), 1)

    def test_missing_event_type_is_ignored_quietly(self):
        camera, published = self._process(self._packet(drop=["eventType"]))

        self.assertFalse(camera.fetch_attributes("Motion", 1)[0])
        self.assertEqual(published, [])

    def test_non_numeric_channel_id_falls_through_to_the_next_id_type(self):
        tree = self._packet(blank=["channelID"])
        ET.SubElement(tree, self.NS + "dynChannelID").text = "1"

        camera, published = self._process(tree)

        self.assertTrue(camera.fetch_attributes("Motion", 1)[0])
        self.assertEqual(len(published), 1)


HIK_NS = "http://www.hikvision.com/ver20/XMLSchema"
ISAPI_NS = "http://www.isapi.org/ver20/XMLSchema"


def ok_response(text):
    return MagicMock(status_code=requests.codes.ok, ok=True, text=text)


class NamespaceTestCase(unittest.TestCase):
    """Devices disagree on the XML namespace: hikvision.com, isapi.org, none
    at all, or one on the root and another on its children. Lookups must
    match elements by local name whatever namespace they carry."""

    def test_alert_without_a_namespace(self):
        camera = make_camera()
        camera.process_stream(ET.fromstring(
            ALERT_XML.replace(' xmlns="%s"' % HIK_NS, "").format(
                etype="VMD", extra="")))

        self.assertTrue(camera.fetch_attributes("Motion", 1)[0])

    def test_alert_with_children_in_another_namespace(self):
        camera = make_camera()
        tree = ET.Element("{%s}EventNotificationAlert" % HIK_NS)
        for name, text in (("channelID", "1"), ("eventType", "VMD"),
                           ("eventState", "active")):
            ET.SubElement(tree, "{%s}%s" % (ISAPI_NS, name)).text = text

        camera.process_stream(tree)

        self.assertTrue(camera.fetch_attributes("Motion", 1)[0])

    def test_alert_detection_target_in_another_namespace(self):
        camera = make_camera()
        camera.process_stream(alert(extra=(
            '<DetectionRegionList xmlns="%s"><DetectionRegionEntry>'
            '<detectionTarget>human</detectionTarget>'
            '</DetectionRegionEntry></DetectionRegionList>' % ISAPI_NS)))

        self.assertEqual(camera.fetch_attributes("Motion", 1)[4], "human")

    def _triggers(self, text):
        camera = make_camera()
        camera.hik_request = MagicMock()
        camera.hik_request.get.return_value = ok_response(text)
        return camera.get_event_triggers()

    def test_triggers_without_a_namespace(self):
        events = self._triggers(
            EVENT_TRIGGERS_XML.replace(' xmlns="%s"' % HIK_NS, ""))

        self.assertEqual(sorted(events["VMD"]), [4, 5])

    def test_triggers_with_children_in_another_namespace(self):
        events = self._triggers(EVENT_TRIGGERS_XML.replace(
            '<EventTrigger version="2.0">',
            '<EventTrigger xmlns="%s" version="2.0">' % ISAPI_NS))

        self.assertEqual(sorted(events["VMD"]), [4, 5])

    def test_device_info_without_a_namespace(self):
        camera = make_camera()
        camera.hik_request = MagicMock()
        camera.hik_request.get.return_value = ok_response(
            '<DeviceInfo><deviceName>TestCam</deviceName>'
            '<deviceID>12345678901</deviceID></DeviceInfo>')

        info = camera.get_device_info()

        self.assertEqual(info["deviceName"], "TestCam")
        self.assertEqual(info["deviceID"], "12345678901")

    def test_device_info_that_is_not_xml(self):
        camera = make_camera()
        camera.hik_request = MagicMock()
        camera.hik_request.get.return_value = ok_response(
            '<html><body>login</body>')

        with self.assertLogs("pyhik.hikvision", "ERROR"):
            self.assertIsNone(camera.get_device_info())
        self.assertFalse(camera.auth_failed)

    def test_device_info_retries_have_a_timeout(self):
        camera = make_camera()
        camera.hik_request = MagicMock()
        not_found = MagicMock(status_code=requests.codes.not_found)
        camera.hik_request.get.side_effect = [
            not_found, ok_response(
                '<DeviceInfo><deviceID>12345678901</deviceID></DeviceInfo>')]

        camera.get_device_info()

        for sent in camera.hik_request.get.call_args_list:
            self.assertEqual(sent.kwargs["timeout"], CONNECT_TIMEOUT)

    def test_motion_detection_keeps_the_device_namespace(self):
        camera = make_camera()
        camera.hik_request = MagicMock()
        camera.hik_request.get.return_value = ok_response(
            XML.replace(HIK_NS, ISAPI_NS).format("false"))
        camera.hik_request.put.return_value = ok_response("")

        self.assertFalse(camera.get_motion_detection())
        camera.enable_motion_detection()

        sent = ET.fromstring(camera.hik_request.put.call_args.kwargs["data"])
        self.assertEqual(sent.tag, "{%s}MotionDetection" % ISAPI_NS)
        self.assertEqual(sent.find("{%s}enabled" % ISAPI_NS).text, "true")
        self.assertTrue(camera.current_motion_detection_state)

    @patch("pyhik.hikvision.requests.Session")
    def test_video_channels_with_children_in_another_namespace(
            self, mock_session):
        mock_session.return_value.get.return_value = ok_response(
            '<VideoInputChannelList xmlns="%s">'
            '<VideoInputChannel xmlns="%s"><id>1</id><name>Door</name>'
            '<enabled>true</enabled></VideoInputChannel>'
            '</VideoInputChannelList>' % (HIK_NS, ISAPI_NS))

        channels = get_video_channels("localhost", 80, "admin", "pass")

        self.assertEqual([(c.id, c.name, c.enabled) for c in channels],
                         [(1, "Door", True)])


class DeviceIdTestCase(unittest.TestCase):
    """The ID of a device, and the one made up for a short deviceID."""

    def _camera_id(self, device_info):
        with patch("pyhik.hikvision.requests.Session") as mock_session, \
                patch("pyhik.hikvision.HikCamera.get_device_info",
                      return_value=device_info):
            mock_session.return_value.get.return_value.status_code = (
                requests.codes.not_found)
            return HikCamera(host="localhost").get_id

    def test_a_long_device_id_is_used_as_it_is(self):
        self.assertEqual(
            self._camera_id({"deviceName": "Test", "deviceID": "12345678901"}),
            "12345678901")

    def test_a_short_device_id_gets_the_same_id_from_the_serial(self):
        info = {"deviceName": "Test", "deviceID": "88",
                "serialNumber": "DS-2CD2142FWD-I20170101AAWR123456789",
                "macAddress": "44:19:b6:00:00:01"}
        first = self._camera_id(info)
        self.assertIsInstance(first, uuid.UUID)
        self.assertEqual(self._camera_id(dict(info)), first)
        # Another device gets another one.
        other = dict(info, serialNumber="DS-2CD2142FWD-I20170101AAWR987654321")
        self.assertNotEqual(self._camera_id(other), first)

    def test_a_short_device_id_without_serial_uses_the_mac_address(self):
        info = {"deviceName": "Test", "deviceID": "1",
                "macAddress": "44:19:B6:00:00:01"}
        first = self._camera_id(info)
        self.assertIsInstance(first, uuid.UUID)
        self.assertEqual(self._camera_id(dict(info)), first)
        self.assertNotEqual(
            self._camera_id(dict(info, macAddress="44:19:b6:00:00:02")), first)

    def test_the_format_of_the_mac_address_does_not_matter(self):
        info = {"deviceName": "Test", "deviceID": "1",
                "serialNumber": "SN12345", "macAddress": "44:19:B6:00:00:01"}
        first = self._camera_id(info)
        for mac in ("44:19:b6:00:00:01", "44-19-b6-00-00-01", "4419b6000001",
                    "4419.B600.0001", " 44:19:b6:00:00:01 "):
            with self.subTest(mac=mac):
                self.assertEqual(
                    self._camera_id(dict(info, macAddress=mac)), first)

    def test_a_missing_device_id_gets_one_from_the_serial(self):
        """Not the constructor's 0, shared by every such device."""
        info = {"deviceName": "Test", "serialNumber": "SN12345"}
        first = self._camera_id(info)
        self.assertIsInstance(first, uuid.UUID)
        self.assertEqual(self._camera_id(dict(info)), first)
        self.assertNotEqual(
            self._camera_id(dict(info, serialNumber="SN54321")), first)

    def test_a_missing_device_id_with_nothing_else_gets_a_random_id(self):
        first = self._camera_id({"deviceName": "Test"})
        self.assertIsInstance(first, uuid.UUID)
        self.assertNotEqual(self._camera_id({"deviceName": "Test"}), first)

    def test_devices_sharing_a_serial_are_told_apart_by_their_mac(self):
        """An OEM batch can report one serial for every device."""
        info = {"deviceName": "Test", "deviceID": "1",
                "serialNumber": "SN12345", "macAddress": "44:19:b6:00:00:01"}
        self.assertNotEqual(
            self._camera_id(info),
            self._camera_id(dict(info, macAddress="44:19:b6:00:00:02")))

    def test_placeholder_serials_are_ignored(self):
        mac = {"deviceName": "Test", "deviceID": "1",
               "macAddress": "44:19:b6:00:00:01"}
        without_serial = self._camera_id(mac)
        for serial in ("0", "N/A", "na", "None", "null", "unknown", "00000000",
                       "-", "  "):
            with self.subTest(serial=serial):
                info = dict(mac, serialNumber=serial)
                # The same as from the MAC alone.
                self.assertEqual(self._camera_id(info), without_serial)
                # Without a MAC, a random one: not one shared with every device
                # that reports this serial.
                no_mac = {"deviceName": "Test", "deviceID": "1",
                          "serialNumber": serial}
                self.assertNotEqual(self._camera_id(no_mac),
                                    self._camera_id(no_mac))

    def test_placeholder_mac_addresses_are_ignored(self):
        info = {"deviceName": "Test", "deviceID": "1", "serialNumber": "SN12345"}
        from_serial = self._camera_id(info)
        for mac in ("00:00:00:00:00:00", "ff:ff:ff:ff:ff:ff", "N/A", "0", "1234"):
            with self.subTest(mac=mac):
                self.assertEqual(
                    self._camera_id(dict(info, macAddress=mac)), from_serial)

    def test_a_short_device_id_with_nothing_else_gets_a_random_id(self):
        info = {"deviceName": "Test", "deviceID": "1"}
        first = self._camera_id(info)
        self.assertIsInstance(first, uuid.UUID)
        self.assertNotEqual(self._camera_id(dict(info)), first)

    def test_an_empty_device_id_does_not_fail(self):
        info = {"deviceName": "Test", "deviceID": None, "serialNumber": "SN1"}
        self.assertIsInstance(self._camera_id(info), uuid.UUID)


# A door station's JSON alert stream (#148), with its malformed multipart
# framing kept: stray part headers and boundaries run together.
JSON_STREAM = (Path(__file__).parent / "fixtures"
               / "devices" / "VDM10-VM-POE-2.0-V3.7.1" / "alert_stream_json-VDM10.txt").read_bytes()


def stream_once(camera, lines):
    """Run alert_stream() over one connection that sends `lines`, then stop."""
    kill_event = threading.Event()

    camera.hik_request_stream = MagicMock()
    camera.hik_request_stream.get.return_value = stream_response(
        [b''.join(line + b'\r\n' for line in lines)], at_end=kill_event.set)
    camera.watchdog = MagicMock()
    camera.alert_stream(threading.Event(), kill_event)


class JsonAlertStreamTestCase(unittest.TestCase):
    def test_json_event_to_element(self):
        tree = hikvision.json_event_to_element(
            '{"eventType": "videoloss", "channelID": 1, "flag": true,'
            ' "empty": null, "bad key": 1,'
            ' "Nested": {"serialNo": 7}, "items": [{"id": 1}, {"id": 2}]}')

        self.assertEqual(tree.tag, "EventNotificationAlert")
        self.assertEqual(tree.findtext("eventType"), "videoloss")
        self.assertEqual(tree.findtext("channelID"), "1")
        self.assertEqual(tree.findtext("flag"), "true")
        self.assertIsNotNone(tree.find("empty"))
        self.assertEqual(tree.findtext("Nested/serialNo"), "7")
        self.assertEqual([i.findtext("id") for i in tree.findall("items")],
                         ["1", "2"])
        # "bad key" is skipped: it is not a valid element name.
        self.assertEqual(len(tree), 7)

    def test_json_event_to_element_needs_a_complete_object(self):
        self.assertIsNone(hikvision.json_event_to_element('{"eventType": '))
        self.assertIsNone(hikvision.json_event_to_element('[1, 2]'))

    def test_json_event_to_element_ignores_text_after_the_object(self):
        tree = hikvision.json_event_to_element(
            '{"eventType": "videoloss"}--MIME_boundary')
        self.assertEqual(tree.findtext("eventType"), "videoloss")

    def test_json_event_with_a_control_character_is_handled(self):
        """Valid JSON that XML text cannot hold still gets through (#148)."""
        camera = make_camera()
        stream_once(camera, [
            b'{"eventType": "videoloss", "deviceName": "Door\\u0001"}'])

        self.assertEqual(camera.watchdog.pet.call_count, 1)

    def test_json_part_with_text_after_its_closing_brace(self):
        """A boundary run into the last line does not lose the event, nor
        the next one."""
        camera = make_camera()
        stream_once(camera, [
            b'{', b'"eventType": "videoloss"', b'}--MIME_boundary',
            b'{"eventType": "videoloss"}'])

        self.assertEqual(camera.watchdog.pet.call_count, 2)

    def test_oversized_json_part_is_dropped(self):
        """Binary data whose line starts with '{' is not collected for ever:
        once over the limit it is dropped, and the next part still parses
        without a boundary in between."""
        camera = make_camera()
        stream_once(camera, [
            b'{' + b'\xff' * 1000,
            b'x' * (hikvision.JSON_PART_LIMIT + 1),
            b'{"eventType": "videoloss"}'])

        self.assertEqual(camera.watchdog.pet.call_count, 1)

    def test_json_heartbeats_pet_the_watchdog(self):
        """Every videoloss heartbeat in the capture keeps the stream alive."""
        camera = make_camera()
        with patch.object(camera, "process_stream",
                          wraps=camera.process_stream) as process:
            stream_once(camera, JSON_STREAM.splitlines())

        etypes = [c.args[0].findtext("eventType")
                  for c in process.call_args_list]
        self.assertEqual(etypes.count("videoloss"), 14)
        self.assertEqual(etypes.count("AccessControllerEvent"), 7)
        self.assertEqual(camera.watchdog.pet.call_count, 14)

    def test_unparsed_json_part_is_dropped_at_the_boundary(self):
        camera = make_camera()
        stream_once(camera, [
            b'--MIME_boundary', b'{', b'\t"eventType":\t"videol',
            b'--MIME_boundary', b'{', b'\t"eventType":\t"videoloss"', b'}'])

        self.assertEqual(camera.watchdog.pet.call_count, 1)

    def test_failed_connection_logs_the_status_code(self):
        camera = make_camera()
        camera.hik_request_stream = MagicMock()
        camera.hik_request_stream.get.return_value = MagicMock(
            status_code=500)

        with self.assertLogs("pyhik.hikvision", level=logging.WARNING) as logs:
            camera.alert_stream(threading.Event(), killed_after(0))

        self.assertIn("HTTP 500", logs.output[0])


def stream_part(body, content_type=b'application/xml; charset="UTF-8"'):
    """One part of the multipart event stream, as a device frames it."""
    if isinstance(body, str):
        body = body.replace("\n", "\r\n").encode()
    return (b'--boundary\r\nContent-Type: %s\r\nContent-Length: %d\r\n\r\n%s\r\n'
            % (content_type, len(body), body))


def run_stream(camera, blocks):
    """Run alert_stream() over one connection whose reads return `blocks`.

    Returns what reached process_stream (as XML) and the warnings logged, in
    the order they came.
    """
    kill_event = threading.Event()
    outcomes = []
    camera.hik_request_stream = MagicMock()
    camera.hik_request_stream.get.return_value = stream_response(
        blocks, at_end=kill_event.set)
    camera.watchdog = MagicMock()
    camera.process_stream = MagicMock(
        side_effect=lambda tree, raw=None: outcomes.append(ET.tostring(tree)))
    handler = logging.Handler(logging.WARNING)
    handler.emit = lambda record: outcomes.append(record.getMessage())
    log = logging.getLogger("pyhik.hikvision")
    log.addHandler(handler)
    try:
        camera.alert_stream(threading.Event(), kill_event)
    finally:
        log.removeHandler(handler)
    return outcomes


class StreamReadingTestCase(unittest.TestCase):
    """The event stream is read as it arrives (#134)."""

    def handled_before_the_next_read(self, block):
        """Whether the event in `block` is handled before the stream is read
        again: iter_lines() held it in a part filled block until more data
        came, which on a quiet device is the next event."""
        camera = make_camera()
        kill_event = threading.Event()
        seen_at_next_read = []

        def read1(amt=None, decode_content=None):
            if not seen_at_next_read:
                seen_at_next_read.append(None)
                return block
            seen_at_next_read.append(camera.watchdog.pet.call_count)
            kill_event.set()
            return b''

        response = MagicMock(status_code=requests.codes.ok)
        response.raw.read1.side_effect = read1
        camera.hik_request_stream = MagicMock()
        camera.hik_request_stream.get.return_value = response
        camera.watchdog = MagicMock()
        camera.alert_stream(threading.Event(), kill_event)
        return seen_at_next_read[1] == 1

    def test_an_event_is_handled_without_waiting_for_more_data(self):
        heartbeat = ALERT_XML.format(etype="videoloss", extra="").replace(
            "<eventState>active", "<eventState>inactive")
        self.assertTrue(self.handled_before_the_next_read(stream_part(heartbeat)))

    def test_an_event_is_handled_before_its_line_break(self):
        """A device may send the line break that ends an event only with the
        next part, as the start of the boundary that follows it."""
        heartbeat = ALERT_XML.format(etype="videoloss", extra="").replace(
            "<eventState>active", "<eventState>inactive")
        for name, block in (
                ("XML", stream_part(heartbeat)[:-2]),
                ("JSON", stream_part(b'{"eventType": "videoloss"}',
                                     b"application/json")[:-2])):
            with self.subTest(name):
                self.assertTrue(self.handled_before_the_next_read(block))

    def test_reads_decode_content(self):
        """iter_lines() decoded a compressed body; reading raw must too."""
        camera = make_camera()
        kill_event = threading.Event()
        response = stream_response([b'x'], at_end=kill_event.set)
        camera.hik_request_stream = MagicMock()
        camera.hik_request_stream.get.return_value = response
        camera.watchdog = MagicMock()

        camera.alert_stream(threading.Event(), kill_event)

        response.raw.read1.assert_called_with(
            hikvision.STREAM_READ_SIZE, decode_content=True)

    def test_a_closed_response_ends_the_read(self):
        """read1() returns None, not b'', once the response is closed."""
        response = MagicMock()
        response.raw.read1.side_effect = [b'one\r\ntw', None]
        self.assertEqual(list(hikvision._stream_lines(response)), [b'one', b'tw'])

    def test_an_error_from_the_raw_stream_reconnects(self):
        """read1() raises urllib3's errors, which requests used to wrap. One
        escaping the loop would end the thread, and events for good."""
        for error in (urllib3.exceptions.ReadTimeoutError(None, None, "read timed out"),
                      urllib3.exceptions.ProtocolError("Connection broken")):
            with self.subTest(type(error).__name__):
                camera = make_camera()
                response = MagicMock(status_code=requests.codes.ok)
                response.raw.read1.side_effect = error
                camera.hik_request_stream = MagicMock()
                camera.hik_request_stream.get.return_value = response
                camera.watchdog = MagicMock()

                with self.assertLogs("pyhik.hikvision", level=logging.WARNING) as logs:
                    camera.alert_stream(threading.Event(), killed_after(1))

                self.assertEqual(camera.hik_request_stream.get.call_count, 2)
                self.assertIn("Connection Failed", logs.output[0])

    def test_events_are_the_same_however_the_stream_arrives(self):
        """Cut anywhere, a stream gives the same events and warnings as when
        it is read in one piece, which is what iter_lines() gave."""
        rng = random.Random(134)
        alert = ALERT_XML.format(etype="VMD", extra="")
        json_parts = [b"--MIME_boundary" + part for part in
                      JSON_STREAM.split(b"--MIME_boundary")[1:]]
        pieces = [
            stream_part(alert),
            stream_part(alert.replace("Motion alarm", "Bewegung äöü")),
            stream_part(ALERT_XML.format(etype="videoloss", extra="")),
            stream_part(alert).replace(b"Motion", b"Mo\xfftion"),
            # Cut off by a newer event before its end tag.
            stream_part(alert).split(b"<eventState>")[0],
            # An end tag with no event in front of it.
            b"</EventNotificationAlert>\r\n",
            stream_part("<EventNotificationAlert>\n<broken>\n</EventNotificationAlert>"),
            stream_part(b'{"eventType": "videoloss",\r\n "Nested": {"a": {"b": 1}}}',
                        b"application/json"),
            stream_part(b'{"eventType": "VMD", "channelID": 2}', b"application/json"),
            stream_part(bytes(rng.randrange(256) for _ in range(3000)), b"image/jpeg"),
            # Braces in XML text: only a JSON line can end an event with one.
            stream_part(alert.replace("Motion alarm", "{a} b}\n c}")),
            stream_part(alert.replace("\n", "").replace("Motion alarm", "a}b")),
            b"\r\n", b"\r\n\r\n", b"--boundary\r\n", b"noise between parts\r\n",
        ] + json_parts
        for _ in range(300):
            stream = b"".join(rng.choice(pieces) for _ in range(rng.randint(1, 12)))
            cuts = sorted(rng.sample(range(1, len(stream)),
                                     rng.randint(0, min(60, len(stream) - 1))))
            blocks = [stream[a:b] for a, b in zip([0] + cuts, cuts + [len(stream)])]

            whole = run_stream(make_camera(), [stream])
            self.assertEqual(run_stream(make_camera(), blocks), whole)

    def test_lines_that_can_end_an_event(self):
        for line, ends in (
                (b"</EventNotificationAlert>", True),
                (b"<a>1</a></EventNotificationAlert>  ", True),
                (b"}", True),
                (b"\t}", True),
                (b'{"eventType": "VMD"}', True),
                (b"<eventDescription>a}", False),
                (b'\t"Nested": {"a": 1}', False),
                (b"\t},", False),
                (b"", False)):
            with self.subTest(line):
                self.assertEqual(hikvision._can_end_event(line), ends)

    def test_a_brace_in_xml_text_does_not_split_its_line(self):
        """A whole event on one line is not handled, as with iter_lines(),
        wherever a read ends: a brace in its text does not end the line."""
        one_line = stream_part(ALERT_XML.format(etype="VMD", extra="").replace(
            "\n", "").replace("Motion alarm", "a}b"))
        cut = one_line.index(b"}") + 1
        self.assertEqual(run_stream(make_camera(), [one_line]), [])
        self.assertEqual(
            run_stream(make_camera(), [one_line[:cut], one_line[cut:]]), [])

    def test_more_after_the_end_tag_on_its_line(self):
        """Malformed: something follows the end tag on the same line.

        Read in one piece, the line is handled as iter_lines() handled it. When
        a read ends right after the end tag, the tag is handed on first, so the
        event before it is handled. This is known and allowed: it only happens
        on a malformed stream, and only ever handles an event that is whole.
        """
        alert = ALERT_XML.format(etype="VMD", extra="").replace("\n", "\r\n")
        # The reader joins an event's lines without their line breaks.
        handled = ET.tostring(ET.fromstring(alert.replace("\r\n", "")))
        tag = b"</EventNotificationAlert>"
        for name, stream, whole in (
                # The line is taken for the start of the next event, which
                # drops the one it ends.
                ("next event", alert.encode()
                 + b"<EventNotificationAlert>\r\n", []),
                # The boundary becomes part of the XML, which fails to parse.
                ("boundary", alert.encode() + b"--boundary\r\n",
                 ["XML parse error in stream."])):
            with self.subTest(name):
                cut = stream.rindex(tag) + len(tag)
                self.assertEqual(run_stream(make_camera(), [stream]), whole)
                self.assertEqual(
                    run_stream(make_camera(), [stream[:cut], stream[cut:]]),
                    [handled])

    def test_lines_as_iter_lines_gave_them(self):
        stream = b"a\r\nb\n\nc\rd\r\n\r\ne"
        response = stream_response([stream])
        self.assertEqual(list(hikvision._stream_lines(response)), stream.splitlines())


if __name__ == "__main__":
    unittest.main()
