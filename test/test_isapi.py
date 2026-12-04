#!/usr/bin/env python3
"""Tests for pyhik.isapi module."""

import unittest
from unittest.mock import MagicMock, patch, PropertyMock

import requests
from requests.auth import HTTPBasicAuth, HTTPDigestAuth

from pyhik.isapi import (
    ISAPIClient,
    ISAPIError,
    ISAPIConnectionError,
    ISAPIAuthError,
    ISAPINotFoundError,
    HTTPMethod,
    StorageDevice,
    AlarmServerInfo,
    StreamInfo,
    CameraInfo,
    OutputPort,
    InputPort,
    EventState,
    DeviceCapabilities,
    RawResponse,
    parse_sub_status,
)


# Sample XML responses
DEVICE_INFO_XML = """<?xml version="1.0" encoding="UTF-8"?>
<DeviceInfo version="2.0" xmlns="http://www.isapi.org/ver20/XMLSchema">
    <deviceName>Test Camera</deviceName>
    <deviceID>12345678901234567890</deviceID>
    <model>DS-2CD2142FWD-I</model>
    <serialNumber>DS-2CD2142FWD-I20170101AAWRC12345678</serialNumber>
    <macAddress>aa:bb:cc:dd:ee:ff</macAddress>
    <firmwareVersion>V5.4.5</firmwareVersion>
    <deviceType>IPCamera</deviceType>
</DeviceInfo>"""

STREAMING_CHANNELS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<StreamingChannelList version="2.0" xmlns="http://www.isapi.org/ver20/XMLSchema">
    <StreamingChannel version="2.0">
        <id>101</id>
        <channelName>Camera 01</channelName>
        <enabled>true</enabled>
    </StreamingChannel>
    <StreamingChannel version="2.0">
        <id>102</id>
        <channelName>Camera 01</channelName>
        <enabled>true</enabled>
    </StreamingChannel>
    <StreamingChannel version="2.0">
        <id>201</id>
        <channelName>Camera 02</channelName>
        <enabled>true</enabled>
    </StreamingChannel>
</StreamingChannelList>"""

IO_OUTPUTS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<IOOutputPortList version="2.0" xmlns="http://www.isapi.org/ver20/XMLSchema">
    <IOOutputPort version="2.0">
        <id>1</id>
        <outputName>Alarm Output 1</outputName>
    </IOOutputPort>
</IOOutputPortList>"""

STORAGE_XML = """<?xml version="1.0" encoding="UTF-8"?>
<storage version="2.0" xmlns="http://www.isapi.org/ver20/XMLSchema">
    <hddList>
        <hdd>
            <id>1</id>
            <hddName>HDD1</hddName>
            <status>ok</status>
            <capacity>500000</capacity>
            <freeSpace>250000</freeSpace>
        </hdd>
    </hddList>
</storage>"""


