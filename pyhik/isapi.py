"""
pyhik.isapi
~~~~~~~~~~~
ISAPI client for Hikvision devices.
Provides comprehensive access to Hikvision ISAPI endpoints.

Copyright (c) 2016-2026 John Mihalic <https://github.com/mezz64>
Licensed under the MIT license.
"""

from dataclasses import dataclass, field, replace
from enum import Enum
import logging
import re
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple, Union
import xml.etree.ElementTree as ET
from urllib.parse import quote, urlparse, urlunparse

import requests
from requests.auth import HTTPBasicAuth, HTTPDigestAuth
from requests.structures import CaseInsensitiveDict
import xmltodict

from pyhik.image import (
    ImageChannelInfo,
    ImageSetting,
    ImageWriteResult,
    apply_enable_and_mode,
    _child_text,
    _strip_ns,
    apply_image_changes,
    conflict_resolution,
    find_by_path,
    parse_image_capabilities,
    parse_image_channels,
    parse_image_values,
    parse_response_status,
)

_LOGGER = logging.getLogger(__name__)

# ISAPI Endpoints
ENDPOINT_DEVICE_INFO = "/ISAPI/System/deviceInfo"
ENDPOINT_CAPABILITIES = "/ISAPI/System/capabilities"
ENDPOINT_STORAGE = "/ISAPI/ContentMgmt/Storage"
ENDPOINT_STREAMING_CHANNELS = "/ISAPI/Streaming/channels"
ENDPOINT_INPUT_PROXY_CHANNELS = "/ISAPI/ContentMgmt/InputProxy/channels"
ENDPOINT_IO_INPUTS = "/ISAPI/System/IO/inputs"
ENDPOINT_IO_OUTPUTS = "/ISAPI/System/IO/outputs"
ENDPOINT_EVENT_NOTIFICATION = "/ISAPI/Event/notification/httpHosts"
ENDPOINT_HOLIDAYS = "/ISAPI/System/Holidays"
ENDPOINT_IO_STATUS = "/ISAPI/System/IO/status"
ENDPOINT_IO_PROXY_INPUTS = "/ISAPI/ContentMgmt/IOProxy/inputs"
ENDPOINT_IO_PROXY_OUTPUTS = "/ISAPI/ContentMgmt/IOProxy/outputs"
ENDPOINT_IO_PROXY_STATUS = "/ISAPI/ContentMgmt/IOProxy/status"
ENDPOINT_REBOOT = "/ISAPI/System/reboot"
ENDPOINT_EVENT_TRIGGERS = "/ISAPI/Event/triggers"
ENDPOINT_SMART_CAPABILITIES = "/ISAPI/Smart/capabilities"
ENDPOINT_IMAGE_CHANNEL = "/ISAPI/Image/channels/{channel}"
ENDPOINT_IMAGE_CHANNELS = "/ISAPI/Image/channels"
# Image settings of the cameras attached to an NVR are reached through the NVR.
ENDPOINT_IMAGE_PROXY_CHANNEL = "/ISAPI/ContentMgmt/ImageProxy/channels/{channel}"
ENDPOINT_IMAGE_PROXY_CHANNELS = "/ISAPI/ContentMgmt/ImageProxy/channels"

# Event detection endpoints
EVENT_ENDPOINTS: Dict[str, str] = {
    "motionDetection": "/ISAPI/System/Video/inputs/channels/{channel}/motionDetection",
    "lineDetection": "/ISAPI/Smart/LineDetection/{channel}",
    "fieldDetection": "/ISAPI/Smart/FieldDetection/{channel}",
    "regionEntrance": "/ISAPI/Smart/RegionEntrance/{channel}",
    "regionExiting": "/ISAPI/Smart/RegionExiting/{channel}",
    "tamperDetection": "/ISAPI/System/Video/inputs/channels/{channel}/tamperDetection",
    "sceneChangeDetection": "/ISAPI/Smart/SceneChangeDetection/{channel}",
    "videoLoss": "/ISAPI/System/Video/inputs/channels/{channel}/videoLoss",
    "PIR": "/ISAPI/WLAlarm/PIR",
    "faceDetection": "/ISAPI/Smart/FaceDetect/{channel}",
}

# The detections of a video channel that can be turned on and off, by their
# names in EVENT_ENDPOINTS. Each document has an ``enabled`` flag right below
# its root; the regions or lines inside it have their own, left alone.
DETECTIONS: Tuple[str, ...] = (
    "motionDetection",
    "lineDetection",
    "fieldDetection",
    "regionEntrance",
    "regionExiting",
    "tamperDetection",
    "sceneChangeDetection",
    "videoLoss",
)
# What a device answers for a detection it does not have. A 403 with one of
# these is not about the credentials.
_NOT_SUPPORTED_SUB_STATUSES = frozenset({"notSupport", "invalidOperation"})
# One holiday in the raw holiday list: <holiday>, not <holidayName>.
_HOLIDAY_ELEMENT = re.compile(
    r"<(?:[\w.-]+:)?holiday\b[^>]*>.*?</(?:[\w.-]+:)?holiday\s*>", re.S
)

# Request timeout
REQUEST_TIMEOUT = 20

# How many times a write is retried after switching off a conflicting setting.
IMAGE_CONFLICT_RETRIES = 2


class HTTPMethod(Enum):
    """HTTP methods."""

    GET = "GET"
    PUT = "PUT"
    POST = "POST"
    DELETE = "DELETE"


