"""
pyhik.hikvision
~~~~~~~~~~~~~~~~~~~~
Provides api for Hikvision events
Copyright (c) 2016-2021 John Mihalic <https://github.com/mezz64>
Licensed under the MIT license.

Based on the following api documentation:
System:
http://oversea-download.hikvision.com/uploadfile/Leaflet/ISAPI/HIKVISION%20ISAPI_2.0-IPMD%20Service.pdf
Imaging:
http://oversea-download.hikvision.com/uploadfile/Leaflet/ISAPI/HIKVISION%20ISAPI_2.0-Image%20Service.pdf
"""
import datetime
from dataclasses import dataclass
import json
import logging
import re
import uuid
from urllib.parse import quote, urlparse, urlunparse

try:
    import xml.etree.cElementTree as ET
except ImportError:
    import xml.etree.ElementTree as ET

import threading
import time
import requests
from requests.auth import HTTPDigestAuth
import urllib3

# Make pydispatcher optional to support legacy implentations
# New usage should implement the event_callback
try:
    from pydispatch import dispatcher
except ImportError:
    dispatcher = None

from pyhik.auth import HikAuth, locked_for
from pyhik.watchdog import Watchdog
from pyhik.constants import (
    DEFAULT_PORT, DEFAULT_RTSP_PORT, DEFAULT_HEADERS, XML_NAMESPACE, SENSOR_MAP,
    CAM_DEVICE, NVR_DEVICE, CONNECT_TIMEOUT, READ_TIMEOUT, SNAPSHOT_TIMEOUT,
    RECORDING_SEARCH_TIMEOUT, DOWNLOAD_TIMEOUT, STREAM_AUTH_FAILURES,
    STREAM_AUTH_RETRY_INTERVAL, STREAM_AUTH_GRACE, STREAM_EMPTY_PAUSE,
    CHANNEL_NAMES, ID_TYPES,
    VALID_NOTIFICATION_METHODS, TRIGGERS_CAP_SUFFIX, TRIGGERS_CAP_EVENTS,
    STREAM_READ_SIZE, STREAM_SILENCE_CLEAR,
    __version__)

# Register the default namespace to avoid ns0: prefixes in serialized XML
ET.register_namespace('', XML_NAMESPACE)


_LOGGING = logging.getLogger(__name__)

# Known firmware returning a finite, non-functional 40-byte alertStream.
# Keep matching exact: other firmware versions may behave differently.
_BROKEN_ALERT_STREAM_DEVICES = [
    ('DS-KV8113-WME1(B)', 'V2.2.53', 'build 230918'),
    ('HA-DS-IP2', 'V2.2.78', 'build 241012'),
]

# Characters of an eventType-less alert packet written to the debug log.
UNTYPED_PACKET_LOG_LIMIT = 1000

# Largest JSON alert stream part collected, in characters. Real events are a
# few hundred; anything longer is not an event (e.g. binary picture data whose
# line happens to start with '{') and is dropped.
JSON_PART_LIMIT = 65536

# The tag that ends an XML event.
_EVENT_END_TAG = b'</EventNotificationAlert>'

# JSON keys that can be used as XML element names as they are.
_XML_NAME = re.compile(r'^[A-Za-z_][\w.-]*$')


def json_event_to_element(text):
    """Convert a JSON alert stream event to an EventNotificationAlert element.

    Some devices, such as door stations, send their alert stream as JSON
    parts instead of XML (#148). Rebuilding the same fields as XML elements
    lets process_stream() handle them unchanged. Nested objects become nested
    elements and lists become repeated elements. Returns None when text does
    not (yet) start with a complete JSON object.

    The element is returned as is, not as XML text: a JSON string may hold a
    character XML text cannot (a control character), which would make the
    whole event fail to parse. Text after the object's closing brace, such as
    a boundary the device ran into the same line, is ignored.
    """
    try:
        data, _ = json.JSONDecoder().raw_decode(text)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None

    def add(parent, obj):
        for key, value in obj.items():
            if not _XML_NAME.match(key):
                continue
            for item in value if isinstance(value, list) else [value]:
                child = ET.SubElement(parent, key)
                if isinstance(item, dict):
                    add(child, item)
                elif isinstance(item, bool):
                    child.text = 'true' if item else 'false'
                elif item is not None:
                    child.text = str(item)

    root = ET.Element('EventNotificationAlert')
    add(root, data)
    return root


def _stream_lines(response):
    """Yield the lines of the event stream as soon as they arrive.

    requests' iter_lines() reads in 512 byte blocks and waits for each block to
    fill. On a device that does not use chunked transfer encoding, the end of
    an event then sat in a part filled block until the next event pushed more
    data through, which delayed events on quiet devices (#134). read1() returns
    whatever has arrived instead.

    Lines come without their line break, as from iter_lines(). A line that can
    end an event (see _can_end_event) is handed on before its line break
    arrives: a device may send the break only with the next part. The rest of
    such a line, if more of it comes, follows as a line of its own.

    On a well formed stream the reader sees the same text either way, as it
    puts an event's lines back together without separators. On a malformed one,
    where something follows the end tag on the same line, what the reader makes
    of that line can depend on where a read ended: the event before it may be
    handled when iter_lines() would have dropped it.
    """
    pending = b''
    while True:
        data = response.raw.read1(STREAM_READ_SIZE, decode_content=True)
        if not data:
            # b'' at the end of the stream; None once it is closed.
            break
        lines = (pending + data).splitlines(keepends=True)
        pending = b''
        if not lines[-1].endswith((b'\r', b'\n')):
            pending = lines.pop()
            if _can_end_event(pending):
                lines.append(pending)
                pending = b''
        for line in lines:
            yield line.rstrip(b'\r\n')
    if pending:
        yield pending


def _can_end_event(line):
    """Whether a line, as far as it has arrived, can be the last of an event.

    An XML event ends with its end tag. A JSON event ends with a line that is
    only a closing brace, as devices print it, or is a whole object on one
    line. A brace at the end of any other line, such as in the text of an XML
    element, does not count: handed on early, it would split the line in two.
    """
    stripped = line.strip()
    return (stripped.endswith(_EVENT_END_TAG) or stripped == b'}'
            or (stripped.startswith(b'{') and stripped.endswith(b'}')))


class _StreamCredentialsRefused(Exception):
    """The device answered the event stream with a 401."""

    def __init__(self, message, locked=None):
        super().__init__(message)
        # Seconds left of a lockout the device reported, 0 if it gave none;
        # None if it reported no lockout.
        self.locked = locked


# The start of a 401's body is enough to see whether it reports a lockout.
_REFUSAL_BODY_LIMIT = 4096


def _refusal_body(response):
    """The start of a 401's body, which is short; b'' if it cannot be read."""
    try:
        body = response.raw.read(_REFUSAL_BODY_LIMIT, decode_content=True)
    except Exception:  # pylint: disable=broad-except
        return b''
    return body if isinstance(body, bytes) else b''


@dataclass
class Recording:
    """Represents a recording from the Hikvision device."""

    source_id: str
    track_id: int
    start_time: datetime.datetime
    end_time: datetime.datetime
    content_type: str
    playback_uri: str


@dataclass
class RecordingDay:
    """Represents a day with recordings available."""

    date: datetime.datetime
    has_recordings: bool


@dataclass
class VideoChannel:
    """Represents a video input channel on a Hikvision device."""

    id: int
    name: str
    enabled: bool = True

# Hide nuisance requests logging
logging.getLogger('urllib3').setLevel(logging.ERROR)


"""
Things still to do:
 - Support status of day/night and switching

IR switch URL:
http://X.X.X.X/ISAPI/Image/channels/1/ircutFilter
report IR status and allow

"""

# pylint: disable=too-many-instance-attributes
# Namespace of the IDs made for devices whose own deviceID is too short to be
# unique. Fixed, so a device gets the same ID at every connection.
_FALLBACK_ID_NAMESPACE = uuid.UUID('5b0f6c5e-2f4e-4a8c-9b52-6d1c3a7e2f10')


# Values that devices report for a serial number they do not really have. Many
# devices report the same one, so an ID made from it would not be unique.
_PLACEHOLDER_SERIALS = frozenset(
    {'n/a', 'na', 'none', 'null', 'unknown', 'default'})


def _real_value(value):
    """Return whether a serial number or MAC address can tell a device apart.

    Placeholders are not: empty, a word such as N/A, or one character over and
    over (0, 00000000, ffffffffffff).
    """
    return (bool(value) and value not in _PLACEHOLDER_SERIALS
            and len(set(value)) > 1)


def _info_text(device_info, key):
    """Return a deviceInfo value without its spaces, or '' when it is missing."""
    value = device_info.get(key)
    return value.strip() if isinstance(value, str) else ''