class TestISAPIClientBasics(unittest.TestCase):
    """Test ISAPIClient initialization and basic functionality."""

    def test_init_defaults(self):
        """Test client initialization with defaults."""
        client = ISAPIClient(host="192.168.1.100")
        self.assertEqual(client.host, "192.168.1.100")
        self.assertEqual(client.port, 80)
        self.assertEqual(client.base_url, "http://192.168.1.100:80")
        self.assertFalse(client.ssl)
        self.assertEqual(client.rtsp_port, 554)

    def test_init_ssl(self):
        """Test client initialization with SSL."""
        client = ISAPIClient(host="192.168.1.100", port=443, ssl=True)
        self.assertEqual(client.base_url, "https://192.168.1.100:443")

    def test_get_rtsp_url(self):
        """Test RTSP URL generation."""
        client = ISAPIClient(
            host="192.168.1.100",
            username="admin",
            password="pass123",
        )
        url = client.get_rtsp_url(channel=1, stream_type=1)
        self.assertEqual(
            url,
            "rtsp://admin:pass123@192.168.1.100:554/Streaming/Channels/101"
        )

    def test_get_rtsp_url_substream(self):
        """Test RTSP URL generation for substream."""
        client = ISAPIClient(
            host="192.168.1.100",
            username="admin",
            password="pass123",
        )
        url = client.get_rtsp_url(channel=2, stream_type=2)
        self.assertEqual(
            url,
            "rtsp://admin:pass123@192.168.1.100:554/Streaming/Channels/202"
        )

    def test_get_rtsp_url_without_credentials(self):
        """Test RTSP URL generation without credentials."""
        client = ISAPIClient(
            host="192.168.1.100",
            username="admin",
            password="pass123",
        )
        url = client.get_rtsp_url(channel=1, include_credentials=False)
        self.assertEqual(
            url,
            "rtsp://192.168.1.100:554/Streaming/Channels/101"
        )

    def test_host_with_scheme(self):
        """Test that host with http:// scheme is parsed correctly."""
        client = ISAPIClient(host="http://192.168.1.100", port=80)
        self.assertEqual(client.host, "192.168.1.100")
        self.assertEqual(client.port, 80)
        self.assertEqual(client.base_url, "http://192.168.1.100:80")

    def test_host_with_scheme_and_port(self):
        """Test that host with scheme and port extracts port from URL."""
        client = ISAPIClient(host="http://192.168.1.100:8080", port=80)
        self.assertEqual(client.host, "192.168.1.100")
        self.assertEqual(client.port, 8080)
        self.assertEqual(client.base_url, "http://192.168.1.100:8080")

    def test_host_with_https_scheme(self):
        """Test that host with https:// scheme is parsed correctly."""
        client = ISAPIClient(host="https://192.168.1.100", port=443, ssl=True)
        self.assertEqual(client.host, "192.168.1.100")
        self.assertEqual(client.base_url, "https://192.168.1.100:443")

    def test_rtsp_url_special_chars_in_password(self):
        """Test that RTSP URL encodes special characters in credentials."""
        client = ISAPIClient(
            host="192.168.1.100",
            username="admin",
            password="p@ss:word/123",
        )
        url = client.get_rtsp_url(channel=1, stream_type=1)
        self.assertIn("admin", url)
        self.assertIn("p%40ss%3Aword%2F123", url)
        self.assertNotIn("p@ss:word/123", url)

    def test_context_manager(self):
        """Test context manager usage."""
        with ISAPIClient(host="192.168.1.100") as client:
            self.assertIsNotNone(client)


@patch("pyhik.isapi.requests.Session")
class TestISAPIClientRequests(unittest.TestCase):
    """Test ISAPIClient HTTP request handling."""

    def test_auth_detection_digest(self, mock_session_class):
        """Test digest auth detection."""
        session = mock_session_class.return_value
        response = MagicMock()
        response.status_code = 200
        response.text = DEVICE_INFO_XML
        response.headers = {"content-type": "application/xml"}
        session.get.return_value = response

        client = ISAPIClient(
            host="192.168.1.100",
            username="admin",
            password="password",
        )
        client.get_device_info()

        # Should have tried digest auth
        self.assertIsNotNone(client._auth)

    def test_connection_error(self, mock_session_class):
        """Test connection error handling."""
        session = mock_session_class.return_value
        session.get.side_effect = requests.exceptions.ConnectionError("Failed")

        client = ISAPIClient(host="192.168.1.100")
        with self.assertRaises(ISAPIConnectionError):
            client.get_device_info()

    def test_timeout_error(self, mock_session_class):
        """Test timeout error handling."""
        session = mock_session_class.return_value
        session.get.side_effect = requests.exceptions.Timeout("Timeout")

        client = ISAPIClient(host="192.168.1.100")
        with self.assertRaises(ISAPIConnectionError):
            client.get_device_info()

    def test_auth_error_401(self, mock_session_class):
        """Test 401 authentication error."""
        session = mock_session_class.return_value
        response = MagicMock()
        response.status_code = 401
        session.get.return_value = response

        client = ISAPIClient(host="192.168.1.100")
        client._auth = MagicMock()  # Skip auth detection
        with self.assertRaises(ISAPIAuthError):
            client.get_device_info()

    def test_not_found_error(self, mock_session_class):
        """Test 404 not found error."""
        session = mock_session_class.return_value
        response = MagicMock()
        response.status_code = 404
        session.get.return_value = response

        client = ISAPIClient(host="192.168.1.100")
        client._auth = MagicMock()
        with self.assertRaises(ISAPINotFoundError):
            client.request(HTTPMethod.GET, "/ISAPI/nonexistent")