class ISAPIError(Exception):
    """Base ISAPI error.

    ``status_code`` and ``sub_status`` carry the HTTP status and the device's
    ``subStatusCode`` (e.g. ``notSupport``) when the error came from a response.

    ``also_changed`` is only filled in by the image setting methods that resolve
    conflicts (:meth:`ISAPIClient.set_image_setting` and
    :meth:`ISAPIClient.set_image_linked_setting`). It holds the settings that were
    switched off to make room when a later request failed, as
    ``{path: new value}``, the same as ``ImageWriteResult.also_changed``. The
    device is in that state whether or not the caller knows about it. It also
    holds the settings of a switch-off request that raised itself, a timeout for
    example: the device may have applied it. Any other exception raised once one
    is listed is raised as an ``ISAPIError``, so that the list is not lost.
    """

    def __init__(
        self,
        message: str = "",
        status_code: Optional[int] = None,
        sub_status: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.sub_status = sub_status or None
        self.also_changed: Dict[str, str] = {}


class ISAPIConnectionError(ISAPIError):
    """Connection error."""


class ISAPIAuthError(ISAPIError):
    """Authentication error."""


class ISAPINotFoundError(ISAPIError):
    """Resource not found error."""


class ISAPINotSupportedError(ISAPINotFoundError):
    """The device does not support the requested endpoint or feature.

    Raised for a 404 or 501, or for any error response whose body says
    ``notSupport``. Callers that only care about "not found" can keep catching
    :class:`ISAPINotFoundError`.
    """


def parse_sub_status(content: Union[str, bytes]) -> str:
    """Return the ``subStatusCode`` of a ``ResponseStatus`` body.

    Devices describe most errors in such a body (e.g. ``notSupport``). Returns
    an empty string if the body is not a ResponseStatus document (any
    namespace) or has no sub status code.
    """
    if isinstance(content, str):
        content = content.encode("utf-8")
    try:
        root = ET.fromstring(content.strip())
    except ET.ParseError:
        return ""
    if root.tag.rsplit("}", 1)[-1].lower() != "responsestatus":
        return ""
    for child in root:
        if child.tag.rsplit("}", 1)[-1] == "subStatusCode":
            return (child.text or "").strip()
    return ""


def _is_response_status(content: bytes) -> bool:
    """Whether a body is a ``ResponseStatus`` document (any namespace)."""
    try:
        root = ET.fromstring(content.strip())
    except ET.ParseError:
        return False
    return root.tag.rsplit("}", 1)[-1].lower() == "responsestatus"


def _is_true(flag: ET.Element) -> bool:
    """Read a true/false flag: ``true`` in any case, around spaces, is on."""
    return (flag.text or "").strip().lower() == "true"


def _edit_holidays(
    xml: str, wanted: Callable[[ET.Element], Optional[bool]]
) -> Tuple[str, List[str], List[str]]:
    """Set the flags of holidays in the raw holiday list, as text edits.

    ``wanted(holiday)`` gives the flag a holiday gets, or None to leave it.
    Returns the edited list, the IDs of the holidays chosen, and those of
    them without a flag (left as they are). Everything else is kept as
    read. A flag already so is left as it is, read as :func:`_is_true`.

    Raises:
        ET.ParseError: A holiday is not XML.
    """
    chosen: List[str] = []
    missing: List[str] = []
    pieces: List[str] = []
    end = 0
    for match in _HOLIDAY_ELEMENT.finditer(xml):
        item = match.group(0)
        holiday = ET.fromstring(item.encode("utf-8"))
        enabled = wanted(holiday)
        if enabled is None:
            continue
        holiday_id = _child_text(holiday, "id")
        chosen.append(holiday_id)
        flag = find_by_path(holiday, "enabled")
        if flag is None:
            missing.append(holiday_id)
            continue
        if _is_true(flag) == enabled:
            continue
        edited, not_applied = apply_image_changes(
            item, {"enabled": "true" if enabled else "false"}
        )
        if not_applied:
            missing.append(holiday_id)
            continue
        pieces.append(xml[end : match.start()])
        pieces.append(edited)
        end = match.end()
    pieces.append(xml[end:])
    return "".join(pieces), chosen, missing


@dataclass
class StorageDevice:
    """Storage device information."""

    id: str
    name: str
    status: str
    type: str
    capacity: Optional[int] = None
    free_space: Optional[int] = None
    ip_address: Optional[str] = None


@dataclass
class AlarmServerInfo:
    """Alarm server configuration."""

    protocol: str = ""
    address: str = ""
    port: int = 0
    path: str = ""


@dataclass
class StreamInfo:
    """Camera stream information."""

    id: str
    channel_id: int
    type_id: int
    name: str
    enabled: bool


@dataclass
class CameraInfo:
    """Camera information."""

    id: int
    name: str
    model: Optional[str] = None
    serial_number: Optional[str] = None
    input_port: Optional[int] = None
    streams: List["StreamInfo"] = field(default_factory=list)


def split_proxy_port_id(port_id: str) -> Tuple[int, int]:
    """Return the channel and the camera's own port of a port of an NVR's proxy.

    Its ID is the channel times 100 plus the port: 203 is port 3 of the camera
    on channel 2. Raises ValueError for an ID that is not one.
    """
    channel, port = divmod(int(port_id), 100)
    if channel < 1 or port < 1:
        raise ValueError(f"Not the ID of a port of an NVR's camera: {port_id}")
    return channel, port


def _proxy_channel(port_id: str, proxy: bool) -> Tuple[Optional[int], Optional[int]]:
    """Return the channel and port of a proxied port, or (None, None)."""
    if not proxy:
        return None, None
    try:
        return split_proxy_port_id(port_id)
    except ValueError:
        return None, None


@dataclass
class OutputPort:
    """Output port information.

    ``channel`` and ``channel_port``, for the port of a camera on an NVR's
    digital channel (``proxy=True``), are its channel and the camera's own port
    number; None for the device's own ports. The ``id`` is what the other
    methods take, for either.
    """

    id: str
    name: str
    channel: Optional[int] = None
    channel_port: Optional[int] = None


@dataclass
class InputPort:
    """Input port information.

    ``enabled`` is whether the input raises alarms, when the list gives it.
    ``channel`` and ``channel_port`` are as for :class:`OutputPort`.
    """

    id: str
    name: str
    enabled: Optional[bool] = None
    channel: Optional[int] = None
    channel_port: Optional[int] = None


@dataclass
class IOPortState:
    """The state of an alarm input or output: whether it is active now.

    ``channel`` and ``channel_port`` are as for :class:`OutputPort`.
    """

    id: str
    type: str  # "input" or "output"
    active: bool
    channel: Optional[int] = None
    channel_port: Optional[int] = None


@dataclass
class Holiday:
    """A holiday of the device: dates that the recording and arming schedules
    treat as holidays, while it is enabled.

    ``start`` and ``end`` are the dates of a holiday by date (``mode`` is
    ``date``), as the device gives them; None for one by week or by month.
    """

    id: str
    name: str
    enabled: bool
    mode: str
    start: Optional[str] = None
    end: Optional[str] = None


@dataclass
class EventState:
    """Event detection state."""

    id: str
    channel: int
    type: str
    enabled: bool


@dataclass
class DeviceCapabilities:
    """Device capabilities."""

    support_holiday_mode: bool = False
    support_alarm_server: bool = False
    support_io_outputs: bool = False
    support_io_inputs: bool = False
    support_storage: bool = False
    num_io_outputs: int = 0
    num_io_inputs: int = 0


@dataclass
class RawResponse:
    """Unparsed response from :meth:`ISAPIClient.request_raw`.

    Unlike :meth:`ISAPIClient.request`, nothing is parsed and HTTP error
    statuses are not turned into exceptions, so the caller sees the exact
    bytes the device sent (including the ``ResponseStatus`` body that
    accompanies most ISAPI errors).
    """

    status_code: int
    content: bytes
    headers: Mapping[str, str] = field(default_factory=CaseInsensitiveDict)

    @property
    def ok(self) -> bool:
        """Return True for a 2xx status."""
        return 200 <= self.status_code < 300

    @property
    def text(self) -> str:
        """Return the body decoded as UTF-8 (undecodable bytes replaced)."""
        return self.content.decode("utf-8", errors="replace")


def _single_feature(
    changes: Dict[str, str]
) -> Optional[Tuple[str, Dict[str, str]]]:
    """Split changes that all belong to one top-level element.

    Returns ``(feature, {path inside the feature: value})``, for example
    ``("BLC", {"enabled": "false", "BLCMode": "CLOSE"})``, or None if the
    changes span several features or include a top-level element.
    """
    features = set()
    sub_changes: Dict[str, str] = {}
    for path, value in changes.items():
        top, _, rest = path.partition("/")
        if not top or not rest:
            return None
        features.add(top)
        sub_changes[rest] = value
    if len(features) != 1:
        return None
    return features.pop(), sub_changes


class ISAPIClient:
    """Client for Hikvision ISAPI.

    Provides synchronous access to Hikvision device ISAPI endpoints.
    """

    def __init__(
        self,
        host: str,
        port: int = 80,
        username: str = "",
        password: str = "",
        ssl: bool = False,
        verify_ssl: bool = True,
        rtsp_port: int = 554,
        request_guard: Optional[Callable[[], None]] = None,
    ) -> None:
        """Initialize the ISAPI client.

        Args:
            host: Device hostname or IP address.
            port: HTTP port (default 80).
            username: Authentication username.
            password: Authentication password.
            ssl: Use HTTPS if True.
            verify_ssl: Verify SSL certificates.
            rtsp_port: RTSP port for streaming (default 554).
            request_guard: Called before every HTTP request the client
                sends, with the credentials, including those inside one
                method (``get_image_settings()`` sends two) and the check
                for Digest authentication. If it raises, the request is not
                sent and the exception reaches the caller. See
                :attr:`request_guard`.
        """
        # Parse the host to extract clean hostname and handle URLs with scheme/port
        protocol = "https" if ssl else "http"
        parsed = urlparse(host if '://' in str(host) else f'{protocol}://{host}')
        self.host = parsed.hostname or host
        self.port = parsed.port or port
        self.username = username
        self.password = password
        self.ssl = ssl
        self.verify_ssl = verify_ssl
        self.rtsp_port = rtsp_port

        self.base_url = urlunparse((
            protocol, f'{self.host}:{self.port}', '', '', '', ''
        ))

        self._session = requests.Session()
        self._session.verify = verify_ssl
        self._auth: Optional[Union[HTTPBasicAuth, HTTPDigestAuth]] = None
        # Called before each request; can be set or cleared at any time.
        #
        # For a caller that learns elsewhere that the device rejects the
        # credentials, for example from the alert stream of HikCamera, which
        # has its own connection: the guard raises then, such as
        # ``ISAPIAuthError("...", 401)``, so that no request already under way
        # sends the rejected password again. Repeated failed logins can lock
        # the account. Raise an ISAPIError, or a subclass, so that callers
        # handle it as they handle errors from the device.
        self.request_guard: Optional[Callable[[], None]] = request_guard
        self._device_info: Dict[str, Any] = {}
        self._capabilities: Optional[DeviceCapabilities] = None

    def _detect_auth_method(self) -> None:
        """Detect the authentication method (Basic or Digest)."""
        if self._auth is not None:
            return

        # Try digest auth first (more common for Hikvision)
        digest_auth = self._check_digest_auth()
        if digest_auth is not None:
            self._auth = digest_auth
            return

        # Fall back to basic auth
        self._auth = HTTPBasicAuth(self.username, self.password)

    def _check_request_guard(self) -> None:
        """Call the request guard, if any: it raises to stop the request."""
        if self.request_guard is not None:
            self.request_guard()

    def _check_digest_auth(self) -> Optional[HTTPDigestAuth]:
        """Return Digest authentication if the device accepts it, else None."""
        url = f"{self.base_url}{ENDPOINT_DEVICE_INFO}"
        digest_auth = HTTPDigestAuth(self.username, self.password)
        # Outside the try: what the guard raises is not a failed check.
        self._check_request_guard()
        try:
            response = self._session.get(url, auth=digest_auth, timeout=REQUEST_TIMEOUT)
        except Exception:
            return None
        return digest_auth if response.status_code == 200 else None

    def _parse_xml(self, text: str) -> Dict[str, Any]:
        """Parse XML response to dictionary."""
        try:
            return xmltodict.parse(text)
        except Exception:
            return {"raw": text}

    def _unparse_xml(self, data: Dict[str, Any]) -> str:
        """Convert dictionary to XML string."""
        return xmltodict.unparse(data)

    def request(
        self,
        method: HTTPMethod,
        endpoint: str,
        data: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
    ) -> Union[Dict[str, Any], bytes]:
        """Make an ISAPI request.

        Args:
            method: HTTP method to use.
            endpoint: ISAPI endpoint path.
            data: Optional data to send (will be converted to XML).
            params: Optional query parameters.

        Returns:
            Parsed XML response as dictionary, or raw bytes for binary content.

        Raises:
            ISAPIConnectionError: Connection failed.
            ISAPIAuthError: Authentication failed.
            ISAPINotFoundError: Endpoint not found.
            ISAPIError: Other request errors.
        """
        self._detect_auth_method()

        url = f"{self.base_url}{endpoint}"

        self._check_request_guard()
        try:
            if method == HTTPMethod.GET:
                response = self._session.get(
                    url, auth=self._auth, params=params, timeout=REQUEST_TIMEOUT
                )
            elif method == HTTPMethod.PUT:
                xml_data = self._unparse_xml(data) if data else None
                response = self._session.put(
                    url,
                    auth=self._auth,
                    data=xml_data,
                    headers={"Content-Type": "application/xml"},
                    timeout=REQUEST_TIMEOUT,
                )
            elif method == HTTPMethod.POST:
                xml_data = self._unparse_xml(data) if data else None
                response = self._session.post(
                    url,
                    auth=self._auth,
                    data=xml_data,
                    headers={"Content-Type": "application/xml"},
                    timeout=REQUEST_TIMEOUT,
                )
            elif method == HTTPMethod.DELETE:
                response = self._session.delete(
                    url, auth=self._auth, timeout=REQUEST_TIMEOUT
                )
            else:
                response = self._session.request(
                    method.value, url, auth=self._auth, timeout=REQUEST_TIMEOUT
                )

        except requests.exceptions.ConnectionError as err:
            raise ISAPIConnectionError(f"Cannot connect to {self.host}") from err
        except requests.exceptions.Timeout as err:
            raise ISAPIConnectionError(f"Timeout connecting to {self.host}") from err
        except requests.exceptions.RequestException as err:
            raise ISAPIConnectionError(f"Request failed: {err}") from err

        if response.status_code == 401:
            raise ISAPIAuthError("Invalid credentials", 401)
        if response.status_code == 403:
            raise ISAPIAuthError("Insufficient permissions", 403)
        if response.status_code == 404:
            raise ISAPINotFoundError(f"Endpoint not found: {endpoint}", 404)
        if response.status_code >= 400:
            raise ISAPIError(
                f"Request failed with status {response.status_code}",
                response.status_code,
            )

        content_type = response.headers.get("content-type", "")
        if "image" in content_type or "octet-stream" in content_type:
            return response.content

        return self._parse_xml(response.text)

    def get_device_info(self) -> Dict[str, Any]:
        """Get device information.

        The answer is kept, for the other device getters too, once it is a
        real ``DeviceInfo`` document. Anything else is not kept, so the next
        call asks again: an error (a 404 too: some devices answer it while
        their web server starts), or a reply without a ``DeviceInfo``
        element, such as an HTML page or a cut-off body from a device that
        is still booting, which gives an empty dict.

        Raises:
            ISAPIConnectionError: Connection failed.
            ISAPIAuthError: 401, or not permitted (403).
            ISAPINotFoundError: 404.
            ISAPIError: Other errors.
        """
        if not self._device_info:
            response = self.request(HTTPMethod.GET, ENDPOINT_DEVICE_INFO)
            info = response.get("DeviceInfo") if isinstance(response, dict) else None
            if not isinstance(info, dict):
                return {}
            self._device_info = info
        return self._device_info

    def get_device_serial(self) -> str:
        """Get device serial number."""
        info = self.get_device_info()
        return info.get("serialNumber", "")

    def get_device_name(self) -> str:
        """Get device name."""
        info = self.get_device_info()
        return info.get("deviceName", "")

    def get_device_model(self) -> str:
        """Get device model."""
        info = self.get_device_info()
        return info.get("model", "")

    def get_device_type(self) -> str:
        """Get device type (e.g., NVR, DVR, IPCamera)."""
        info = self.get_device_info()
        return info.get("deviceType", "Camera")

    def get_firmware_version(self) -> str:
        """Get device firmware version."""
        info = self.get_device_info()
        return info.get("firmwareVersion", "")

    def get_capabilities(self) -> DeviceCapabilities:
        """Get device capabilities."""
        if self._capabilities is not None:
            return self._capabilities

        capabilities = DeviceCapabilities()

        # Check for holiday mode support
        try:
            self.request(HTTPMethod.GET, ENDPOINT_HOLIDAYS)
            capabilities.support_holiday_mode = True
        except (ISAPINotFoundError, ISAPIError):
            pass

        # Check for alarm server support
        try:
            self.request(HTTPMethod.GET, ENDPOINT_EVENT_NOTIFICATION)
            capabilities.support_alarm_server = True
        except (ISAPINotFoundError, ISAPIError):
            pass

        # Check for IO outputs
        try:
            response = self.request(HTTPMethod.GET, ENDPOINT_IO_OUTPUTS)
            outputs = response.get("IOOutputPortList", {}).get("IOOutputPort", [])
            if isinstance(outputs, dict):
                outputs = [outputs]
            capabilities.support_io_outputs = len(outputs) > 0
            capabilities.num_io_outputs = len(outputs)
        except (ISAPINotFoundError, ISAPIError):
            pass

        # Check for IO inputs
        try:
            response = self.request(HTTPMethod.GET, ENDPOINT_IO_INPUTS)
            inputs = response.get("IOInputPortList", {}).get("IOInputPort", [])
            if isinstance(inputs, dict):
                inputs = [inputs]
            capabilities.support_io_inputs = len(inputs) > 0
            capabilities.num_io_inputs = len(inputs)
        except (ISAPINotFoundError, ISAPIError):
            pass

        # Check for storage
        try:
            self.request(HTTPMethod.GET, ENDPOINT_STORAGE)
            capabilities.support_storage = True
        except (ISAPINotFoundError, ISAPIError):
            pass

        self._capabilities = capabilities
        return capabilities

    def get_storage_devices(self) -> List[StorageDevice]:
        """Get storage device information."""
        try:
            response = self.request(HTTPMethod.GET, ENDPOINT_STORAGE)
        except ISAPINotFoundError:
            return []

        devices = []
        storage_list = response.get("storage") or {}

        # Handle HDD list
        hdd_list = (storage_list.get("hddList") or {}).get("hdd", [])
        if isinstance(hdd_list, dict):
            hdd_list = [hdd_list]

        for hdd in hdd_list:
            devices.append(
                StorageDevice(
                    id=hdd.get("id", ""),
                    name=hdd.get("hddName", f"HDD {hdd.get('id', '')}"),
                    status=hdd.get("status", "unknown"),
                    type="HDD",
                    capacity=self._parse_capacity(hdd.get("capacity")),
                    free_space=self._parse_capacity(hdd.get("freeSpace")),
                )
            )

        # Handle NAS list
        nas_list = (storage_list.get("nasList") or {}).get("nas", [])
        if isinstance(nas_list, dict):
            nas_list = [nas_list]

        for nas in nas_list:
            devices.append(
                StorageDevice(
                    id=nas.get("id", ""),
                    name=nas.get("nasName", f"NAS {nas.get('id', '')}"),
                    status=nas.get("status", "unknown"),
                    type="NAS",
                    capacity=self._parse_capacity(nas.get("capacity")),
                    free_space=self._parse_capacity(nas.get("freeSpace")),
                    ip_address=nas.get("ipAddress"),
                )
            )

        return devices

    def _parse_capacity(self, value: Optional[str]) -> Optional[int]:
        """Parse capacity value to bytes.

        Hikvision returns storage values in MB, convert to bytes.
        """
        if value is None:
            return None
        try:
            return int(value) * 1024 * 1024
        except (ValueError, TypeError):
            return None

    def get_alarm_server_info(self) -> AlarmServerInfo:
        """Get alarm server configuration."""
        try:
            response = self.request(HTTPMethod.GET, ENDPOINT_EVENT_NOTIFICATION)
        except ISAPINotFoundError:
            return AlarmServerInfo()

        hosts = response.get("HttpHostNotificationList", {}).get(
            "HttpHostNotification", []
        )
        if isinstance(hosts, dict):
            hosts = [hosts]

        if not hosts:
            return AlarmServerInfo()

        host = hosts[0]
        return AlarmServerInfo(
            protocol=host.get("protocolType", ""),
            address=host.get("ipAddress", host.get("hostName", "")),
            port=int(host.get("portNo", 0)),
            path=host.get("url", ""),
        )

    def get_streaming_channels(self) -> List[StreamInfo]:
        """Get streaming channel information."""
        # Try standard streaming channels endpoint first
        try:
            response = self.request(HTTPMethod.GET, ENDPOINT_STREAMING_CHANNELS)
            channels = response.get("StreamingChannelList", {}).get(
                "StreamingChannel", []
            )
            if isinstance(channels, dict):
                channels = [channels]

            streams = []
            for channel in channels:
                channel_id = channel.get("id", "")
                try:
                    full_id = int(channel_id)
                    cam_id = full_id // 100
                    stream_type = full_id % 100
                except (ValueError, TypeError):
                    continue

                streams.append(
                    StreamInfo(
                        id=channel_id,
                        channel_id=cam_id,
                        type_id=stream_type,
                        name=channel.get("channelName", f"Channel {cam_id}"),
                        enabled=channel.get("enabled", "true").lower() == "true",
                    )
                )

            if streams:
                return streams
        except (ISAPINotFoundError, ISAPIError):
            pass

        # Try NVR input proxy channels endpoint
        try:
            response = self.request(HTTPMethod.GET, ENDPOINT_INPUT_PROXY_CHANNELS)
            channels = response.get("InputProxyChannelList", {}).get(
                "InputProxyChannel", []
            )
            if isinstance(channels, dict):
                channels = [channels]

            streams = []
            for channel in channels:
                try:
                    channel_id = int(channel.get("id", 0))
                except (ValueError, TypeError):
                    continue

                channel_name = channel.get("name", f"Channel {channel_id}")
                # Create main stream (type 1) for each NVR channel
                streams.append(
                    StreamInfo(
                        id=f"{channel_id}01",
                        channel_id=channel_id,
                        type_id=1,
                        name=channel_name,
                        enabled=True,
                    )
                )
                # Create sub stream (type 2) for each NVR channel
                streams.append(
                    StreamInfo(
                        id=f"{channel_id}02",
                        channel_id=channel_id,
                        type_id=2,
                        name=channel_name,
                        enabled=True,
                    )
                )

            return streams
        except (ISAPINotFoundError, ISAPIError):
            return []

    def get_cameras(self) -> List[CameraInfo]:
        """Get camera information with streams."""
        streams = self.get_streaming_channels()

        cameras_dict: Dict[int, CameraInfo] = {}
        for stream in streams:
            if stream.channel_id not in cameras_dict:
                cameras_dict[stream.channel_id] = CameraInfo(
                    id=stream.channel_id,
                    name=stream.name,
                    streams=[],
                )
            cameras_dict[stream.channel_id].streams.append(stream)

        return list(cameras_dict.values())

    def _io_ports(self, endpoint: str, tag: str) -> List[ET.Element]:
        """Return the ports of a port list; none if the device has no such
        ports. A port without an ID is left out."""
        try:
            root = self._get_supported_root(endpoint)
        except ISAPINotSupportedError:
            return []
        return [
            port
            for port in root
            if _strip_ns(port.tag) == tag and _child_text(port, "id")
        ]

    def get_output_ports(self, proxy: bool = False) -> List[OutputPort]:
        """Get the alarm outputs; none if the device has none.

        With ``proxy=True``, those of the cameras on an NVR's digital
        channels (``/ISAPI/ContentMgmt/IOProxy/outputs``). Their IDs are the
        channel times 100 plus the camera's own port: 203 for port 3 of the
        camera on channel 2 (``channel`` 2, ``channel_port`` 3). They are used
        as is with the per-port methods, which go through ``/ISAPI/System/IO``:
        the NVR guide gives these IDs for ``/ISAPI/System/IO/inputs/<ID>``, and
        IOProxy has no per-port endpoints, only the lists and the status.

        Raises:
            ISAPIConnectionError: Connection failed.
            ISAPIAuthError: 401, or not permitted.
            ISAPIError: Other errors, or a list that is not XML.
        """
        endpoint, tag = (
            (ENDPOINT_IO_PROXY_OUTPUTS, "IOProxyOutputPort")
            if proxy
            else (ENDPOINT_IO_OUTPUTS, "IOOutputPort")
        )
        ports = []
        for port in self._io_ports(endpoint, tag):
            port_id = _child_text(port, "id")
            name = _child_text(port, "name") or _child_text(port, "outputName")
            channel, channel_port = _proxy_channel(port_id, proxy)
            ports.append(
                OutputPort(
                    id=port_id,
                    name=name or f"Output {port_id}",
                    channel=channel,
                    channel_port=channel_port,
                )
            )
        return ports

    def get_input_ports(self, proxy: bool = False) -> List[InputPort]:
        """Get the alarm inputs, and whether each raises alarms; none if the
        device has none.

        With ``proxy=True``, those of the cameras on an NVR's digital
        channels (``/ISAPI/ContentMgmt/IOProxy/inputs``), with IDs as for
        :meth:`get_output_ports`. They are read and set through
        :meth:`get_input_enabled` and :meth:`set_input_enabled` with that ID.

        Raises:
            ISAPIConnectionError: Connection failed.
            ISAPIAuthError: 401, or not permitted.
            ISAPIError: Other errors, or a list that is not XML.
        """
        endpoint, tag = (
            (ENDPOINT_IO_PROXY_INPUTS, "IOProxyInputPort")
            if proxy
            else (ENDPOINT_IO_INPUTS, "IOInputPort")
        )
        ports = []
        for port in self._io_ports(endpoint, tag):
            port_id = _child_text(port, "id")
            name = _child_text(port, "name") or _child_text(port, "inputName")
            enabled = _child_text(port, "enabled").lower()
            channel, channel_port = _proxy_channel(port_id, proxy)
            ports.append(
                InputPort(
                    id=port_id,
                    name=name or f"Input {port_id}",
                    enabled={"true": True, "false": False}.get(enabled),
                    channel=channel,
                    channel_port=channel_port,
                )
            )
        return ports

    def get_io_status(self, proxy: bool = False) -> List[IOPortState]:
        """Get whether each alarm input and output is active, in one request.

        ``/ISAPI/System/IO/status``; with ``proxy=True`` the ports of the
        cameras on an NVR's digital channels (``/ISAPI/ContentMgmt/IOProxy/status``).

        Raises:
            ISAPIConnectionError: Connection failed.
            ISAPIAuthError: 401, or not permitted.
            ISAPINotSupportedError: The device does not give it.
            ISAPIError: Other errors, or a list that is not XML.
        """
        endpoint = ENDPOINT_IO_PROXY_STATUS if proxy else ENDPOINT_IO_STATUS
        states = []
        for status in self._get_supported_root(endpoint):
            if _strip_ns(status.tag) != "IOPortStatus":
                continue
            port_id = _child_text(status, "ioPortID")
            if not port_id:
                continue
            channel, channel_port = _proxy_channel(port_id, proxy)
            states.append(
                IOPortState(
                    id=port_id,
                    type=_child_text(status, "ioPortType").lower(),
                    active=_child_text(status, "ioState").lower() == "active",
                    channel=channel,
                    channel_port=channel_port,
                )
            )
        return states

    @staticmethod
    def _port_endpoint(base: str, port_id: str, suffix: str = "") -> str:
        # The ID is one path segment, whatever the caller passes.
        return f"{base}/{quote(str(port_id), safe='')}{suffix}"

    def get_output_active(self, output_id: str) -> bool:
        """Return whether an alarm output is active.

        Also for the port of a camera on an NVR, by its proxy ID (see
        :meth:`get_output_ports`).

        Raises:
            ISAPIConnectionError: Connection failed.
            ISAPIAuthError: 401, or not permitted.
            ISAPINotSupportedError: The device does not have it.
            ISAPIError: Other errors, or a status without its state.
        """
        return self._port_active(ENDPOINT_IO_OUTPUTS, output_id)

    def get_input_active(self, input_id: str) -> bool:
        """Return whether an alarm input is active now: its signal is on.

        Also for the port of a camera on an NVR, by its proxy ID (see
        :meth:`get_output_ports`).

        Raises:
            ISAPIConnectionError: Connection failed.
            ISAPIAuthError: 401, or not permitted.
            ISAPINotSupportedError: The device does not have it.
            ISAPIError: Other errors, or a status without its state.
        """
        return self._port_active(ENDPOINT_IO_INPUTS, input_id)

    def _port_active(self, base: str, port_id: str) -> bool:
        endpoint = self._port_endpoint(base, port_id, "/status")
        state = find_by_path(self._get_supported_root(endpoint), "ioState")
        if state is None:
            raise ISAPIError(f"No ioState in {endpoint}")
        return (state.text or "").strip().lower() == "active"

    def set_output_active(self, output_id: str, active: bool) -> ImageWriteResult:
        """Make an alarm output active or inactive.

        An output set to pulse on the device goes back by itself once its
        pulse ends. Also for the port of a camera on an NVR, by its proxy ID
        (see :meth:`get_output_ports`). A 2xx is a success, unless its body
        is a ``ResponseStatus`` that says otherwise.

        Raises:
            ISAPIConnectionError: Connection failed.
            ISAPIAuthError: 401, or a 403 other than ``notSupport`` or
                ``invalidOperation`` (not permitted).
        """
        endpoint = self._port_endpoint(ENDPOINT_IO_OUTPUTS, output_id, "/trigger")
        body = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<IOPortData version="2.0" xmlns="http://www.isapi.org/ver20/XMLSchema">'
            f"<outputState>{'high' if active else 'low'}</outputState>"
            "</IOPortData>"
        )
        return self._put_supported_xml(endpoint, body)

    def get_input_enabled(self, input_id: str) -> bool:
        """Return whether an alarm input is enabled: whether it raises alarms.

        Also for the port of a camera on an NVR, by its proxy ID (see
        :meth:`get_output_ports`).

        Raises:
            ISAPIConnectionError: Connection failed.
            ISAPIAuthError: 401, or not permitted.
            ISAPINotSupportedError: The device does not have it.
            ISAPIError: Other errors, or a port without the flag.
        """
        return self._read_flag(
            self._port_endpoint(ENDPOINT_IO_INPUTS, input_id), "enabled"
        )

    def set_input_enabled(self, input_id: str, enabled: bool) -> ImageWriteResult:
        """Enable or disable an alarm input.

        Only its ``enabled`` flag is changed: the rest of the port, such as
        its name and how it triggers, is sent back as read. Also for the port
        of a camera on an NVR, by its proxy ID (see :meth:`get_output_ports`).

        Raises:
            ISAPIConnectionError: Connection failed.
            ISAPIAuthError: 401, or a 403 other than ``notSupport`` or
                ``invalidOperation`` (not permitted), to the read or the
                write.
            ISAPINotSupportedError: The device does not have it.
            ISAPIError: The port could not be read or parsed.
        """
        return self._write_flag(
            self._port_endpoint(ENDPOINT_IO_INPUTS, input_id), "enabled", enabled
        )

    def get_holidays(self) -> List[Holiday]:
        """Get the holidays of the device; none if it has none.

        Each one is a set of dates that the recording and arming schedules
        treat as holidays while it is enabled.

        Raises:
            ISAPIConnectionError: Connection failed.
            ISAPIAuthError: 401, or not permitted.
            ISAPIError: Other errors, or a list that is not XML.
        """
        try:
            root = self._get_supported_root(ENDPOINT_HOLIDAYS)
        except ISAPINotSupportedError:
            return []
        holidays = []
        for holiday in root:
            if _strip_ns(holiday.tag) != "holiday":
                continue
            holiday_id = _child_text(holiday, "id")
            if not holiday_id:
                continue
            mode = _child_text(holiday, "holidayMode")
            dates = find_by_path(holiday, "holidayDate")
            holidays.append(
                Holiday(
                    id=holiday_id,
                    name=_child_text(holiday, "holidayName") or f"Holiday {holiday_id}",
                    enabled=_child_text(holiday, "enabled").lower() == "true",
                    mode=mode,
                    start=(
                        _child_text(dates, "startDate") or None
                        if dates is not None and mode == "date"
                        else None
                    ),
                    end=(
                        _child_text(dates, "endDate") or None
                        if dates is not None and mode == "date"
                        else None
                    ),
                )
            )
        return holidays

    def set_holiday_enabled(
        self, holiday_id: Union[int, str], enabled: bool
    ) -> ImageWriteResult:
        """Enable or disable one holiday of the device.

        The holiday list is read and sent back with only that holiday's flag
        changed (the ID is compared as text, so ``1`` and ``"1"`` are the same
        holiday): one GET, and one PUT unless it is already so. The rest is
        sent back as read. A holiday that is not in the list, or that has no
        flag, gives ``pathNotFound``.

        Raises:
            ISAPIConnectionError: Connection failed.
            ISAPIAuthError: 401, or a 403 other than ``notSupport`` or
                ``invalidOperation`` (not permitted), to the read or the
                write.
            ISAPINotSupportedError: The device has no holidays.
            ISAPIError: A document could not be read or parsed.
        """
        original = self._get_supported_xml(ENDPOINT_HOLIDAYS)
        target = str(holiday_id).strip()
        try:
            edited, chosen, missing = _edit_holidays(
                original,
                lambda holiday: enabled if _child_text(holiday, "id") == target else None,
            )
        except ET.ParseError as err:
            raise ISAPIError(f"Invalid XML from {ENDPOINT_HOLIDAYS}: {err}") from err
        if not chosen or missing:
            return ImageWriteResult(False, 0, "pathNotFound")
        if edited == original:
            return ImageWriteResult(True, 200, "ok")
        return self._put_supported_xml(ENDPOINT_HOLIDAYS, edited)

    def get_output_state(self, output_id: str) -> bool:
        """Get output port state.

        False when it cannot be read, also when the user may not read it
        (403). Only rejected credentials (401) raise :class:`ISAPIAuthError`.
        """
        try:
            return self.get_output_active(output_id)
        except ISAPIError as err:
            if isinstance(err, ISAPIAuthError) and err.status_code == 401:
                raise
            return False

    def set_output_state(self, output_id: str, state: bool) -> None:
        """Set output port state; raises ISAPIError if the device refuses."""
        result = self.set_output_active(output_id, state)
        if not result.success:
            raise ISAPIError(
                f"Cannot set output {output_id}: {result.sub_status}",
                result.status_code,
                result.sub_status,
            )

    def get_holiday_mode_enabled(self) -> bool:
        """Get holiday mode status: whether any holiday is enabled.

        False when it cannot be read, also when the user may not read it
        (403). Only rejected credentials (401) raise :class:`ISAPIAuthError`.
        """
        try:
            return any(holiday.enabled for holiday in self.get_holidays())
        except ISAPIError as err:
            if isinstance(err, ISAPIAuthError) and err.status_code == 401:
                raise
            return False

    def set_holiday_mode_enabled(self, enabled: bool) -> None:
        """Set holiday mode status: enable or disable the first holiday.

        As before, only the first holiday of the list changes; the others are
        left as they are, so :meth:`get_holiday_mode_enabled` (any holiday
        enabled) can still read True after ``False``.
        :meth:`set_holiday_enabled` sets any one holiday.

        One GET of the list, and one PUT with only that flag changed and the
        rest sent back as read. Nothing is sent when it is already so, when
        the first holiday has no flag, or when the device has no holidays.

        Raises:
            ISAPIConnectionError: Connection failed.
            ISAPIAuthError: 401, or a 403 for lack of permission.
            ISAPIError: The device refused the change, or the list could not
                be read or parsed.
        """
        try:
            original = self._get_supported_xml(ENDPOINT_HOLIDAYS)
        except ISAPINotSupportedError:
            return

        seen: List[ET.Element] = []

        def wanted(holiday: ET.Element) -> Optional[bool]:
            seen.append(holiday)
            return enabled if len(seen) == 1 else None

        try:
            edited, _, _ = _edit_holidays(original, wanted)
        except ET.ParseError as err:
            raise ISAPIError(f"Invalid XML from {ENDPOINT_HOLIDAYS}: {err}") from err
        if edited == original:
            return
        result = self._put_supported_xml(ENDPOINT_HOLIDAYS, edited)
        if not result.success:
            raise ISAPIError(
                f"Cannot set holiday mode: {result.sub_status}",
                result.status_code,
                result.sub_status,
            )

    def get_event_states(self) -> List[EventState]:
        """Get event detection states for all channels.

        A detection the device does not have, that the user may not read
        (403), or that fails otherwise, is left out. Rejected credentials
        (401) raise :class:`ISAPIAuthError`: going on would send them again for
        every detection.
        """
        states = []
        cameras = self.get_cameras()

        for camera in cameras:
            channel = camera.id
            for event_type in EVENT_ENDPOINTS:
                try:
                    enabled = self.get_detection_enabled(event_type, channel)
                except ISAPIAuthError as err:
                    if err.status_code == 401:
                        raise
                    # A restricted user missing one detection keeps the others.
                    continue
                except ISAPIError:
                    continue
                states.append(
                    EventState(
                        id=f"{event_type}_{channel}",
                        channel=channel,
                        type=event_type,
                        enabled=enabled,
                    )
                )

        return states

    def set_event_enabled(
        self, event_type: str, channel: int, enabled: bool
    ) -> None:
        """Set event detection enabled state.

        Like :meth:`set_detection_enabled`, but raises :class:`ISAPIError`
        when the device refuses the change. A 401, or a 403 for lack of
        permission, raises :class:`ISAPIAuthError`, to the read or the write.
        """
        if event_type not in EVENT_ENDPOINTS:
            raise ISAPIError(f"Unknown event type: {event_type}")
        result = self.set_detection_enabled(event_type, enabled, channel)
        if not result.success:
            raise ISAPIError(
                f"Cannot set {event_type}: {result.sub_status}",
                result.status_code,
                result.sub_status,
            )

    # ------------------------------------------------------------------
    # Detections: on and off
    # ------------------------------------------------------------------

    @staticmethod
    def _detection_endpoint(detection: str, channel: Union[int, str]) -> str:
        template = EVENT_ENDPOINTS.get(detection)
        if template is None:
            raise ValueError(f"Unknown detection: {detection}")
        # The ID is one path segment, whatever the caller passes.
        return template.format(channel=quote(str(channel), safe=""))

    def _get_supported_xml(self, endpoint: str) -> str:
        """GET a document; one the device does not have is not supported, even
        when it answers 403."""
        response = self.request_raw("GET", endpoint)
        self._raise_if_unauthorized(response)
        status = response.status_code
        sub_status = parse_sub_status(response.content)
        if not response.ok:
            if status in (404, 501) or sub_status in _NOT_SUPPORTED_SUB_STATUSES:
                raise ISAPINotSupportedError(
                    f"Not supported by the device: {endpoint}", status, sub_status
                )
            if status == 403:
                raise ISAPIAuthError("Insufficient permissions", status, sub_status)
            raise ISAPIError(
                f"Request failed with status {status}", status, sub_status
            )
        try:
            return response.content.decode("utf-8")
        except UnicodeDecodeError as err:
            raise ISAPIError(f"Invalid XML from {endpoint}: {err}") from err

    def _get_supported_root(self, endpoint: str) -> ET.Element:
        """GET and parse a document, as :meth:`_get_supported_xml` gets it."""
        try:
            return ET.fromstring(self._get_supported_xml(endpoint).encode("utf-8"))
        except ET.ParseError as err:
            raise ISAPIError(f"Invalid XML from {endpoint}: {err}") from err

    def _read_flag(self, endpoint: str, path: str) -> bool:
        """Return whether a true/false flag of a document is true."""
        flag = find_by_path(self._get_supported_root(endpoint), path)
        if flag is None:
            raise ISAPIError(f"No {path} in {endpoint}")
        return _is_true(flag)

    def _write_flag(self, endpoint: str, path: str, enabled: bool) -> ImageWriteResult:
        """Set a true/false flag of a document, and send the rest back as read.

        The flag is read as :meth:`_read_flag` reads it, and nothing is sent
        when it is already so (``TRUE`` is on). A document without the flag
        gives ``pathNotFound``, and sends nothing. The write is checked as
        :meth:`_put_supported_xml` checks it.
        """
        original = self._get_supported_xml(endpoint)
        try:
            flag = find_by_path(ET.fromstring(original.encode("utf-8")), path)
            if flag is None:
                return ImageWriteResult(False, 0, "pathNotFound")
            if _is_true(flag) == enabled:
                return ImageWriteResult(True, 200, "ok")
            edited, missing = apply_image_changes(
                original, {path: "true" if enabled else "false"}
            )
        except ET.ParseError as err:
            raise ISAPIError(f"Invalid XML from {endpoint}: {err}") from err
        if missing:
            return ImageWriteResult(False, 0, "pathNotFound")
        return self._put_supported_xml(endpoint, edited)

    def _put_supported_xml(self, endpoint: str, xml: str) -> ImageWriteResult:
        """PUT a document, and tell how the device took it.

        A 2xx is a success unless its body is a ``ResponseStatus`` that says
        otherwise: devices answer an empty body, a ``ResponseStatus``, or
        another document. A 401, or a 403 other than ``notSupport`` or
        ``invalidOperation``, raises :class:`ISAPIAuthError`, as for the read.
        Any other refusal gives its result.
        """
        response = self.request_raw("PUT", endpoint, body=xml)
        self._raise_if_unauthorized(response)
        status = response.status_code
        if 200 <= status < 300:
            if not _is_response_status(response.content):
                return ImageWriteResult(True, status, "ok")
            return replace(
                parse_response_status(response.content, 200), status_code=status
            )
        sub_status = parse_sub_status(response.content)
        if status == 403 and sub_status not in _NOT_SUPPORTED_SUB_STATUSES:
            raise ISAPIAuthError("Insufficient permissions", status, sub_status)
        return parse_response_status(response.content, status)

    def get_detection_enabled(
        self, detection: str, channel: Union[int, str] = 1
    ) -> bool:
        """Return whether a detection of a video channel is on.

        ``detection`` is one of :data:`DETECTIONS` (or another name in
        ``EVENT_ENDPOINTS``). Only the flag right below the document's root
        is read, the one the camera UI's "Enable" checkbox sets.

        Raises:
            ValueError: Unknown detection.
            ISAPIConnectionError: Connection failed.
            ISAPIAuthError: 401, or not permitted.
            ISAPINotSupportedError: The device does not have it: 404, 501,
                ``notSupport`` or ``invalidOperation``, also with a 403.
            ISAPIError: Other errors, a document that is not XML, or one
                without the flag.
        """
        return self._read_flag(self._detection_endpoint(detection, channel), "enabled")

    def set_detection_enabled(
        self, detection: str, enabled: bool, channel: Union[int, str] = 1
    ) -> ImageWriteResult:
        """Turn a detection of a video channel on or off.

        Reads the document and sends it back with only the flag right below
        its root changed: the regions, lines and other settings in it are
        kept byte for byte. Nothing is sent when it is already so, read as
        :meth:`get_detection_enabled` reads it. A document without the flag
        gives ``pathNotFound``, and sends nothing.

        A 2xx is a success, unless its body is a ``ResponseStatus`` that says
        otherwise. Any other refusal of the write, ``notSupport`` too, gives
        ``success`` False with the device's sub status.

        Raises:
            ValueError: Unknown detection.
            ISAPIConnectionError: Connection failed.
            ISAPIAuthError: 401, or a 403 other than ``notSupport`` or
                ``invalidOperation`` (not permitted), to the read or the
                write.
            ISAPINotSupportedError: The device does not have it.
            ISAPIError: The document could not be read or parsed.
        """
        return self._write_flag(
            self._detection_endpoint(detection, channel), "enabled", enabled
        )

    def get_snapshot(
        self,
        channel: int = 1,
        stream_type: int = 1,
        width: Optional[int] = None,
        height: Optional[int] = None,
    ) -> bytes:
        """Get camera snapshot.

        Args:
            channel: Camera channel number (default 1).
            stream_type: Stream type (1=main, 2=sub, default 1).
            width: Optional image width.
            height: Optional image height.

        Returns:
            Image data as bytes.
        """
        stream_id = channel * 100 + stream_type
        endpoint = f"{ENDPOINT_STREAMING_CHANNELS}/{stream_id}/picture"

        params = {}
        if width:
            params["width"] = width
        if height:
            params["height"] = height

        result = self.request(HTTPMethod.GET, endpoint, params=params or None)
        if isinstance(result, bytes):
            return result
        raise ISAPIError("Failed to get snapshot")

    def get_rtsp_url(
        self,
        channel: int = 1,
        stream_type: int = 1,
        include_credentials: bool = True,
    ) -> str:
        """Get RTSP URL for a channel.

        Args:
            channel: Camera channel number (default 1).
            stream_type: Stream type (1=main, 2=sub, default 1).
            include_credentials: Include username/password in URL.

        Returns:
            RTSP URL string.
        """
        stream_id = channel * 100 + stream_type
        protocol = "rtsps" if self.ssl else "rtsp"
        path = f"/Streaming/Channels/{stream_id}"

        if include_credentials:
            encoded_user = quote(self.username, safe='')
            encoded_pwd = quote(self.password, safe='')
            return urlunparse((
                protocol,
                f'{encoded_user}:{encoded_pwd}@{self.host}:{self.rtsp_port}',
                path, '', '', ''
            ))
        return urlunparse((
            protocol,
            f'{self.host}:{self.rtsp_port}',
            path, '', '', ''
        ))

    def reboot(self) -> None:
        """Reboot the device."""
        self.request(HTTPMethod.PUT, ENDPOINT_REBOOT)

    def request_raw(
        self,
        method: str,
        endpoint: str,
        body: Optional[Union[str, bytes]] = None,
        params: Optional[Dict[str, Any]] = None,
    ) -> RawResponse:
        """Make an ISAPI request without parsing the request or the response.

        Some devices only accept a PUT whose XML is byte-for-byte what they
        sent, apart from the edited values (for example, repeated ``xmlns``
        declarations on child elements must be preserved). Converting the
        document to a dictionary and back, as :meth:`request` does, loses
        that. This method sends ``body`` exactly as given and returns the
        response exactly as received.

        HTTP error statuses (including 401, 403 and 404) are returned in the
        :class:`RawResponse` rather than raised, because the response body
        usually carries the device's ``subStatusCode``. Only transport
        failures raise. The one exception to "returned as is" is a 401 with
        cached authentication: if the device accepts Digest authentication,
        the request is retried once with it; otherwise the 401 is returned and
        the cached authentication is kept. The response headers are case-insensitive, as in
        ``requests``.

        Args:
            method: HTTP method (GET, PUT, POST, DELETE).
            endpoint: ISAPI endpoint path.
            body: Optional request body, sent as ``application/xml``. A
                ``str`` is encoded as UTF-8.
            params: Optional query parameters.

        Returns:
            The unparsed response.

        Raises:
            ISAPIConnectionError: Connection failed or timed out.
        """
        http_method = HTTPMethod(method.upper()).value
        data = body.encode("utf-8") if isinstance(body, str) else body
        headers = {"Content-Type": "application/xml"} if data is not None else None

        just_detected = self._auth is None
        self._detect_auth_method()
        response = self._send_raw(http_method, endpoint, data, params, headers)
        if response.status_code == requests.codes.unauthorized and not just_detected:
            # Detection falls back to Basic after any failure, so a temporary
            # one can leave the client on Basic for good. Switch to Digest only
            # if the device accepts it, so a working method is never replaced
            # (for example while the device is locked out after failed logins).
            # Skipped when detection has just checked Digest for this request.
            digest_auth = self._check_digest_auth()
            if digest_auth is not None:
                self._auth = digest_auth
                response = self._send_raw(http_method, endpoint, data, params, headers)

        return RawResponse(
            status_code=response.status_code,
            content=response.content,
            headers=CaseInsensitiveDict(response.headers),
        )

    def _send_raw(
        self,
        http_method: str,
        endpoint: str,
        data: Optional[bytes],
        params: Optional[Dict[str, Any]],
        headers: Optional[Dict[str, str]],
    ) -> requests.Response:
        """Send one request with the current authentication."""
        self._check_request_guard()
        try:
            return self._session.request(
                http_method,
                f"{self.base_url}{endpoint}",
                auth=self._auth,
                params=params,
                data=data,
                headers=headers,
                timeout=REQUEST_TIMEOUT,
            )
        except requests.exceptions.ConnectionError as err:
            raise ISAPIConnectionError(f"Cannot connect to {self.host}") from err
        except requests.exceptions.Timeout as err:
            raise ISAPIConnectionError(f"Timeout connecting to {self.host}") from err
        except requests.exceptions.RequestException as err:
            raise ISAPIConnectionError(f"Request failed: {err}") from err

    @staticmethod
    def _raise_if_unauthorized(response: RawResponse) -> None:
        """Raise :class:`ISAPIAuthError` for a 401, whatever the body says.

        Reads and writes both use this, so a caller can tell rejected
        credentials (to start reauthentication) from any other failure. The
        body of a 401 is often an HTML page, not a ``ResponseStatus``.
        """
        if response.status_code == 401:
            raise ISAPIAuthError(
                "Invalid credentials", 401, parse_sub_status(response.content)
            )

    def _get_raw_ok(self, endpoint: str) -> bytes:
        """GET an endpoint unparsed, raising a specific ISAPI error on failure.

        Raises:
            ISAPIAuthError: 401, or 403 that is not a "not supported" reply.
            ISAPINotSupportedError: 404, 501, or a body saying ``notSupport``.
            ISAPIError: Any other error status.
        """
        response = self.request_raw("GET", endpoint)
        if response.ok:
            return response.content

        self._raise_if_unauthorized(response)
        status = response.status_code
        sub_status = parse_sub_status(response.content)
        if sub_status == "notSupport" or status in (404, 501):
            raise ISAPINotSupportedError(
                f"Not supported by the device: {endpoint}", status, sub_status
            )
        if status == 403:
            raise ISAPIAuthError("Insufficient permissions", status, sub_status)
        raise ISAPIError(f"Request failed with status {status}", status, sub_status)

    @staticmethod
    def _image_endpoint(channel: Union[int, str], proxy: bool) -> str:
        template = ENDPOINT_IMAGE_PROXY_CHANNEL if proxy else ENDPOINT_IMAGE_CHANNEL
        # The ID is one path segment, whatever the caller passes.
        return template.format(channel=quote(str(channel), safe=""))

    def get_image_channels(self, proxy: bool = False) -> List[ImageChannelInfo]:
        """List the channel IDs with image settings.

        Use the returned IDs as the ``channel`` argument of the other image
        methods.

        Args:
            proxy: False for a camera (``/ISAPI/Image/channels``); True for an
                NVR, listing its attached cameras
                (``/ISAPI/ContentMgmt/ImageProxy/channels``).

        Raises:
            ISAPIConnectionError: Connection failed.
            ISAPIAuthError: 401, or not permitted.
            ISAPINotFoundError: The device does not offer the endpoint.
            ISAPIError: Other request errors, or an unparsable response.
        """
        endpoint = ENDPOINT_IMAGE_PROXY_CHANNELS if proxy else ENDPOINT_IMAGE_CHANNELS
        content = self._get_raw_ok(endpoint)
        try:
            return parse_image_channels(content)
        except ET.ParseError as err:
            raise ISAPIError(f"Invalid image channel list XML: {err}") from err

    def get_image_settings(
        self, channel: Union[int, str] = 1, proxy: bool = False
    ) -> List[ImageSetting]:
        """Discover the image settings a channel supports with their current
        values.

        Reads ``/ISAPI/Image/channels/<channel>/capabilities`` and
        ``/ISAPI/Image/channels/<channel>``; with ``proxy=True`` (an NVR and
        one of its attached cameras) the same documents under
        ``/ISAPI/ContentMgmt/ImageProxy/channels/<channel>``. If the device
        has no current values endpoint (404), the defaults in the
        capabilities document are used instead. See :mod:`pyhik.image`.

        Raises:
            ISAPIConnectionError: Connection failed.
            ISAPIAuthError: Authentication failed or not permitted.
            ISAPINotFoundError: The device has no image capabilities endpoint.
            ISAPIError: Other request errors, or an unparsable response.
        """
        endpoint = self._image_endpoint(channel, proxy)
        capabilities = self._get_raw_ok(f"{endpoint}/capabilities")
        try:
            values: Optional[bytes] = self._get_raw_ok(endpoint)
        except ISAPINotFoundError:
            values = None
        try:
            return parse_image_capabilities(capabilities, values)
        except ET.ParseError as err:
            raise ISAPIError(f"Invalid image settings XML: {err}") from err

    def get_image_values(
        self, channel: Union[int, str] = 1, proxy: bool = False
    ) -> Dict[str, str]:
        """Read the current image setting values as ``{path: value}``.

        Cheaper than :meth:`get_image_settings` for periodic polling: one
        request, no capabilities.

        Raises:
            ISAPIConnectionError: Connection failed.
            ISAPIAuthError: Authentication failed or not permitted.
            ISAPINotFoundError: The device has no image settings endpoint.
            ISAPIError: Other request errors, or an unparsable response.
        """
        content = self._get_raw_ok(self._image_endpoint(channel, proxy))
        try:
            return parse_image_values(content)
        except ET.ParseError as err:
            raise ISAPIError(f"Invalid image settings XML: {err}") from err

    def custom_request(
        self,
        method: str,
        endpoint: str,
        data: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Make a custom ISAPI request.

        Args:
            method: HTTP method (GET, PUT, POST, DELETE).
            endpoint: ISAPI endpoint path.
            data: Optional XML data string.

        Returns:
            Parsed response as dictionary.
        """
        http_method = HTTPMethod(method.upper())

        if data:
            try:
                parsed_data = self._parse_xml(data)
            except Exception as err:
                raise ISAPIError(f"Invalid XML data: {err}") from err
        else:
            parsed_data = None

        result = self.request(http_method, endpoint, data=parsed_data)
        if isinstance(result, bytes):
            return {"raw_bytes": True, "length": len(result)}
        return result

    # ------------------------------------------------------------------
    # Image settings: writing
    # ------------------------------------------------------------------

    def _put_image_xml(self, endpoint: str, xml: str) -> ImageWriteResult:
        response = self.request_raw("PUT", endpoint, body=xml)
        self._raise_if_unauthorized(response)
        return parse_response_status(response.content, response.status_code)

    def _read_image_xml(self, endpoint: str) -> str:
        try:
            return self._get_raw_ok(endpoint).decode("utf-8")
        except UnicodeDecodeError as err:
            raise ISAPIError(f"Invalid image settings XML: {err}") from err

    def put_image_settings(
        self,
        changes: Dict[str, str],
        channel: Union[int, str] = 1,
        proxy: bool = False,
    ) -> ImageWriteResult:
        """Write one or more image settings in a single PUT.

        Reads the full ImageChannel document, changes only the given
        ``{path: value}`` entries as text, and sends it back, so everything
        else is preserved byte for byte. Paths absent from the document are
        skipped (a mode element is normally absent while its feature is
        off); if none of them is present nothing is sent and the result is
        ``pathNotFound``.

        Some devices reject every write to the full document with
        ``notSupport`` but accept writes to a sub-endpoint such as
        ``/ISAPI/Image/channels/1/Shutter``. When every change belongs to the
        same feature (for example ``BLC/enabled`` and ``BLC/BLCMode``), the
        write is retried there automatically.

        With ``proxy=True`` the document of an NVR's attached camera is
        read and written through ``/ISAPI/ContentMgmt/ImageProxy/channels``;
        there is no sub-endpoint fallback in that case.

        This does not resolve conflicts between settings; see
        :meth:`set_image_setting`.

        Raises:
            ISAPIConnectionError: Connection failed.
            ISAPIAuthError: The device answered 401 to any request made here
                (read or write), or refused the read for lack of permission.
                A write refused with 403 is a failed result, not an error,
                because devices also use 403 for conflicts and ``notSupport``.
            ISAPIError: The document could not be read or parsed.
        """
        endpoint = self._image_endpoint(channel, proxy)
        original = self._read_image_xml(endpoint)
        try:
            edited, missing = apply_image_changes(original, changes)
        except ET.ParseError as err:
            raise ISAPIError(f"Invalid image settings XML: {err}") from err
        for path in missing:
            _LOGGER.debug("Image setting %s not found in %s", path, endpoint)
        if len(missing) == len(changes):
            return ImageWriteResult(False, 0, "pathNotFound")

        result = self._put_image_xml(endpoint, edited)
        if (
            not proxy  # no sub-endpoints are documented for the NVR proxy
            and not result.success
            and result.sub_status == "notSupport"
        ):
            feature = _single_feature(changes)
            if feature is not None:
                top, sub_changes = feature
                _LOGGER.debug(
                    "%s: notSupport, retrying via sub-endpoint /%s",
                    ", ".join(changes), top,
                )
                return self._put_image_sub_endpoint(channel, top, sub_changes)
        return result

    def _put_image_sub_endpoint(
        self, channel: Union[int, str], top: str, changes: Dict[str, str]
    ) -> ImageWriteResult:
        sub = f"{self._image_endpoint(channel, False)}/{top}"
        response = self.request_raw("GET", sub)
        self._raise_if_unauthorized(response)
        if not response.ok:
            return ImageWriteResult(False, response.status_code, "subEndpointGetFailed")
        try:
            edited, missing = apply_image_changes(response.text, changes)
        except ET.ParseError:
            return ImageWriteResult(False, response.status_code, "invalidResponse")
        if len(missing) == len(changes):
            return ImageWriteResult(False, 0, "pathNotFoundInSubEndpoint")
        return self._put_image_xml(sub, edited)

    def put_image_setting_with_enable(
        self,
        enabled_path: str,
        mode_path: str,
        mode_value: str,
        channel: Union[int, str] = 1,
        proxy: bool = False,
    ) -> ImageWriteResult:
        """Switch a feature on and set its mode in one PUT.

        For features such as BLC whose mode element (``BLC/BLCMode``) is
        absent while ``BLC/enabled`` is false; the element is inserted after
        the flag. Falls back to the top-level sub-endpoint on ``notSupport``
        when both paths share a top-level element.
        """
        endpoint = self._image_endpoint(channel, proxy)
        original = self._read_image_xml(endpoint)
        try:
            edited = apply_enable_and_mode(original, enabled_path, mode_path, mode_value)
        except ET.ParseError as err:
            raise ISAPIError(f"Invalid image settings XML: {err}") from err
        if edited is None:
            return ImageWriteResult(False, 0, "pathNotFound")

        result = self._put_image_xml(endpoint, edited)
        top, _, enabled_leaf = enabled_path.partition("/")
        mode_top, _, mode_leaf = mode_path.partition("/")
        if proxy or not (
            not result.success
            and result.sub_status == "notSupport"
            and enabled_leaf
            and top == mode_top
        ):
            return result

        sub = f"{endpoint}/{top}"
        response = self.request_raw("GET", sub)
        self._raise_if_unauthorized(response)
        if not response.ok:
            return ImageWriteResult(False, response.status_code, "subEndpointGetFailed")
        try:
            edited = apply_enable_and_mode(
                response.text, enabled_leaf, mode_leaf, mode_value
            )
        except ET.ParseError:
            return ImageWriteResult(False, response.status_code, "invalidResponse")
        if edited is None:
            return ImageWriteResult(False, 0, "pathNotFoundInSubEndpoint")
        return self._put_image_xml(sub, edited)

    def _with_image_conflict_resolution(
        self,
        attempt: Callable[[], ImageWriteResult],
        path: str,
        channel: Union[int, str],
        proxy: bool,
    ) -> ImageWriteResult:
        also_changed: Dict[str, str] = {}

        def finish(final: ImageWriteResult) -> ImageWriteResult:
            return replace(final, also_changed=dict(also_changed)) if also_changed else final

        try:
            result = attempt()
            for _ in range(IMAGE_CONFLICT_RETRIES):
                if result.success:
                    return finish(result)
                resolution = conflict_resolution(result.sub_status, path)
                if resolution is None:
                    _LOGGER.warning(
                        "Setting %s failed: %s", path, result.error_description
                    )
                    return finish(result)
                _LOGGER.info(
                    "Conflict (%s) setting %s: switching off %s first",
                    result.sub_status, path, resolution,
                )
                # The device checks conflicts against its current state, so the
                # blockers must be switched off in their own PUT before retrying.
                # Blockers that are absent or already off are left out of it, and
                # the document's own spelling of each path is used.
                current = {
                    key.lower(): (key, value)
                    for key, value in self.get_image_values(channel, proxy).items()
                }
                blockers: Dict[str, str] = {}
                for blocker, value in resolution.items():
                    found = current.get(blocker.lower())
                    if found is not None and found[1].lower() != value.lower():
                        blockers[found[0]] = value
                if not blockers:
                    # Nothing left to switch off, so retrying would fail the same way.
                    _LOGGER.warning("Setting %s failed: %s", path, result.error_description)
                    return finish(result)
                # Recorded before the PUT is sent: if it raises, a timeout for
                # example, the device may have applied it anyway.
                before = dict(also_changed)
                also_changed.update(blockers)
                prerequisite = self.put_image_settings(blockers, channel, proxy)
                if not prerequisite.success:
                    # The device answered that it did not switch them off.
                    also_changed.clear()
                    also_changed.update(before)
                    return finish(prerequisite)
                result = attempt()
            if not result.success:
                _LOGGER.warning("Setting %s failed: %s", path, result.error_description)
            return finish(result)
        except ISAPIError as err:
            # A blocker may already be off when a later request fails, so the
            # caller needs to know, or the device and the caller disagree.
            err.also_changed = dict(also_changed)
            raise
        except Exception as err:
            if not also_changed:
                raise
            # Any other error, from parsing for example, as an ISAPIError, so
            # that the caller learns what was switched off all the same.
            wrapped = ISAPIError(f"Setting {path} failed: {err!r}")
            wrapped.also_changed = dict(also_changed)
            raise wrapped from err

    def set_image_setting(
        self,
        path: str,
        value: str,
        channel: Union[int, str] = 1,
        proxy: bool = False,
    ) -> ImageWriteResult:
        """Set one image setting, resolving known conflicts automatically.

        If the device rejects the change because another setting is in the
        way (e.g. enabling WDR while BLC or HLC is on), the blocker is
        switched off first and the change is retried. Check
        ``result.success``; connection, read and authentication (401)
        errors raise as in :meth:`put_image_settings`. If one is raised after a
        blocker was switched off, or by the request switching it off, the
        error's ``also_changed`` lists it, and any other exception is then raised
        as an :class:`ISAPIError` (see :class:`ISAPIError`).
        """
        return self._with_image_conflict_resolution(
            lambda: self.put_image_settings({path: value}, channel, proxy),
            path,
            channel,
            proxy,
        )

    def set_image_linked_setting(
        self,
        setting: ImageSetting,
        value: str,
        channel: Union[int, str] = 1,
        proxy: bool = False,
    ) -> ImageWriteResult:
        """Set a select that also controls an ``enabled`` flag (e.g. BLC mode).

        ``setting`` is an :class:`ImageSetting` from :meth:`get_image_settings`.
        Choosing its ``off_value``, in any letter case, disables the feature;
        any other option enables it with that mode, resolving conflicts as in
        :meth:`set_image_setting`. A setting that is not linked is written
        like :meth:`set_image_setting`.
        """
        enabled_path = setting.linked_enabled_path
        if enabled_path is None:
            return self.set_image_setting(setting.path, value, channel, proxy)
        if setting.off_value is not None and value.lower() == setting.off_value.lower():
            changes = {enabled_path: "false"}
            if setting.off_value_written:
                # In the device's own spelling.
                changes[setting.path] = setting.off_value
            return self.put_image_settings(changes, channel, proxy)
        return self._with_image_conflict_resolution(
            lambda: self.put_image_setting_with_enable(
                enabled_path, setting.path, value, channel, proxy
            ),
            setting.path,
            channel,
            proxy,
        )

    def close(self) -> None:
        """Close the client session."""
        self._session.close()

    def __enter__(self) -> "ISAPIClient":
        """Context manager entry."""
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        """Context manager exit."""
        self.close()