def _serial_number(value):
    """Return a serial number as reported, or '' for a placeholder (see _real_value)."""
    return value if _real_value(value.lower()) else ''


def _mac_address(value):
    """Return a MAC address as aa:bb:cc:dd:ee:ff, the form device trackers match.

    A value that is not 12 hex digits once its ``:``, ``-`` or ``.`` separators
    are taken out is returned as it is. A placeholder, which many devices share
    (00:00:00:00:00:00, N/A; see _real_value), is returned as ''.
    """
    digits = re.sub(r'[:.-]', '', value).lower()
    if not _real_value(digits):
        return ''
    if re.fullmatch(r'[0-9a-f]{12}', digits):
        return ':'.join(digits[i:i + 2] for i in range(0, 12, 2))
    return value


def _device_id(device_info):
    """Return the ID of a device: its deviceID, or one made from its serial and MAC.

    Some devices report a short deviceID (often a channel or panel number), or
    none, too short to tell devices apart. They get a UUID instead. It is derived
    from the serial number and the MAC address, those that are real, so it is the
    same at every connection and for every client, and two devices that report
    the same serial are still told apart by their MAC. The MAC is read as its 12
    hex digits, however the firmware writes it. Only a device that reports
    neither gets a random one.
    """
    device_id = _info_text(device_info, 'deviceID')
    if len(device_id) > 10:
        return device_id
    serial = _info_text(device_info, 'serialNumber').lower()
    mac = re.sub('[^0-9a-f]', '', _info_text(device_info, 'macAddress').lower())
    parts = []
    if _real_value(serial):
        parts.append(f'serialNumber:{serial}')
    if len(mac) == 12 and _real_value(mac):
        parts.append(f'macAddress:{mac}')
    if parts:
        return uuid.uuid5(_FALLBACK_ID_NAMESPACE, '|'.join(parts))
    return uuid.uuid4()


class _SharedRequest:
    """A request under way, whose answer goes to every caller waiting for it."""

    def __init__(self):
        self.done = threading.Event()
        self.result = None
        self.error = None

    def wait(self):
        """Wait for the answer, and return it, or raise what the request raised.

        The request has timeouts of its own, so the wait needs none.
        """
        self.done.wait()
        if self.error is not None:
            raise self.error
        return self.result