@patch("pyhik.isapi.requests.Session")
@patch("pyhik.isapi.xmltodict")
class TestISAPIClientMethods(unittest.TestCase):
    """Test ISAPIClient API methods."""

    def _setup_response(self, session, xml_content, content_type="application/xml"):
        """Helper to set up mock response."""
        response = MagicMock()
        response.status_code = 200
        response.text = xml_content
        response.headers = {"content-type": content_type}
        session.get.return_value = response
        session.put.return_value = response
        return response

    def test_get_device_info(self, mock_xmltodict, mock_session_class):
        """Test getting device info."""
        session = mock_session_class.return_value
        self._setup_response(session, DEVICE_INFO_XML)
        mock_xmltodict.parse.return_value = {
            "DeviceInfo": {
                "deviceName": "Test Camera",
                "serialNumber": "ABC123",
                "model": "DS-2CD2142FWD-I",
                "deviceType": "IPCamera",
                "firmwareVersion": "V5.4.5",
            }
        }

        client = ISAPIClient(host="192.168.1.100")
        info = client.get_device_info()

        self.assertEqual(info.get("deviceName"), "Test Camera")
        self.assertEqual(client.get_device_name(), "Test Camera")
        self.assertEqual(client.get_device_serial(), "ABC123")
        self.assertEqual(client.get_device_model(), "DS-2CD2142FWD-I")
        self.assertEqual(client.get_device_type(), "IPCamera")
        self.assertEqual(client.get_firmware_version(), "V5.4.5")

    def test_get_streaming_channels(self, mock_xmltodict, mock_session_class):
        """Test getting streaming channels."""
        session = mock_session_class.return_value
        self._setup_response(session, STREAMING_CHANNELS_XML)
        mock_xmltodict.parse.return_value = {
            "StreamingChannelList": {
                "StreamingChannel": [
                    {"id": "101", "channelName": "Camera 01", "enabled": "true"},
                    {"id": "102", "channelName": "Camera 01", "enabled": "true"},
                    {"id": "201", "channelName": "Camera 02", "enabled": "true"},
                ]
            }
        }

        client = ISAPIClient(host="192.168.1.100")
        client._auth = MagicMock()
        streams = client.get_streaming_channels()

        self.assertEqual(len(streams), 3)
        self.assertEqual(streams[0].channel_id, 1)
        self.assertEqual(streams[0].type_id, 1)
        self.assertEqual(streams[2].channel_id, 2)

    def test_get_cameras(self, mock_xmltodict, mock_session_class):
        """Test getting camera list."""
        session = mock_session_class.return_value
        self._setup_response(session, STREAMING_CHANNELS_XML)
        mock_xmltodict.parse.return_value = {
            "StreamingChannelList": {
                "StreamingChannel": [
                    {"id": "101", "channelName": "Camera 01", "enabled": "true"},
                    {"id": "102", "channelName": "Camera 01", "enabled": "true"},
                    {"id": "201", "channelName": "Camera 02", "enabled": "true"},
                ]
            }
        }

        client = ISAPIClient(host="192.168.1.100")
        client._auth = MagicMock()
        cameras = client.get_cameras()

        self.assertEqual(len(cameras), 2)
        self.assertEqual(cameras[0].id, 1)
        self.assertEqual(cameras[0].name, "Camera 01")
        self.assertEqual(len(cameras[0].streams), 2)
        self.assertEqual(cameras[1].id, 2)

    def test_get_output_ports(self, mock_xmltodict, mock_session_class):
        """Test getting output ports."""
        session = mock_session_class.return_value
        self._setup_response(session, IO_OUTPUTS_XML)
        mock_xmltodict.parse.return_value = {
            "IOOutputPortList": {
                "IOOutputPort": {
                    "id": "1",
                    "outputName": "Alarm Output 1",
                }
            }
        }

        client = ISAPIClient(host="192.168.1.100")
        client._auth = MagicMock()
        ports = client.get_output_ports()

        self.assertEqual(len(ports), 1)
        self.assertEqual(ports[0].id, "1")
        self.assertEqual(ports[0].name, "Alarm Output 1")

    def test_get_storage_devices(self, mock_xmltodict, mock_session_class):
        """Test getting storage devices."""
        session = mock_session_class.return_value
        self._setup_response(session, STORAGE_XML)
        mock_xmltodict.parse.return_value = {
            "storage": {
                "hddList": {
                    "hdd": {
                        "id": "1",
                        "hddName": "HDD1",
                        "status": "ok",
                        "capacity": "500000",
                        "freeSpace": "250000",
                    }
                }
            }
        }

        client = ISAPIClient(host="192.168.1.100")
        client._auth = MagicMock()
        devices = client.get_storage_devices()

        self.assertEqual(len(devices), 1)
        self.assertEqual(devices[0].name, "HDD1")
        self.assertEqual(devices[0].status, "ok")
        self.assertEqual(devices[0].type, "HDD")
        # Capacity is in MB, should be converted to bytes
        self.assertEqual(devices[0].capacity, 500000 * 1024 * 1024)

    def test_get_snapshot(self, mock_xmltodict, mock_session_class):
        """Test getting snapshot."""
        session = mock_session_class.return_value
        response = MagicMock()
        response.status_code = 200
        response.content = b"\xff\xd8\xff\xe0"  # JPEG magic bytes
        response.headers = {"content-type": "image/jpeg"}
        session.get.return_value = response

        client = ISAPIClient(host="192.168.1.100")
        client._auth = MagicMock()
        snapshot = client.get_snapshot(channel=1)

        self.assertEqual(snapshot, b"\xff\xd8\xff\xe0")