class HikCamera(object):
    """Creates a new Hikvision api device."""

    def __init__(self, host=None, port=DEFAULT_PORT,
                 usr=None, pwd=None, verify_ssl=True):
        """Initialize device."""

        _LOGGING.debug("pyHik %s initializing new hikvision device at: %s",
                       __version__, host)

        self.event_states = {}

        self.watchdog = Watchdog(300.0, self.watchdog_handler)

        # Clears the active sensors when the stream goes silent: the stream
        # thread is then waiting for data and cannot. See _handle_event.
        self._silence_timer = Watchdog(STREAM_SILENCE_CLEAR,
                                       self._silence_handler)
        self._heartbeat_seen = False
        # Held to change event_states, as the timer runs on a thread of its
        # own. Not held while callbacks run: they may call disconnect().
        self._states_lock = threading.Lock()

        if not host:
            _LOGGING.error('Host not specified! Cannot continue.')
            return

        # Parse the host to extract clean hostname and determine scheme/port
        parsed = urlparse(host if '://' in str(host) else f'http://{host}')
        self.host = parsed.hostname or host
        effective_port = parsed.port or port
        scheme = parsed.scheme or 'http'

        self.usr = usr
        self.pwd = pwd
        self.cam_id = 0
        self.name = ''
        # True if the device answered but rejected the credentials, so that a
        # missing device ID can be told apart from an unreachable device.
        self.auth_failed = False
        # True while the device refuses the credentials for the event stream,
        # after two refusals without a connection in between. The stream then
        # tries again only every STREAM_AUTH_RETRY_INTERVAL seconds, because
        # attempts at the usual pace with a rejected password can lock the account.
        self.stream_auth_failed = False
        self.device_type = None
        self.device_model = ''
        self.firmware_version = ''
        self.firmware_build = ''
        self.serial_number = ''
        self.mac_address = ''
        self.motion_detection = None
        self._motion_detection_xml = None
        # The picture requests under way, by stream channel. See get_snapshot.
        self._snapshots = {}
        self._snapshots_lock = threading.Lock()

        self.root_url = urlunparse((
            scheme, f'{self.host}:{effective_port}', '', '', '', ''
        ))

        # Root tags of eventType-less packets already logged, so a device
        # that sends them every second does not flood a debug log.
        self._logged_untyped_tags = set()
        # The deviceInfo problems already logged as errors since the device last
        # gave its information. See _log_device_info_problem.
        self._logged_info_problems = set()

        # One authentication for both sessions, so that they agree on the
        # scheme: it starts with Basic and follows the device whenever a 401
        # asks for another one, at startup or after a reboot (#174).
        self._auth = HikAuth(usr, pwd)

        # Build requests session for main thread API calls (snapshots, etc.)
        self.hik_request = requests.Session()
        self.hik_request.verify = verify_ssl
        self.hik_request.auth = self._auth
        self.hik_request.headers.update(DEFAULT_HEADERS)

        # Separate session for the alert stream daemon thread.
        # requests.Session is NOT thread-safe, so the stream thread
        # must not share a session with main-thread API calls.
        self.hik_request_stream = requests.Session()
        self.hik_request_stream.verify = verify_ssl
        self.hik_request_stream.auth = self._auth
        self.hik_request_stream.headers.update(DEFAULT_HEADERS)

        # Define event stream processing thread
        self.kill_thrd = threading.Event()
        self.reset_thrd = threading.Event()
        self.thrd = threading.Thread(
            target=self.alert_stream, args=(self.reset_thrd, self.kill_thrd,))
        self.thrd.daemon = False

        # Callbacks
        self._updateCallbacks = []

        self._stream_connected = False

        self.initialize()

    @property
    def get_id(self):
        """Returns unique camera/nvr identifier."""
        return self.cam_id

    @property
    def get_name(self):
        """Return camera/nvr name."""
        return self.name

    @property
    def get_type(self):
        """Return device type."""
        return self.device_type

    @property
    def current_event_states(self):
        """Return Event states dictionary"""
        return self.event_states

    @property
    def current_motion_detection_state(self):
        """Return current state of motion detection property"""
        return self.motion_detection

    @property
    def stream_connected(self):
        """Return True if the event stream is currently connected."""
        return self._stream_connected

    def _set_stream_connected(self, connected):
        """Update stream connection state and notify callbacks on changes."""
        if self._stream_connected == connected:
            return
        self._stream_connected = connected
        _LOGGING.info('%s event stream %s', self.name,
                      'connected' if connected else 'disconnected')
        self._notify_all_callbacks()

    def _notify_all_callbacks(self):
        """Call every registered callback with the sensor it was added for.

        Used for changes that concern the whole device, so that a consumer can
        mark all of its sensors unavailable while the device is unreachable.
        """
        for callback, sensor in list(self._updateCallbacks):
            callback(sensor)

    def get_motion_detection(self):
        """Fetch current motion state from camera"""
        url = ('%s/ISAPI/System/Video/inputs/'
               'channels/1/motionDetection') % self.root_url

        try:
            response = self.hik_request.get(url, timeout=CONNECT_TIMEOUT)
        except (requests.exceptions.RequestException,
                requests.exceptions.ConnectionError) as err:
            _LOGGING.error('Unable to fetch MotionDetection, error: %s', err)
            self.motion_detection = None
            return self.motion_detection

        if response.status_code == requests.codes.unauthorized:
            _LOGGING.error('Authentication failed')
            self.motion_detection = None
            return self.motion_detection

        if response.status_code != requests.codes.ok:
            # If we didn't receive 200, abort
            _LOGGING.debug('Unable to fetch motion detection.')
            self.motion_detection = None
            return self.motion_detection

        try:
            tree = ET.fromstring(response.text)
        except ET.ParseError as err:
            _LOGGING.debug('Malformed motion detection response: %s', err)
            self.motion_detection = None
            return self.motion_detection

        enabled = tree.find(self.element_query('enabled'))

        if enabled is None:
            # NVRs and some cameras answer 200 with a different document.
            # They don't support the endpoint; that isn't an error.
            _LOGGING.debug('Device does not report motion detection state.')
            self.motion_detection = None
            return self.motion_detection

        self._motion_detection_xml = tree
        self.motion_detection = {'true': True, 'false': False}.get(enabled.text)
        return self.motion_detection

    def enable_motion_detection(self):
        """Enable motion detection"""
        self._set_motion_detection(True)

    def disable_motion_detection(self):
        """Disable motion detection"""
        self._set_motion_detection(False)

    def _set_motion_detection(self, enable):
        """Set desired motion detection state on camera"""
        url = ('%s/ISAPI/System/Video/inputs/'
               'channels/1/motionDetection') % self.root_url

        if self._motion_detection_xml is None:
            # Never read: the device does not support it or was unreachable.
            _LOGGING.error('Unable to set motion detection: the device did '
                           'not report its motion detection settings.')
            return

        enabled = self._motion_detection_xml.find(self.element_query('enabled'))
        if enabled is None:
            _LOGGING.error("Couldn't find 'enabled' in the xml")
            _LOGGING.error('XML: %s', ET.tostring(self._motion_detection_xml))
            return

        enabled.text = 'true' if enable else 'false'
        xml = ET.tostring(self._motion_detection_xml)

        try:
            response = self.hik_request.put(url, data=xml, timeout=CONNECT_TIMEOUT)
        except (requests.exceptions.RequestException,
                requests.exceptions.ConnectionError) as err:
            _LOGGING.error('Unable to set MotionDetection, error: %s', err)
            return

        if response.status_code == requests.codes.unauthorized:
            _LOGGING.error('Authentication failed')
            return

        if response.status_code != requests.codes.ok:
            # If we didn't receive 200, the camera did not change.
            _LOGGING.error('Unable to set motion detection: %s -> %s',
                           response.status_code, response.text)
            return

        self.motion_detection = enable

    def get_video_encryption(self):
        """Check if video encryption is enabled on the device."""
        url = '%s/ISAPI/Security/videoEncryption' % self.root_url

        try:
            response = self.hik_request.get(url, timeout=CONNECT_TIMEOUT)
        except (requests.exceptions.RequestException,
                requests.exceptions.ConnectionError) as err:
            _LOGGING.debug('Unable to fetch videoEncryption, error: %s', err)
            return None

        if response.status_code != requests.codes.ok:
            _LOGGING.debug('Video encryption endpoint not available.')
            return None

        try:
            tree = ET.fromstring(response.text)
        except ET.ParseError:
            _LOGGING.debug('Unable to parse videoEncryption response.')
            return None

        # Look for <enabled> element in any namespace
        for elem in tree.iter():
            if elem.tag.rpartition('}')[2] == 'enabled':
                return elem.text is not None and elem.text.lower() == 'true'

        return None

    def get_snapshot(self, channel=1):
        """
        Fetch a snapshot image from the camera.

        Args:
            channel: The channel number (1-based). For NVR devices, this is
                     the camera channel. For standalone cameras, use 1.

        Returns:
            bytes: The snapshot image data, or None if the request fails.

        Some devices refuse a picture request that comes while they answer
        another one for the same channel, with a 503. A call that comes while a
        picture of its channel is being taken therefore sends no request of its
        own: it waits for that one and gets the same answer. Callers on several
        threads, such as the main stream and substream cameras of one channel,
        then share one picture, and callers that keep coming while a device
        does not answer do not pile up requests behind each other. A call that
        comes after the answer sends a new request: no picture is kept.
        """
        # Calculate stream channel based on device type
        # NVR uses channel * 100 + 1 format (e.g., channel 1 -> 101)
        # Standalone cameras use channel 1
        if self.device_type == NVR_DEVICE:
            stream_channel = channel * 100 + 1
        else:
            stream_channel = 1

        with self._snapshots_lock:
            request = self._snapshots.get(stream_channel)
            joined = request is not None
            if not joined:
                request = self._snapshots[stream_channel] = _SharedRequest()
        if joined:
            return request.wait()

        try:
            request.result = self._take_snapshot(stream_channel)
        except Exception as err:
            request.error = err
            raise
        finally:
            # Taken out before the waiters are let go: a call from now on
            # sends a new request instead of getting this answer.
            with self._snapshots_lock:
                del self._snapshots[stream_channel]
            request.done.set()
        return request.result

    def _take_snapshot(self, stream_channel):
        """Send the picture request of a stream channel, and return the picture."""
        url = '%s/ISAPI/Streaming/channels/%d/picture' % (
            self.root_url, stream_channel)

        try:
            response = self.hik_request.get(url, timeout=SNAPSHOT_TIMEOUT)
            if (self.device_type == NVR_DEVICE
                    and response.status_code not in (
                        requests.codes.ok,
                        requests.codes.unauthorized,
                        requests.codes.forbidden)):
                url = ('%s/ISAPI/ContentMgmt/StreamingProxy/channels/'
                       '%d/picture') % (self.root_url, stream_channel)
                response = self.hik_request.get(
                    url, timeout=SNAPSHOT_TIMEOUT)
        except requests.exceptions.Timeout:
            _LOGGING.warning('Timeout fetching snapshot from %s', self.name)
            return None
        except (requests.exceptions.RequestException,
                requests.exceptions.ConnectionError) as err:
            _LOGGING.error('Unable to fetch snapshot, error: %s', err)
            return None

        if response.status_code == requests.codes.unauthorized:
            _LOGGING.error('Authentication failed fetching snapshot')
            return None

        if response.status_code != requests.codes.ok:
            _LOGGING.debug('Unable to fetch snapshot: %s', response.status_code)
            return None

        return response.content

    def get_stream_url(self, channel=1, protocol='rtsp', stream_type=1):
        """
        Get the streaming URL for a camera channel.

        Args:
            channel: The channel number (1-based). For NVR devices, this is
                     the camera channel. For standalone cameras, use 1.
            protocol: The streaming protocol ('rtsp' is currently supported).
            stream_type: Stream type (1 for main stream, 2 for sub stream).

        Returns:
            str: The stream URL with encoded credentials, or None if protocol
                 is not supported.
        """
        if protocol != 'rtsp':
            _LOGGING.warning('Unsupported stream protocol: %s', protocol)
            return None

        # Calculate stream channel based on device type
        # NVR uses channel * 100 + stream_type format
        # Standalone cameras use stream_type directly
        if self.device_type == NVR_DEVICE:
            stream_channel = channel * 100 + stream_type
        else:
            stream_channel = stream_type

        # URL encode credentials for safety
        encoded_user = quote(self.usr, safe='')
        encoded_pwd = quote(self.pwd, safe='')

        return urlunparse((
            'rtsp',
            f'{encoded_user}:{encoded_pwd}@{self.host}:{DEFAULT_RTSP_PORT}',
            f'/Streaming/Channels/{stream_channel}',
            '', '', ''
        ))

    def get_channels(self):
        """
        Get the list of available channels.

        For NVR devices, returns a list of channel numbers based on the
        event triggers. For standalone cameras, returns [1].

        Returns:
            list: List of available channel numbers (1-based).
        """
        channels = set()

        if self.event_states:
            for event_type, event_list in self.event_states.items():
                for event_data in event_list:
                    # event_data format: [state, channel, count, timestamp]
                    channel = event_data[1]
                    if channel > 0:
                        channels.add(channel)

        if not channels:
            # Default to channel 1 if no events found
            channels.add(1)

        return sorted(list(channels))

    def add_update_callback(self, callback, sensor):
        """Register as callback for when a matching device sensor changes."""
        self._updateCallbacks.append([callback, sensor])
        _LOGGING.debug('Added update callback to %s on %s', callback, sensor)

    def remove_update_callback(self, callback, sensor):
        """Unregister a callback added by add_update_callback().

        A consumer whose objects come and go while the camera lives on --
        Home Assistant keeps one HikCamera per device and adds and removes
        entities against it -- has no other way to drop one, and a retained
        callback is both a leak and a call into a dead object on the next
        event. Removing one that was never added is not an error.
        """
        entry = [callback, sensor]
        if entry in self._updateCallbacks:
            self._updateCallbacks.remove(entry)
            _LOGGING.debug('Removed update callback %s on %s', callback, sensor)

    def _do_update_callback(self, msg):
        """Call registered callback functions."""
        for callback, sensor in list(self._updateCallbacks):
            if sensor == msg:
                _LOGGING.debug('Update callback %s for sensor %s',
                               callback, sensor)
                callback(msg)

    def element_query(self, element, context=None):
        """Build tree query for an element in any namespace.

        Devices disagree on the namespace (hikvision.com, isapi.org, none at
        all, or a mix within one document), so match on the local name only.
        context is accepted for backward compatibility and ignored.
        """
        return '{*}%s' % element

    def element_text(self, tree, element, context=None):
        """Text of an element, or None when the device left it out."""
        node = tree.find(self.element_query(element))
        if node is None or node.text is None:
            return None
        return node.text.strip() or None

    def initialize(self):
        """Initialize deviceInfo and available events."""
        device_info = self.get_device_info()

        if device_info is None:
            self.name = None
            self.cam_id = None
            self.event_states = None
            return

        # Fields are already returned by the existing deviceInfo request.
        # Missing values must leave stream behavior unchanged.
        self.device_model = (device_info.get('model') or '').strip()
        self.firmware_version = (device_info.get('firmwareVersion') or '').strip()
        self.firmware_build = (device_info.get('firmwareReleasedDate') or '').strip()
        # As the device reports them; the MAC as aa:bb:cc:dd:ee:ff when it is one.
        # A placeholder is '', as for get_id: many devices report the same one.
        self.serial_number = _serial_number(_info_text(device_info, 'serialNumber'))
        self.mac_address = _mac_address(_info_text(device_info, 'macAddress'))

        # Recorders (NVR/DVR) use different snapshot and stream URLs than
        # cameras, so remember what deviceInfo says the device is.
        info_type = (device_info.get('deviceType') or '').lower()
        if 'nvr' in info_type or 'dvr' in info_type:
            self.device_type = NVR_DEVICE

        if 'deviceName' in device_info:
            self.name = device_info['deviceName']
        # Also without a deviceID element at all.
        self.cam_id = _device_id(device_info)

        events_available = self.get_event_triggers(VALID_NOTIFICATION_METHODS)
        if events_available:
            for event, channel_list in events_available.items():
                # Tracking videoloss events causes problems since they are used
                # as the watchdog so ignore them if they are enabled in the triggers.
                if event.lower() == 'videoloss':
                    continue
                try:
                    etype = SENSOR_MAP[event.lower()]
                except KeyError:
                    # Sensor type doesn't have a known friendly name
                    # We can't reliably handle it at this time...
                    # Devices legitimately report types we don't model, so
                    # this is normal for the user and not a warning.
                    _LOGGING.debug('Sensor type "%s" is unsupported.', event)
                    continue
                for channel in channel_list:
                    # Several raw event types can map to the same friendly
                    # name (tamperdetection, shelteralarm and defocus all mean
                    # "Tamper Detection"), so keep a single entry per
                    # (event, channel) pair.
                    entries = self.event_states.setdefault(etype, [])
                    if not any(entry[1] == channel for entry in entries):
                        entries.append(
                            [False, channel, 0, datetime.datetime.now(), None])

            _LOGGING.debug('Initialized Dictionary: %s', self.event_states)
        else:
            _LOGGING.debug('No Events available in dictionary.')

        self.get_motion_detection()

    def _log_device_info_problem(self, problem, message, *args):
        """Log a deviceInfo problem: as an error once, then for debugging only.

        A consumer can ask for deviceInfo regularly to see whether the device
        answers, and one that stays offline would fill the log. Each kind of
        problem is an error again once the device has given its information.
        """
        level = (logging.DEBUG if problem in self._logged_info_problems
                 else logging.ERROR)
        self._logged_info_problems.add(problem)
        _LOGGING.log(level, message, *args)

    def get_device_info(self):
        """Parse deviceInfo into dictionary.

        Returns None when the device does not give it. The reason is logged as
        an error the first time, and for debugging only while it stays so.
        """
        device_info = {}
        url = '%s/ISAPI/System/deviceInfo' % self.root_url
        self.auth_failed = False

        # The session's authentication moves from Basic to Digest by itself
        # when the device asks for it, so a 401 here means the credentials
        # were refused.
        try:
            response = self.hik_request.get(url, timeout=CONNECT_TIMEOUT)

            if response.status_code == requests.codes.not_found:
                # Try alternate URL for deviceInfo
                _LOGGING.debug('Using alternate deviceInfo URL.')
                url = '%s/System/deviceInfo' % self.root_url
                response = self.hik_request.get(url, timeout=CONNECT_TIMEOUT)

        except (requests.exceptions.RequestException,
                requests.exceptions.ConnectionError) as err:
            self._log_device_info_problem(
                'request', 'Unable to fetch deviceInfo, error: %s', err)
            return None

        if response.status_code == requests.codes.unauthorized:
            self._log_device_info_problem('login', 'Authentication failed')
            self.auth_failed = True
            return None

        if response.status_code != requests.codes.ok:
            # If we didn't receive 200, abort
            _LOGGING.debug('Unable to fetch device info.')
            return None

        try:
            tree = ET.fromstring(response.text)
 
            for item in tree:
                tag = item.tag.rpartition('}')[2]
                device_info[tag] = item.text

            self._logged_info_problems.clear()
            return device_info

        except (AttributeError, ET.ParseError) as err:
            # A 200 that is not XML: a login page, a proxy, not a Hikvision device.
            self._log_device_info_problem(
                'document', 'There was a problem: %s. Entire response: %s',
                err, response.text)
            return None

    def get_event_triggers(self, notification_methods=None):
        """
        Returns dict of supported events.
        Key = Event Type
        List = Channels that have that event activated

        Args:
            notification_methods: Set of notification method strings to accept.
                Defaults to {'center', 'HTTP'}. For NVRs, you may want to include
                additional methods like 'record', 'email', 'beep'.
        """
        if notification_methods is None:
            notification_methods = {'center', 'HTTP'}
        # Normalize to lowercase for comparison
        notification_methods_lower = {m.lower() for m in notification_methods}

        events = {}
        nvrflag = False
        event_xml = []

        # different firmware versions support different endpoints.
        urls = (
            '%s/ISAPI/Event/triggers',    # ISAPI v2.0+
            '%s/Event/triggers',          # Old devices?
        )
        response = {}
        statuses = []
        codes = []

        for url in urls:
            try:
                response = self.hik_request.get(url % self.root_url, timeout=CONNECT_TIMEOUT)
                if response.status_code != requests.codes.ok:
                    # Try next alternate URL for triggers
                    statuses.append('%s -> %s' % (url % '', response.status_code))
                    codes.append(response.status_code)
                    _LOGGING.debug('Trying alternate triggers URL.')
                    continue

            except (requests.exceptions.RequestException,
                    requests.exceptions.ConnectionError) as err:
                _LOGGING.error('Unable to fetch events, error: %s', err)
                return None
            break
        else:
            # Only a server error (e.g. 500 with a full disk) means the
            # device has events it cannot list here; 401/403/404 do not.
            if any(500 <= code < 600 for code in codes):
                events = self.get_event_triggers_from_capabilities()
                if events:
                    _LOGGING.debug('Triggers unavailable (%s); using triggersCap.',
                                   ', '.join(statuses))
                    return events
            # 401/403 means the account may not read the event config,
            # not that the firmware is too old to have it.
            _LOGGING.error('Unable to fetch event triggers from %s: %s',
                           self.root_url, ', '.join(statuses))
            return None

        # pylint: disable=too-many-nested-blocks
        try:
            content = ET.fromstring(response.text)

            if len(content) and content[0].find(
                    self.element_query('EventTrigger')) is not None:
                event_xml = content[0].findall(
                    self.element_query('EventTrigger'))
            elif content.find(self.element_query('EventTrigger')) is not None:
                # This is either an NVR or a rebadged camera
                event_xml = content.findall(
                    self.element_query('EventTrigger'))

            for eventtrigger in event_xml:
                ettype = eventtrigger.find(self.element_query('eventType'))
                # Catch empty xml defintions
                if ettype is None:
                    break
                etnotify = eventtrigger.find(
                    self.element_query('EventTriggerNotificationList'))

                etchannel = None
                etchannel_num = 0

                for node_name in CHANNEL_NAMES:
                    etchannel = eventtrigger.find(
                        self.element_query(node_name))
                    if etchannel is not None:
                        try:
                            # Need to make sure this is actually a number
                            etchannel_num = int(etchannel.text)
                            if etchannel_num > 1:
                                # Must be an nvr
                                nvrflag = True
                            break
                        except (ValueError, TypeError):
                            # Field must not be an integer
                            pass

                if etnotify is not None:
                    for notifytrigger in etnotify:
                        ntype = notifytrigger.find(
                            self.element_query('notificationMethod'))
                        if ntype is not None and ntype.text and \
                                ntype.text.lower() in notification_methods_lower:
                            # Found an event with a valid notification method
                            # Catch events with bad IDs
                            if etchannel_num == 0 : etchannel_num = 1
                            channel_list = events.setdefault(ettype.text, [])
                            # A trigger can carry several accepted notification
                            # methods, and a device can report the same event
                            # type and channel in several triggers. Record the
                            # channel once so each (event, channel) pair yields
                            # a single sensor.
                            if etchannel_num not in channel_list:
                                channel_list.append(etchannel_num)
                            break

        except (AttributeError, ET.ParseError) as err:
            _LOGGING.error(
                'There was a problem finding an element: %s', err)
            return None

        if nvrflag:
            self.device_type = NVR_DEVICE
        elif self.device_type is None:
            # deviceInfo may already have said this is a recorder. One with
            # events only on channel 1 looks like a camera here.
            self.device_type = CAM_DEVICE
        _LOGGING.debug('Processed %s as %s Device.',
                       self.cam_id, self.device_type)

        _LOGGING.debug('Found events: %s', events)

        return events

    def get_event_triggers_from_capabilities(self):
        """
        Derive supported events from /ISAPI/Event/triggersCap.

        Some cameras (e.g. DS-2CD3366WDV3-I, firmware V5.8.22) answer HTTP 500
        on the triggers URLs when no storage is present, but still list the
        events they support in triggersCap. Those are single-channel cameras,
        so every event is reported on channel 1. The device type comes from
        deviceInfo (set in initialize); a recorder keeps its NVR type and
        only a device with no known type is treated as a camera.

        Returns a dict in the same shape as get_event_triggers, or None.
        """
        try:
            response = self.hik_request.get(
                '%s/ISAPI/Event/triggersCap' % self.root_url,
                timeout=CONNECT_TIMEOUT)
            if response.status_code != requests.codes.ok:
                _LOGGING.debug('triggersCap returned status %s.',
                               response.status_code)
                return None
            root = ET.fromstring(response.text)
        except (requests.exceptions.RequestException, ET.ParseError) as err:
            _LOGGING.debug('Unable to fetch triggersCap, error: %s', err)
            return None

        events = {}
        for child in root:
            # Match on the local name so any namespace works.
            name = child.tag.split('}')[-1]
            if not name.endswith(TRIGGERS_CAP_SUFFIX):
                continue
            key = name[:-len(TRIGGERS_CAP_SUFFIX)].lower()
            event = TRIGGERS_CAP_EVENTS.get(key, key)
            if event.lower() not in SENSOR_MAP:
                _LOGGING.debug('Ignoring unsupported triggersCap entry %s.',
                               name)
                continue
            events[event] = [1]

        if not events:
            return None

        if self.device_type is None:
            self.device_type = CAM_DEVICE
        _LOGGING.debug('Found events from triggersCap: %s', events)
        return events

    def watchdog_handler(self):
        """Take care of threads if wachdog expires."""
        _LOGGING.debug('%s Watchdog expired. Resetting connection.', self.name)
        self.watchdog.stop()
        self.reset_thrd.set()

    def disconnect(self):
        """Disconnect from event stream, including when no thread was started."""
        _LOGGING.debug('Disconnecting from stream: %s', self.name)
        self.kill_thrd.set()
        # Thread.join() raises RuntimeError if the thread was never started.
        if self.thrd.ident is not None:
            self.thrd.join()
        else:
            # No stream thread exists to close this otherwise idle session.
            self.hik_request_stream.close()
        _LOGGING.debug('Event stream thread for %s is stopped', self.name)
        self.kill_thrd.clear()

    def start_stream(self):
        """Start event stream unless model/firmware matches a broken one."""
        if (self.device_model, self.firmware_version,
                self.firmware_build) in _BROKEN_ALERT_STREAM_DEVICES:
            _LOGGING.info('Skipping non-functional alertStream on %s (%s %s)',
                          self.device_model, self.firmware_version,
                          self.firmware_build)
            return
        self.thrd.start()

    def alert_stream(self, reset_event, kill_event):
        """Open event stream."""
        _LOGGING.debug('Stream Thread Started: %s, %s', self.name, self.cam_id)
        start_event = False
        parse_string = ""
        json_string = ""
        fail_count = 0
        auth_failures = 0
        # Until when refusals are not counted in auth_failures.
        grace_until = float('-inf')

        url = '%s/ISAPI/Event/notification/alertStream' % self.root_url

        # pylint: disable=too-many-nested-blocks
        while not kill_event.is_set():

            try:
                stream = self.hik_request_stream.get(url, stream=True,
                                                     timeout=(CONNECT_TIMEOUT,
                                                              READ_TIMEOUT))
                if stream.status_code == requests.codes.not_found:
                    # Try alternate URL for stream. The 404 is closed first: a
                    # streamed response holds its pooled connection until then.
                    stream.close()
                    url = '%s/Event/notification/alertStream' % self.root_url
                    stream = self.hik_request_stream.get(url, stream=True,
                                                         timeout=(CONNECT_TIMEOUT,
                                                                  READ_TIMEOUT))

                if stream.status_code == requests.codes.unauthorized:
                    body = _refusal_body(stream)
                    stream.close()
                    _LOGGING.debug('%s refused the event stream. Its answer '
                                   'starts with: %r', self.name, body[:300])
                    raise _StreamCredentialsRefused(
                        'The device rejected the credentials.', locked_for(body))
                if stream.status_code != requests.codes.ok:
                    raise ValueError('Connection unsucessful (HTTP %s).'
                                     % stream.status_code)
                else:
                    _LOGGING.debug('%s Connection Successful.', self.name)
                    fail_count = 0
                    auth_failures = 0
                    # Before the callbacks are called, so that they see it.
                    self.stream_auth_failed = False
                    self._set_stream_connected(True)
                    self.watchdog.start()
                    connected_at = time.monotonic()
                    got_event = False

                for line in _stream_lines(stream):
                    # _LOGGING.debug('Processing line from %s', self.name)
                    # filter out keep-alive new lines
                    if line:
                        str_line = line.decode("utf-8", "ignore")
                        # New events start with --boundry
                        if str_line.find('<EventNotificationAlert') != -1:
                            # Start of event message
                            start_event = True
                            parse_string = str_line
                        elif str_line.find('</EventNotificationAlert>') != -1:
                            # Message end found found
                            parse_string += str_line
                            start_event = False
                            if parse_string:
                                try:
                                    tree = ET.fromstring(parse_string)
                                    got_event = True
                                    self._handle_event(tree, parse_string)
                                except ET.ParseError as err:
                                    _LOGGING.warning('XML parse error in stream.')
                                parse_string = ""
                        else:
                            if start_event:
                                parse_string += str_line
                            elif str_line.startswith('--'):
                                # Part boundary: drop a JSON part that
                                # never parsed.
                                json_string = ""
                            elif str_line.startswith('{') or json_string:
                                # A JSON part (#148): collect lines until
                                # they parse, then handle it as XML.
                                json_string += str_line
                                if len(json_string) > JSON_PART_LIMIT:
                                    _LOGGING.debug(
                                        '%s Dropping a JSON part over %d '
                                        'characters.', self.name,
                                        JSON_PART_LIMIT)
                                    json_string = ""
                                elif '}' in str_line:
                                    # Only a line with a closing brace can
                                    # complete the object.
                                    tree = json_event_to_element(json_string)
                                    if tree is not None:
                                        got_event = True
                                        self._handle_event(tree, json_string)
                                        json_string = ""

                    if kill_event.is_set():
                        # We were asked to stop the thread so lets do so.
                        break
                    elif reset_event.is_set():
                        # We need to reset the connection.
                        raise ValueError('Watchdog failed.')

                if kill_event.is_set():
                    # We were asked to stop the thread so lets do so.
                    break
                elif reset_event.is_set():
                    # We need to reset the connection.
                    raise ValueError('Watchdog failed.')

                # Some devices end the response normally from time to time.
                _LOGGING.debug('%s Stream closed by device, reconnecting.',
                               self.name)
                # Others have no working stream: they answer 200 and close it
                # at once, every time. Without a pause that is hundreds of
                # requests a second. It is not a failure, so the stream stays
                # connected, and one that gave an event is not kept waiting.
                if (not got_event and
                        time.monotonic() - connected_at <= STREAM_EMPTY_PAUSE):
                    if kill_event.wait(STREAM_EMPTY_PAUSE):
                        break
                    self.update_stale()

            # RequestException is the base class of every requests error and
            # covers read timeouts, which is how a silently dropped connection
            # surfaces. Anything not caught here kills the stream thread and
            # events stop for good until the integration is reloaded.
            # A 401 goes through here too, so that it gets the same cleanup
            # as any other failure; only its backoff differs. Reading
            # stream.raw raises urllib3's errors, not requests' wrappers.
            except (_StreamCredentialsRefused, ValueError,
                    requests.exceptions.RequestException,
                    urllib3.exceptions.HTTPError) as err:
                fail_count += 1
                watchdog_reset = reset_event.is_set()
                reset_event.clear()
                refusal = isinstance(err, _StreamCredentialsRefused)
                locked = err.locked if refusal else None
                now = time.monotonic()
                if not refusal:
                    # The stream dropped, or the device could not be reached,
                    # for instance because it is rebooting. Once it is back it
                    # can refuse logins until it has finished starting, so
                    # refusals are not counted for a while. Not when refusals
                    # were already counted: then the credentials were refused
                    # before the drop, and slowing down still protects the
                    # account (#158).
                    if not watchdog_reset and auth_failures == 0:
                        grace_until = now + STREAM_AUTH_GRACE
                elif locked is None:
                    if now < grace_until:
                        _LOGGING.debug(
                            '%s refused the event stream soon after it dropped. '
                            'Not counted: the device may still be starting.',
                            self.name)
                    else:
                        auth_failures += 1
                refused = refusal and auth_failures >= STREAM_AUTH_FAILURES
                # The flag says why the stream is down now: any other failure,
                # such as an offline device, clears it. Set before the stream
                # is reported down, so that the callbacks see it.
                auth_flag_changed = refused != self.stream_auth_failed
                self.stream_auth_failed = refused
                if locked is not None:
                    # The device says when it lets this user try again, and
                    # an attempt before then can only make the lock last.
                    backoff = (min(locked, STREAM_AUTH_RETRY_INTERVAL) if locked
                               else STREAM_AUTH_RETRY_INTERVAL)
                    _LOGGING.warning(
                        '%s has locked out this user after failed logins. '
                        'Trying the event stream again in %d seconds.',
                        self.name, backoff + 5)
                elif refused:
                    # The device refuses the credentials. More attempts at the
                    # usual pace can lock the account, so slow down and let the
                    # consumer know. The stream is not given up: a locked
                    # account opens again by itself, and a password that is put
                    # back works again.
                    backoff = STREAM_AUTH_RETRY_INTERVAL
                    if auth_flag_changed:
                        _LOGGING.error(
                            '%s rejected the credentials for the event '
                            'stream. Trying again every %d minutes.',
                            self.name, STREAM_AUTH_RETRY_INTERVAL // 60)
                else:
                    backoff = fail_count * 5
                # A watchdog reset is routine maintenance on a quiet stream,
                # so only report the stream as down once the reconnect also
                # fails, or when the failure came from the connection itself.
                if ((not watchdog_reset or fail_count > 1)
                        and self._stream_connected):
                    self._set_stream_connected(False)
                elif auth_flag_changed:
                    # Already reported down: tell the consumer the reason changed.
                    self._notify_all_callbacks()
                _LOGGING.warning('%s Connection Failed (count=%d). Waiting %ss. Err: %s',
                                 self.name, fail_count, backoff + 5, err)
                parse_string = ""
                json_string = ""
                self.watchdog.stop()
                # Not needed while reconnecting, which clears them itself.
                self._silence_timer.stop()
                self.hik_request_stream.close()
                # disconnect() sets the kill event and then joins this thread
                # with no timeout, so every wait in here is a wait its caller
                # cannot escape. Sleeping the backoff out would hold up a host
                # shutdown for as long as the backoff lasts, and the backoff
                # grows with every failure.
                if kill_event.wait(5):
                    break
                self.update_stale()
                if kill_event.wait(backoff):
                    break

        _LOGGING.debug('Stopping event stream thread for %s', self.name)
        self._set_stream_connected(False)
        self.watchdog.stop()
        self._silence_timer.stop()
        self.hik_request_stream.close()

    def _handle_event(self, tree, raw):
        """Process an event of the stream, and watch for silence after it."""
        self.process_stream(tree, raw)
        self.update_stale()
        # A device that loses power leaves the connection open and silent, and
        # the read times out only after READ_TIMEOUT. Without heartbeats
        # silence is normal, and a device may send an event only when it starts
        # and ends. With them, each one already clears what is not repeated.
        if self._heartbeat_seen and any(
                state[0] is True for states in self.event_states.values()
                for state in states):
            self._silence_timer.pet()
        else:
            self._silence_timer.stop()

    def _silence_handler(self):
        """Clear the active sensors, as the stream has gone silent."""
        if self._stream_connected:
            _LOGGING.debug('%s Nothing on the event stream for %d seconds.',
                           self.name, STREAM_SILENCE_CLEAR)
            self.update_stale()

    def process_stream(self, tree, raw=None):
        """Process incoming event stream packets."""
        raw_etype = self.element_text(tree, 'eventType')
        if raw_etype is None:
            # Nothing identifies the event, so there is nothing to report.
            # Log the packet itself once per root tag (namespace included):
            # without it there is no way to tell from a user's debug log
            # whether the type is missing, nested elsewhere, or sitting in a
            # namespace we did not expect. The raw text keeps the namespace
            # names that ET.tostring would rewrite, and is capped in length.
            if (_LOGGING.isEnabledFor(logging.DEBUG)
                    and tree.tag not in self._logged_untyped_tags):
                self._logged_untyped_tags.add(tree.tag)
                if raw is None:
                    raw = ET.tostring(tree, encoding='unicode')
                _LOGGING.debug(
                    'Alert packet carries no event type, ignoring '
                    '(logged once per root tag): %s',
                    raw[:UNTYPED_PACKET_LOG_LIMIT])
            return

        try:
            etype = SENSOR_MAP[raw_etype.lower()]
        except KeyError:
            # Event type we don't model (e.g. storageDetection); skip
            # quietly rather than logging an error for every packet.
            _LOGGING.debug('Unsupported event type "%s", ignoring.',
                           raw_etype)
            return

        # Since this pasing is different and not really usefull for now, just return without error.
        if len(etype) > 0 and etype == 'Ongoing Events':
            return

        # Every remaining field is optional in practice: devices leave any of
        # them out of a packet. None of them identify the event, so a missing
        # one must not cost us the alert itself.
        estate = self.element_text(tree, 'eventState')

        echid = None
        for idtype in ID_TYPES:
            raw_echid = self.element_text(tree, idtype)
            if raw_echid is None:
                continue
            try:
                # Need to make sure this is actually a number
                echid = int(raw_echid)
                break
            except ValueError:
                # Field must not be an integer
                continue

        try:
            ecount = int(self.element_text(tree, 'activePostCount'))
        except (TypeError, ValueError):
            ecount = 0

        # Optional smart-event detection target (human, vehicle, ...). It can
        # appear at the top level or nested in a detection region entry.
        etarget = tree.find(
            './/%s' % self.element_query('targetType'))
        if etarget is None:
            etarget = tree.find(
                './/%s' % self.element_query('detectionTarget'))
        target_type = etarget.text if etarget is not None else None

        # Take care of keep-alive
        if len(etype) > 0 and etype == 'Video Loss':
            self._heartbeat_seen = True
            self.watchdog.pet()

        # Track state if it's in the event list.
        if len(etype) > 0:
            # A device that reports no state only posts while the event
            # is happening, so the packet itself is the active signal;
            # update_stale() clears it once the posts stop.
            estate = estate is None or estate == 'active'
            with self._states_lock:
                state = self.fetch_attributes(etype, echid)
                if state:
                    old_state = state[0]
                    attr = [estate, echid, ecount,
                            datetime.datetime.now(), target_type]
                    self.update_attributes(etype, echid, attr)
            if state:
                # Determine if state has changed
                # If so, publish, otherwise do nothing.
                if estate != old_state:
                    self.publish_changes(etype, echid)
                self.watchdog.pet()

    def update_stale(self):
        """Update stale active statuses"""
        # Some events don't post an inactive XML, only active.
        # If we don't get an active update for 5 seconds we can
        # assume the event is no longer active and update accordingly.
        cleared = []
        with self._states_lock:
            for etype, echannels in self.event_states.items():
                for eprop in echannels:
                    if eprop[3] is not None:
                        sec_elap = ((datetime.datetime.now()-eprop[3])
                                    .total_seconds())
                        # print('Seconds since last update: {}'.format(sec_elap))
                        if sec_elap > 5 and eprop[0] is True:
                            _LOGGING.debug('Updating stale event %s on CH(%s)',
                                           etype, eprop[1])
                            # Keep the last detection target so consumers can
                            # pair it with the last tripped time.
                            attr = [False, eprop[1], eprop[2],
                                    datetime.datetime.now(),
                                    eprop[4] if len(eprop) > 4 else None]
                            self.update_attributes(etype, eprop[1], attr)
                            cleared.append((etype, eprop[1]))
        for etype, echid in cleared:
            self.publish_changes(etype, echid)

    def publish_changes(self, etype, echid):
        """Post updates for specified event type."""
        _LOGGING.debug('%s Update: %s, %s',
                       self.name, etype, self.fetch_attributes(etype, echid))
        signal = 'ValueChanged.{}'.format(self.cam_id)
        sender = '{}.{}'.format(etype, echid)
        if dispatcher:
            dispatcher.send(signal=signal, sender=sender)

        self._do_update_callback('{}.{}.{}'.format(self.cam_id, etype, echid))

    def fetch_attributes(self, event, channel):
        """Returns attribute list for a given event/channel."""
        try:
            for sensor in self.event_states[event]:
                if sensor[1] == int(channel):
                    return sensor
        except (KeyError, TypeError):
            return None

    def update_attributes(self, event, channel, attr):
        """Update attribute list for current event/channel."""
        try:
            for i, sensor in enumerate(self.event_states[event]):
                if sensor[1] == int(channel):
                    self.event_states[event][i] = attr
        except (KeyError, TypeError):
            _LOGGING.debug('Error updating attributes for: (%s, %s)',
                           event, channel)

    def inject_events(self, events):
        """Inject discovered events into the camera's event_states.

        This allows the camera to track events that wouldn't normally be
        detected, such as those from NVRs with non-standard notification
        methods.

        Args:
            events: Dict mapping event type names to lists of channel numbers.
        """
        for event_name, channels in events.items():
            for channel in channels:
                # Only add if not already present
                if event_name not in self.event_states:
                    self.event_states[event_name] = []

                # Check if this channel is already tracked
                channel_exists = any(
                    sensor[1] == channel for sensor in self.event_states[event_name]
                )
                if not channel_exists:
                    # Add the event state:
                    # [is_active, channel, count, last_update_time, target_type]
                    self.event_states[event_name].append(
                        [False, channel, 0, datetime.datetime.now(), None]
                    )

    def get_recording_days(self, track_id, start_date, end_date):
        """Get days with recordings available.

        Args:
            track_id: The track ID to search (e.g., 101 for channel 1).
            start_date: Start of the search range (datetime).
            end_date: End of the search range (datetime).

        Returns:
            List of RecordingDay objects sorted by date descending.
        """
        days_with_recordings = {}
        url = '%s/ISAPI/ContentMgmt/search' % self.root_url

        # Search in 1-day windows to ensure we get all dates
        window_size = datetime.timedelta(days=1)
        current_start = start_date

        while current_start < end_date:
            current_end = min(current_start + window_size, end_date)

            try:
                # Generate a unique searchID for each request
                search_id = str(uuid.uuid4()).upper()
                search_xml = '''<?xml version="1.0" encoding="utf-8"?>
<CMSearchDescription>
<searchID>{search_id}</searchID>
<trackIDList>
<trackID>{track_id}</trackID>
</trackIDList>
<timeSpanList>
<timeSpan>
<startTime>{start_time}Z</startTime>
<endTime>{end_time}Z</endTime>
</timeSpan>
</timeSpanList>
<maxResults>500</maxResults>
<searchResultPosition>0</searchResultPosition>
<metadataList>
<metadataDescriptor>//recordType.meta.std-cgi.com</metadataDescriptor>
</metadataList>
</CMSearchDescription>'''.format(
                    search_id=search_id,
                    track_id=track_id,
                    start_time=current_start.strftime("%Y-%m-%dT%H:%M:%S"),
                    end_time=current_end.strftime("%Y-%m-%dT%H:%M:%S")
                )

                response = self.hik_request.post(
                    url,
                    data=search_xml,
                    headers={'Content-Type': 'application/xml'},
                    timeout=RECORDING_SEARCH_TIMEOUT
                )

                if response.status_code != requests.codes.ok:
                    current_start = current_end
                    continue

                root = ET.fromstring(response.text)

                # Find all searchMatchItem elements (handle namespace)
                for match in root.iter():
                    if 'searchMatchItem' in match.tag:
                        time_span = None
                        for child in match:
                            if 'timeSpan' in child.tag:
                                time_span = child
                                break
                        if time_span is None:
                            continue

                        start_time_elem = None
                        for child in time_span:
                            if 'startTime' in child.tag:
                                start_time_elem = child
                                break
                        if start_time_elem is None or not start_time_elem.text:
                            continue

                        # Handle Z suffix and parse datetime
                        time_str = start_time_elem.text.replace('Z', '+00:00')
                        try:
                            rec_date = datetime.datetime.fromisoformat(time_str)
                        except ValueError:
                            # Try without timezone
                            time_str = start_time_elem.text.rstrip('Z')
                            try:
                                rec_date = datetime.datetime.fromisoformat(time_str)
                            except ValueError:
                                continue

                        date_key = rec_date.strftime("%Y-%m-%d")
                        if date_key not in days_with_recordings:
                            days_with_recordings[date_key] = RecordingDay(
                                date=rec_date.replace(
                                    hour=0, minute=0, second=0, microsecond=0
                                ),
                                has_recordings=True
                            )

            except (requests.exceptions.RequestException,
                    requests.exceptions.ConnectionError,
                    ET.ParseError) as err:
                _LOGGING.warning('Failed to search recording days: %s', err)

            current_start = current_end

        return sorted(
            days_with_recordings.values(),
            key=lambda x: x.date,
            reverse=True
        )

    def search_recordings(self, track_id, start_time, end_time, max_results=100):
        """Search for recordings in a time range.

        Args:
            track_id: The track ID to search (e.g., 101 for channel 1).
            start_time: Start of the search range (datetime).
            end_time: End of the search range (datetime).
            max_results: Maximum number of results to return.

        Returns:
            List of Recording objects sorted by start_time descending.
        """
        # Generate a unique searchID for each request
        search_id = str(uuid.uuid4()).upper()
        search_xml = '''<?xml version="1.0" encoding="utf-8"?>
<CMSearchDescription>
<searchID>{search_id}</searchID>
<trackIDList>
<trackID>{track_id}</trackID>
</trackIDList>
<timeSpanList>
<timeSpan>
<startTime>{start_time}Z</startTime>
<endTime>{end_time}Z</endTime>
</timeSpan>
</timeSpanList>
<maxResults>{max_results}</maxResults>
<searchResultPosition>0</searchResultPosition>
<metadataList>
<metadataDescriptor>//recordType.meta.std-cgi.com</metadataDescriptor>
</metadataList>
</CMSearchDescription>'''.format(
            search_id=search_id,
            track_id=track_id,
            start_time=start_time.strftime("%Y-%m-%dT%H:%M:%S"),
            end_time=end_time.strftime("%Y-%m-%dT%H:%M:%S"),
            max_results=max_results
        )

        recordings = []

        try:
            response = self.hik_request.post(
                '%s/ISAPI/ContentMgmt/search' % self.root_url,
                data=search_xml,
                headers={'Content-Type': 'application/xml'},
                timeout=RECORDING_SEARCH_TIMEOUT
            )

            if response.status_code == requests.codes.ok:
                root = ET.fromstring(response.text)
                recordings = self._parse_recording_results(root)

        except (requests.exceptions.RequestException,
                requests.exceptions.ConnectionError,
                ET.ParseError) as err:
            _LOGGING.warning('Failed to search recordings: %s', err)

        return recordings

    def download_recording(self, playback_uri, output_stream=None,
                           chunk_size=65536):
        """Download a recording from the camera/NVR.

        Args:
            playback_uri: The playback URI from search_recordings() result.
            output_stream: Optional file-like object to write to.
                If None, returns an iterator yielding chunks of bytes.
            chunk_size: Size of chunks to read (default 64KB).

        Returns:
            If output_stream provided: Total bytes written (int).
            If output_stream is None: Iterator yielding chunks of bytes.

        Raises:
            requests.exceptions.HTTPError: If the server returns an error.

        Example:
            recordings = camera.search_recordings(track_id, start, end)
            playback_uri = recordings[0].playback_uri

            # Stream to file
            with open('recording.mp4', 'wb') as f:
                camera.download_recording(playback_uri, f)

            # Or get iterator
            for chunk in camera.download_recording(playback_uri):
                process(chunk)
        """
        url = '%s/ISAPI/ContentMgmt/download' % self.root_url
        xml_payload = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<downloadRequest>'
            '<playbackURI>{playback_uri}</playbackURI>'
            '</downloadRequest>'
        ).format(playback_uri=playback_uri)

        response = self.hik_request.post(
            url,
            data=xml_payload,
            headers={'Content-Type': 'application/xml'},
            stream=True,
            timeout=(CONNECT_TIMEOUT, DOWNLOAD_TIMEOUT)
        )
        response.raise_for_status()

        if output_stream is not None:
            total = 0
            for chunk in response.iter_content(chunk_size=chunk_size):
                if chunk:
                    output_stream.write(chunk)
                    total += len(chunk)
            return total

        return response.iter_content(chunk_size=chunk_size)

    async def async_download_recording(self, playback_uri,
                                       output_stream=None,
                                       chunk_size=65536):
        """Download a recording asynchronously using aiohttp.

        Requires the ``aiohttp`` package to be installed.

        Args:
            playback_uri: The playback URI from search_recordings() result.
            output_stream: Optional async or sync file-like object to write to.
                If None, returns the full content as bytes.
            chunk_size: Size of chunks to read (default 64KB).

        Returns:
            If output_stream provided: Total bytes written (int).
            If output_stream is None: The downloaded bytes.

        Raises:
            ImportError: If aiohttp is not installed.
            aiohttp.ClientResponseError: If the server returns an error.
        """
        try:
            import aiohttp
        except ImportError:
            raise ImportError(
                "aiohttp is required for async downloads. "
                "Install it with: pip install aiohttp"
            )

        url = '%s/ISAPI/ContentMgmt/download' % self.root_url
        xml_payload = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<downloadRequest>'
            '<playbackURI>{playback_uri}</playbackURI>'
            '</downloadRequest>'
        ).format(playback_uri=playback_uri)

        auth = aiohttp.BasicAuth(self.usr, self.pwd)
        timeout = aiohttp.ClientTimeout(
            sock_connect=CONNECT_TIMEOUT,
            sock_read=DOWNLOAD_TIMEOUT
        )

        async with aiohttp.ClientSession(
            auth=auth, timeout=timeout
        ) as session:
            async with session.post(
                url,
                data=xml_payload,
                headers={'Content-Type': 'application/xml'},
                ssl=self.hik_request.verify if self.hik_request.verify else False
            ) as response:
                response.raise_for_status()

                if output_stream is not None:
                    total = 0
                    async for chunk in response.content.iter_chunked(
                        chunk_size
                    ):
                        if chunk:
                            if hasattr(output_stream, 'write') and \
                               callable(getattr(output_stream.write,
                                                '__call__', None)):
                                result = output_stream.write(chunk)
                                # Support async write
                                if hasattr(result, '__await__'):
                                    await result
                            total += len(chunk)
                    return total

                return await response.read()

    def _parse_recording_results(self, root):
        """Parse search results from XML response.

        Args:
            root: The root element of the XML response.

        Returns:
            List of Recording objects.
        """
        recordings = []

        for match in root.iter():
            if 'searchMatchItem' not in match.tag:
                continue

            try:
                source_id = ''
                track_id_val = 101
                rec_start = None
                rec_end = None
                playback_uri = ''
                content_type = 'video'

                for child in match:
                    tag_name = child.tag.split('}')[-1] if '}' in child.tag else child.tag

                    if tag_name == 'sourceID' and child.text:
                        source_id = child.text
                    elif tag_name == 'trackID' and child.text:
                        try:
                            track_id_val = int(child.text)
                        except ValueError:
                            pass
                    elif tag_name == 'timeSpan':
                        for time_child in child:
                            time_tag = time_child.tag.split('}')[-1] if '}' in time_child.tag else time_child.tag
                            if time_tag == 'startTime' and time_child.text:
                                try:
                                    rec_start = datetime.datetime.fromisoformat(
                                        time_child.text.replace('Z', '+00:00')
                                    )
                                except ValueError:
                                    rec_start = datetime.datetime.fromisoformat(
                                        time_child.text.rstrip('Z')
                                    )
                            elif time_tag == 'endTime' and time_child.text:
                                try:
                                    rec_end = datetime.datetime.fromisoformat(
                                        time_child.text.replace('Z', '+00:00')
                                    )
                                except ValueError:
                                    rec_end = datetime.datetime.fromisoformat(
                                        time_child.text.rstrip('Z')
                                    )
                    elif tag_name == 'mediaSegmentDescriptor':
                        for media_child in child:
                            media_tag = media_child.tag.split('}')[-1] if '}' in media_child.tag else media_child.tag
                            if media_tag == 'playbackURI' and media_child.text:
                                playback_uri = media_child.text
                            elif media_tag == 'contentType' and media_child.text:
                                content_type = media_child.text

                if rec_start is not None and rec_end is not None:
                    recordings.append(Recording(
                        source_id=source_id,
                        track_id=track_id_val,
                        start_time=rec_start,
                        end_time=rec_end,
                        content_type=content_type,
                        playback_uri=playback_uri
                    ))

            except (ValueError, AttributeError):
                continue

        return sorted(recordings, key=lambda x: x.start_time, reverse=True)