class TestISAPIClientRawRequest(unittest.TestCase):
    """Tests for ISAPIClient.request_raw."""

    def setUp(self):
        self.client = ISAPIClient(host="192.168.1.100", username="admin", password="pw")
        # Skip auth detection; it is covered elsewhere.
        self.client._auth = MagicMock()
        self.client._session = MagicMock()

    @staticmethod
    def _response(status=200, content=b"<ok/>", headers=None):
        resp = MagicMock()
        resp.status_code = status
        resp.content = content
        resp.headers = headers or {"Content-Type": "application/xml"}
        return resp

    def test_get_returns_unparsed_response(self):
        self.client._session.request.return_value = self._response(
            content=b"<A xmlns=\"x\"><B xmlns=\"x\">1</B></A>"
        )
        result = self.client.request_raw("GET", "/ISAPI/Image/channels/1")
        self.assertIsInstance(result, RawResponse)
        self.assertTrue(result.ok)
        self.assertEqual(result.content, b"<A xmlns=\"x\"><B xmlns=\"x\">1</B></A>")
        args, kwargs = self.client._session.request.call_args
        self.assertEqual(args, ("GET", "http://192.168.1.100:80/ISAPI/Image/channels/1"))
        self.assertIsNone(kwargs["data"])
        self.assertIsNone(kwargs["headers"])

    def test_put_sends_body_unchanged(self):
        body = "<A xmlns=\"x\"><B xmlns=\"x\">1</B></A>"
        self.client._session.request.return_value = self._response()
        self.client.request_raw("put", "/ISAPI/Image/channels/1", body)
        args, kwargs = self.client._session.request.call_args
        self.assertEqual(args[0], "PUT")
        self.assertEqual(kwargs["data"], body.encode("utf-8"))
        self.assertEqual(kwargs["headers"], {"Content-Type": "application/xml"})

    def test_bytes_body_passed_through(self):
        self.client._session.request.return_value = self._response()
        self.client.request_raw("PUT", "/x", b"<A/>")
        self.assertEqual(self.client._session.request.call_args[1]["data"], b"<A/>")

    def test_error_status_is_returned_not_raised(self):
        for status in (400, 403, 404, 500):
            with self.subTest(status=status):
                self.client._session.request.return_value = self._response(
                    status=status, content=b"<ResponseStatus/>"
                )
                result = self.client.request_raw("PUT", "/x", "<A/>")
                self.assertFalse(result.ok)
                self.assertEqual(result.status_code, status)
                self.assertEqual(result.text, "<ResponseStatus/>")

    def test_401_switches_a_client_stuck_on_basic_to_digest(self):
        # Detection settled on Basic after a temporary failure; the device wants Digest.
        self.client._auth = HTTPBasicAuth("admin", "pw")
        self.client._session.get.return_value = self._response(status=200)
        self.client._session.request.side_effect = [
            self._response(status=401),
            self._response(status=200, content=b"<ok/>"),
        ]
        result = self.client.request_raw("GET", "/x")
        self.assertTrue(result.ok)
        self.assertIsInstance(self.client._auth, HTTPDigestAuth)
        self.assertEqual(self.client._session.request.call_count, 2)
        self.assertIsInstance(self.client._session.request.call_args_list[0][1]["auth"], HTTPBasicAuth)
        self.assertIsInstance(self.client._session.request.call_args_list[1][1]["auth"], HTTPDigestAuth)

    def test_401_keeps_the_cached_authentication_when_digest_is_not_accepted(self):
        # For example while the device is locked out after failed logins.
        for cached in (HTTPDigestAuth("admin", "pw"), HTTPBasicAuth("admin", "pw")):
            for check in (
                self._response(status=401),
                requests.exceptions.ConnectionError("unreachable"),
            ):
                with self.subTest(cached=type(cached).__name__, check=check):
                    self.client._auth = cached
                    self.client._session.reset_mock()
                    self.client._session.get.side_effect = (
                        check if isinstance(check, Exception) else [check]
                    )
                    self.client._session.request.return_value = self._response(status=401)
                    result = self.client.request_raw("GET", "/x")
                    self.assertEqual(result.status_code, 401)
                    self.assertIs(self.client._auth, cached)
                    # No retry: it would only add a failed login.
                    self.assertEqual(self.client._session.request.call_count, 1)

    def test_401_right_after_detection_is_not_checked_again(self):
        # Detection has just checked Digest for this request, so a second check
        # would only add a failed login (for example with a wrong password).
        for detected in (401, 200):
            with self.subTest(digest_check=detected):
                self.client._auth = None
                self.client._session.reset_mock()
                self.client._session.get.side_effect = [self._response(status=detected)]
                self.client._session.request.return_value = self._response(status=401)
                result = self.client.request_raw("GET", "/x")
                self.assertEqual(result.status_code, 401)
                self.assertEqual(self.client._session.get.call_count, 1)
                self.assertEqual(self.client._session.request.call_count, 1)

    def test_401_is_retried_only_once(self):
        self.client._auth = HTTPDigestAuth("admin", "pw")
        self.client._session.get.return_value = self._response(status=200)
        self.client._session.request.return_value = self._response(
            status=401, content=b"<ResponseStatus/>"
        )
        result = self.client.request_raw("PUT", "/x", "<A/>")
        self.assertEqual(result.status_code, 401)
        self.assertEqual(self.client._session.request.call_count, 2)
        self.assertIsInstance(self.client._auth, HTTPDigestAuth)
        # The body is sent again unchanged.
        for call in self.client._session.request.call_args_list:
            self.assertEqual(call[1]["data"], b"<A/>")

    def test_connection_errors_raise(self):
        for exc in (
            requests.exceptions.ConnectionError(),
            requests.exceptions.Timeout(),
            requests.exceptions.RequestException(),
        ):
            with self.subTest(exc=type(exc).__name__):
                self.client._session.request.side_effect = exc
                with self.assertRaises(ISAPIConnectionError):
                    self.client.request_raw("GET", "/x")

    def test_invalid_method_raises_value_error(self):
        with self.assertRaises(ValueError):
            self.client.request_raw("FETCH", "/x")

    def test_text_replaces_undecodable_bytes(self):
        self.client._session.request.return_value = self._response(content=b"\xff<a/>")
        self.assertIn("<a/>", self.client.request_raw("GET", "/x").text)

    def test_params_forwarded(self):
        self.client._session.request.return_value = self._response()
        self.client.request_raw("GET", "/x", params={"a": 1})
        self.assertEqual(self.client._session.request.call_args[1]["params"], {"a": 1})