def inject_events_into_camera(camera, events):
    """Inject discovered events into the pyhik camera's event_states.

    This allows the camera to track events that wouldn't normally be detected.

    Args:
        camera: A HikCamera instance.
        events: Dict mapping event type names to lists of channel numbers.
    """
    camera.inject_events(events)


def get_video_channels(host, port, username, password, ssl=False,
                       verify_ssl=None):
    """Fetch available video input channels from Hikvision device.

    This queries the ISAPI to discover available camera channels on
    NVRs and standalone cameras.

    Args:
        host: Device hostname or IP address.
        port: HTTP port number.
        username: Authentication username.
        password: Authentication password.
        ssl: Whether to use HTTPS (default False).
        verify_ssl: Whether to verify the device's certificate when HTTPS
            is used. Defaults to the value of ssl, which is how this
            function behaved before the argument existed. Pass False for
            a device with a self-signed certificate.

    Returns:
        List of VideoChannel objects.
    """
    protocol = "https" if ssl else "http"
    parsed = urlparse(host if '://' in str(host) else f'{protocol}://{host}')
    clean_host = parsed.hostname or host
    effective_port = parsed.port or port
    root_url = urlunparse((protocol, f'{clean_host}:{effective_port}', '', '', '', ''))
    channels = []

    session = requests.Session()
    session.auth = HTTPDigestAuth(username, password)
    session.verify = ssl if verify_ssl is None else verify_ssl

    # Try different ISAPI endpoints for channel discovery
    urls = [
        '{}/ISAPI/System/Video/inputs/channels'.format(root_url),
        '{}/ISAPI/ContentMgmt/InputProxy/channels'.format(root_url),
    ]

    response = None
    for url in urls:
        try:
            response = session.get(url, timeout=CONNECT_TIMEOUT)
            if response.status_code == requests.codes.ok:
                break
        except requests.exceptions.RequestException:
            continue

    if response is None or response.status_code != requests.codes.ok:
        # Fall back to streaming channels endpoint
        try:
            response = session.get(
                '{}/ISAPI/Streaming/channels'.format(root_url),
                timeout=CONNECT_TIMEOUT
            )
        except requests.exceptions.RequestException:
            session.close()
            return channels

    if response is None or response.status_code != requests.codes.ok:
        _LOGGING.warning('Unable to fetch video channels from device')
        session.close()
        return channels

    try:
        tree = ET.fromstring(response.text)
    except ET.ParseError as err:
        _LOGGING.error('Failed to parse video channels XML: %s', err)
        session.close()
        return channels

    # Match elements in any namespace; devices disagree on which they use
    namespace = "{*}"

    # Try to find VideoInputChannel elements
    channel_elements = tree.findall(".//{}VideoInputChannel".format(namespace))

    # If not found, try InputProxyChannel
    if not channel_elements:
        channel_elements = tree.findall(".//{}InputProxyChannel".format(namespace))

    # If still not found, try StreamingChannel
    if not channel_elements:
        channel_elements = tree.findall(".//{}StreamingChannel".format(namespace))
        # Streaming channels have different structure - extract unique channel IDs
        seen_channels = set()
        for elem in channel_elements:
            channel_id_elem = elem.find("{}id".format(namespace))
            if channel_id_elem is not None and channel_id_elem.text:
                try:
                    # Channel IDs are formatted as (channel * 100) + stream_type
                    full_id = int(channel_id_elem.text)
                    channel_num = full_id // 100
                    if channel_num > 0 and channel_num not in seen_channels:
                        seen_channels.add(channel_num)
                        name_elem = elem.find("{}channelName".format(namespace))
                        channel_name = (
                            name_elem.text
                            if name_elem is not None and name_elem.text
                            else "Channel {}".format(channel_num)
                        )
                        enabled_elem = elem.find("{}enabled".format(namespace))
                        enabled = (
                            enabled_elem.text.lower() == "true"
                            if enabled_elem is not None and enabled_elem.text
                            else True
                        )
                        channels.append(VideoChannel(
                            id=channel_num,
                            name=channel_name,
                            enabled=enabled
                        ))
                except ValueError:
                    continue
        session.close()
        return channels

    # Process VideoInputChannel or InputProxyChannel elements
    for elem in channel_elements:
        channel_id_elem = elem.find("{}id".format(namespace))
        if channel_id_elem is None or not channel_id_elem.text:
            continue

        try:
            channel_id = int(channel_id_elem.text)
        except ValueError:
            continue

        # Get channel name
        name_elem = elem.find("{}name".format(namespace))
        if name_elem is None or not name_elem.text:
            name_elem = elem.find("{}channelName".format(namespace))
        channel_name = (
            name_elem.text
            if name_elem is not None and name_elem.text
            else "Channel {}".format(channel_id)
        )

        # Check if channel is enabled
        enabled = True
        enabled_elem = elem.find("{}enabled".format(namespace))
        if enabled_elem is not None and enabled_elem.text:
            enabled = enabled_elem.text.lower() == "true"

        # For InputProxyChannel, also check online status
        online_elem = elem.find("{}online".format(namespace))
        if online_elem is not None and online_elem.text:
            enabled = enabled and online_elem.text.lower() == "true"

        channels.append(VideoChannel(
            id=channel_id,
            name=channel_name,
            enabled=enabled
        ))

    session.close()
    return channels