class TestDeviceInfoKept(unittest.TestCase):
    """get_device_info() keeps a real DeviceInfo answer, and nothing else."""

    INFO = (
        '<DeviceInfo version="2.0" xmlns="http://www.hikvision.com/ver20/XMLSchema">'
        "<model>DS-2CD2385G1-I</model><deviceType>IPCamera</deviceType></DeviceInfo>"
    )

    def client(self, *answers):
        client = ISAPIClient(host="192.168.1.100")
        client._auth = MagicMock()
        client._session = MagicMock()
        client._session.get.side_effect = [
            MagicMock(status_code=status, text=text, headers={"content-type": "application/xml"})
            for status, text in answers
        ]
        return client

    def test_the_answer_is_kept(self):
        client = self.client((200, self.INFO))
        self.assertEqual(client.get_device_model(), "DS-2CD2385G1-I")
        self.assertEqual(client.get_device_type(), "IPCamera")
        self.assertEqual(client.get_firmware_version(), "")
        self.assertEqual(client._session.get.call_count, 1)

    def test_a_reply_without_device_info_is_not_kept(self):
        """An HTML page, or a cut-off body from a device that is still booting."""
        for text in ("<DeviceInfo/>", "<DeviceInfo>text</DeviceInfo>", "<Other/>",
                     "<html><body>Loading</body></html>", "<DeviceInfo><model>DS-2CD"):
            with self.subTest(text=text):
                client = self.client((200, text), (200, self.INFO))
                self.assertEqual(client.get_device_info(), {})
                self.assertEqual(client.get_device_model(), "DS-2CD2385G1-I")
                self.assertEqual(client.get_device_model(), "DS-2CD2385G1-I")
                self.assertEqual(client._session.get.call_count, 2)

    def test_errors_are_not_kept(self):
        """A 404 too: some devices answer it while their web server starts."""
        for status, error in ((404, ISAPINotFoundError), (401, ISAPIAuthError), (403, ISAPIAuthError),
                              (503, ISAPIError)):
            with self.subTest(status=status):
                client = self.client((status, ""), (status, ""), (200, self.INFO))
                with self.assertRaises(error) as first:
                    client.get_device_info()
                with self.assertRaises(error) as second:
                    client.get_device_info()
                self.assertEqual(first.exception.status_code, status)
                # A new exception each time, so its traceback does not grow.
                self.assertIsNot(first.exception, second.exception)
                self.assertEqual(client.get_device_model(), "DS-2CD2385G1-I")
                self.assertEqual(client._session.get.call_count, 3)

    def test_a_connection_error_is_not_kept(self):
        client = ISAPIClient(host="192.168.1.100")
        client._auth = MagicMock()
        client._session = MagicMock()
        client._session.get.side_effect = [
            requests.exceptions.ConnectionError("down"),
            MagicMock(status_code=200, text=self.INFO, headers={}),
        ]
        with self.assertRaises(ISAPIConnectionError):
            client.get_device_info()
        self.assertEqual(client.get_device_model(), "DS-2CD2385G1-I")


class TestRequestErrorStatus(unittest.TestCase):
    """request() gives the HTTP status with its errors, so a 401 can be told from a 403."""

    def test_status(self):
        for status, error in ((401, ISAPIAuthError), (403, ISAPIAuthError), (404, ISAPINotFoundError),
                              (500, ISAPIError)):
            with self.subTest(status=status):
                client = ISAPIClient(host="192.168.1.100")
                client._auth = MagicMock()
                client._session = MagicMock()
                client._session.get.return_value = MagicMock(status_code=status, text="", headers={})
                with self.assertRaises(error) as raised:
                    client.request(HTTPMethod.GET, "/ISAPI/System/time")
                self.assertEqual(raised.exception.status_code, status)


class TestParseSubStatus(unittest.TestCase):
    """parse_sub_status() reads the subStatusCode of any ISAPI ResponseStatus body."""

    def test_reads_sub_status(self):
        for body in (
            b'<ResponseStatus xmlns="x"><subStatusCode>notSupport</subStatusCode></ResponseStatus>',
            b'<?xml version="1.0" encoding="UTF-8"?>\n<ResponseStatus version="2.0" '
            b'xmlns="http://www.hikvision.com/ver20/XMLSchema"><requestURL>/x</requestURL>'
            b"<statusCode>4</statusCode><statusString>Invalid Operation</statusString>"
            b"<subStatusCode>notSupport</subStatusCode></ResponseStatus>",
            b"<ResponseStatus><subStatusCode>notSupport</subStatusCode></ResponseStatus>",
            b"<ResponseStatus><subStatusCode>\n  notSupport \n</subStatusCode></ResponseStatus>",
            b'\n  <?xml version="1.0"?><ResponseStatus><subStatusCode>notSupport</subStatusCode></ResponseStatus>\n',
        ):
            with self.subTest(body=body):
                self.assertEqual(parse_sub_status(body), "notSupport")
                self.assertEqual(parse_sub_status(body.decode()), "notSupport")

    def test_empty_when_there_is_no_sub_status(self):
        for body in (
            b"",
            b"   ",
            b"<html>nope",
            b"<html><body>401 Unauthorized</body></html>",
            b"<ResponseStatus/>",
            b"<ResponseStatus><statusCode>1</statusCode></ResponseStatus>",
            b"<ResponseStatus><subStatusCode/></ResponseStatus>",
            # Only a ResponseStatus document counts.
            b"<A><subStatusCode>notSupport</subStatusCode></A>",
            # Only a direct child counts.
            b"<ResponseStatus><x><subStatusCode>notSupport</subStatusCode></x></ResponseStatus>",
        ):
            with self.subTest(body=body):
                self.assertEqual(parse_sub_status(body), "")

    def test_utf8_text_is_accepted(self):
        body = "<ResponseStatus><subStatusCode>caf\u00e9</subStatusCode></ResponseStatus>"
        self.assertEqual(parse_sub_status(body), "caf\u00e9")
        self.assertEqual(parse_sub_status(body.encode("utf-8")), "caf\u00e9")


class TestDataClasses(unittest.TestCase):
    """Test data classes."""

    def test_storage_device(self):
        """Test StorageDevice dataclass."""
        device = StorageDevice(
            id="1",
            name="HDD1",
            status="ok",
            type="HDD",
            capacity=1000000,
            free_space=500000,
        )
        self.assertEqual(device.id, "1")
        self.assertEqual(device.name, "HDD1")

    def test_camera_info(self):
        """Test CameraInfo dataclass."""
        stream = StreamInfo(
            id="101",
            channel_id=1,
            type_id=1,
            name="Main",
            enabled=True,
        )
        camera = CameraInfo(
            id=1,
            name="Camera 1",
            streams=[stream],
        )
        self.assertEqual(camera.id, 1)
        self.assertEqual(len(camera.streams), 1)

    def test_device_capabilities(self):
        """Test DeviceCapabilities dataclass."""
        caps = DeviceCapabilities(
            support_holiday_mode=True,
            support_io_outputs=True,
            num_io_outputs=2,
        )
        self.assertTrue(caps.support_holiday_mode)
        self.assertEqual(caps.num_io_outputs, 2)


if __name__ == "__main__":
    unittest.main()
