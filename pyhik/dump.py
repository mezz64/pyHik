"""
pyhik.dump
~~~~~~~~~~
Save a device's image setting documents as it sends them.

Run ``python -m pyhik dump`` (or ``python -m pyhik.dump``). The device and the
login come from the same environment variables as ``python -m pyhik checkisapi``
(``CAMERA_HOST``, ``CAMERA_USERNAME``, ``CAMERA_PASSWORD``, ``CAMERA_PORT``,
``CAMERA_SSL``, ``CAMERA_VERIFY_SSL``) or the options; in a terminal, what is
missing is asked (the password is not echoed). Whether the device is a camera
or an NVR is decided as ``checkisapi`` decides it. For a camera,
or for every camera behind an NVR, it saves the image capabilities and
current values documents, plus the channel list, to a new folder in the
current directory, named ``<model>-<firmware>``. ``--with-events`` also saves the documents the event
side of pyhik reads (triggers, their capabilities, the video channel list and
the motion detection settings), and ``--stream`` records the device's live
event stream for 60 seconds (or the number of seconds given), XML or JSON, as
it arrives. Only read requests are sent; nothing on the device is changed. A
document that cannot be read, or that gets no answer (a camera that is offline
on one channel of an NVR), is listed under "not read" and the others are still
saved; an endpoint refused before another one was tried is listed under "refused"; a rejected login (401) stops at once, as more attempts could lock the
account.

The files are what pyhik parses, so they are useful to report a problem with a
model or to add it to the test fixtures. A ``device-<model>.txt`` summary lists the
model, device type and firmware, and for an NVR the model and firmware of the
camera on each channel; the serial number, MAC address, device name and device
ID are left out. In every document and in the event stream, addresses,
user names, passwords, channel names and card or employee numbers are replaced
with ``REDACTED``, in XML and in JSON; the rest of an image document is saved
byte for byte. In the event stream, pictures attached to events are left
out, up to the stream's next boundary line (their part stays, empty). Look
through the files before sharing them.

Copyright (c) 2016-2026 John Mihalic <https://github.com/mezz64>
Licensed under the MIT license.
"""

import argparse
from datetime import datetime
import getpass
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
import xml.etree.ElementTree as ET

import requests

from pyhik.checkisapi import detect_proxy, settings_from_env
from pyhik.constants import __version__
from pyhik.image import parse_image_channels
from pyhik.isapi import (
    ENDPOINT_DEVICE_INFO,
    ENDPOINT_INPUT_PROXY_CHANNELS,
    REQUEST_TIMEOUT,
    ISAPIAuthError,
    ISAPIClient,
    ISAPIConnectionError,
    ISAPIError,
    RawResponse,
    parse_sub_status,
)

# Image settings of a camera, and of the cameras attached to an NVR.
CAMERA_CHANNELS = "/ISAPI/Image/channels"
NVR_CHANNELS = "/ISAPI/ContentMgmt/ImageProxy/channels"

# Device info fields copied to device-<model>.txt. Everything else (serial number,
# MAC address, device name, device ID, ...) is left out.
SUMMARY_FIELDS = ("model", "deviceType", "firmwareVersion", "firmwareReleasedDate")

# Documents the event side of pyhik (HikCamera) reads, in the order it tries
# them: (file name stem, endpoints, optional). An optional document that a
# device does not offer is noted but not counted as a failure.
EVENT_DOCUMENTS: Tuple[Tuple[str, Tuple[str, ...], bool], ...] = (
    ("event_triggers", ("/ISAPI/Event/triggers", "/Event/triggers"), False),
    ("event_triggers_cap", ("/ISAPI/Event/triggersCap",), True),
    (
        "video_channels",
        (
            "/ISAPI/System/Video/inputs/channels",
            "/ISAPI/ContentMgmt/InputProxy/channels",
            "/ISAPI/Streaming/channels",
        ),
        False,
    ),
    ("motion_detection", ("/ISAPI/System/Video/inputs/channels/1/motionDetection",), True),
)

STREAM_ENDPOINTS = ("/ISAPI/Event/notification/alertStream", "/Event/notification/alertStream")
DEFAULT_STREAM_SECONDS = 60

# Elements (XML) and keys (JSON) whose value is replaced in the documents and the
# stream.
REDACTED_ELEMENTS = (
    "ipAddress", "ipv6Address", "ipV6Address", "macAddress", "hostName",
    "userName", "password", "serialNumber", "deviceID", "deviceName", "channelName",
    "name",  # channel names, which often say where a camera is; people's names
    "cardNo", "employeeNo", "employeeNoString", "phoneNumber",  # door stations
)
_REDACT = re.compile(
    r"<((?:[\w.-]+:)?(?:%s))(\s[^>]*)?>[^<]*</\1>" % "|".join(REDACTED_ELEMENTS)
)
_REDACT_JSON = re.compile(
    r'("(?:%s)"\s*:\s*)("(?:[^"\\]|\\.)*"|-?\d+(?:\.\d+)?)' % "|".join(REDACTED_ELEMENTS)
)
# Addresses anywhere else, in a URL for example.
_IPV4 = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
_MAC = re.compile(r"(?<![0-9A-Fa-f:-])(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}(?![0-9A-Fa-f:-])")

# A part of the stream that holds a picture: its headers, up to the empty line.
_PICTURE_PART = re.compile(
    rb"((?:[\w-]+:[^\r\n]*\r?\n)*?Content-Type:[ \t]*image/[^\r\n]*\r?\n(?:[\w-]+:[^\r\n]*\r?\n)*)(\r?\n)",
    re.I,
)
_CONTENT_LENGTH = re.compile(rb"^(Content-Length:[ \t]*)(\d+)", re.I | re.M)
_TEXT = re.compile(rb"[\t\r\n\x20-\x7e]*")
_EVENT_START = re.compile(rb"<(?:[\w.-]+:)?EventNotificationAlert\b")
_EVENT_END = re.compile(rb"</(?:[\w.-]+:)?EventNotificationAlert\s*>")
_BOUNDARY_PARAMETER = re.compile(r'boundary\s*=\s*(?:"([^"]+)"|([^\s;]+))', re.I)

EXIT_OK = 0
EXIT_PARTIAL = 1  # connected, but some documents could not be read
EXIT_FAILED = 2  # could not connect, or the login was rejected


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child_text(element: ET.Element, name: str) -> str:
    for child in element:
        if _local(child.tag) == name:
            return (child.text or "").strip()
    return ""


def parse_device_info(content: bytes) -> Dict[str, str]:
    """Return the summary fields of a deviceInfo document (empty if unreadable)."""
    try:
        root = ET.fromstring(content.strip())
    except ET.ParseError:
        return {}
    return {name: _child_text(root, name) for name in SUMMARY_FIELDS if _child_text(root, name)}


def parse_channel_ids(content: bytes) -> List[str]:
    """Return the IDs of the ``ImageChannel`` entries of a channel list, in order."""
    try:
        root = ET.fromstring(content.strip())
    except ET.ParseError:
        return []
    nodes = [root] if _local(root.tag) == "ImageChannel" else [
        e for e in root.iter() if _local(e.tag) == "ImageChannel"
    ]
    ids: List[str] = []
    for node in nodes:
        channel_id = _child_text(node, "id")
        if channel_id and channel_id not in ids:
            ids.append(channel_id)
    return ids


def parse_proxy_cameras(content: bytes) -> List[Tuple[str, str, str]]:
    """Return (channel ID, model, firmware) of each camera in an NVR's camera list.

    Only these are read from ``/ISAPI/ContentMgmt/InputProxy/channels``: the list
    also holds addresses, user names and passwords. A field the NVR does not
    give is empty.
    """
    try:
        root = ET.fromstring(content.strip())
    except ET.ParseError:
        return []
    cameras = []
    for channel in root.iter():
        if _local(channel.tag) != "InputProxyChannel":
            continue
        channel_id = _child_text(channel, "id")
        if not channel_id:
            continue
        found = {"model": "", "firmwareVersion": ""}
        for descriptor in channel:
            if _local(descriptor.tag) == "sourceInputPortDescriptor":
                for name in found:
                    found[name] = _child_text(descriptor, name)
        cameras.append((channel_id, found["model"], found["firmwareVersion"]))
    return cameras


def safe_name(text: str) -> str:
    """Turn a model name into something safe for a file name."""
    return re.sub(r"[^A-Za-z0-9._-]+", "_", text).strip("_") or "unknown"


def folder_name(info: Dict[str, str]) -> str:
    """The name of a device's folder, as the test fixtures name them: <model>-<firmware>.

    A device that does not say its model gets the time instead.
    """
    if not info.get("model"):
        return "pyhik-dump-%s" % datetime.now().strftime("%Y%m%d-%H%M%S")
    return "%s-%s" % (safe_name(info["model"]), safe_name(info.get("firmwareVersion") or "firmware-unknown"))


def new_folder(name: str) -> Path:
    """Make a folder in the current directory: <name>, or <name>-2, -3, ... when it is
    there already, so that the files of an earlier dump are never mixed with these."""
    folder = Path(name)
    number = 1
    while True:
        try:
            folder.mkdir()
            return folder
        except FileExistsError:
            number += 1
            folder = Path("%s-%d" % (name, number))


def redact(text: str) -> str:
    """Replace addresses, user names, passwords and names with REDACTED.

    In XML elements and JSON keys, and any IPv4 or MAC address elsewhere.
    """
    text = _REDACT.sub(lambda m: "<%s%s>REDACTED</%s>" % (m.group(1), m.group(2) or "", m.group(1)), text)
    text = _REDACT_JSON.sub(lambda m: '%s"REDACTED"' % m.group(1), text)
    text = _IPV4.sub("REDACTED", text)
    return _MAC.sub("REDACTED", text)


def redact_bytes(content: bytes) -> bytes:
    """:func:`redact` for a document as it came: every other byte is kept."""
    return redact(content.decode("utf-8", "surrogateescape")).encode("utf-8", "surrogateescape")


def stream_boundary(content_type: str) -> Optional[bytes]:
    """The multipart boundary of an alert stream, from its Content-Type header."""
    match = _BOUNDARY_PARAMETER.search(content_type or "")
    if match is None:
        return None
    return (match.group(1) or match.group(2)).encode("latin-1")


def _boundary_in(content: bytes) -> Optional[bytes]:
    """The boundary a multipart stream opens with (``--boundary``), if it does."""
    match = re.match(rb"\s*--([^\s-][^\r\n]*?)[ \t]*\r?\n", content)
    return match.group(1) if match else None


def strip_pictures(content: bytes, boundary: Optional[bytes] = None) -> Tuple[bytes, int]:
    """Leave the pictures out of an alert stream: each picture part stays, empty.

    The part's headers are kept, with ``Content-Length: 0``, so the framing pyhik
    reads is the device's own. A picture ends at the next boundary line, with the
    boundary the stream gives (``boundary``, from its Content-Type header, else the
    line it opens with): its length is not trusted, and a JPEG can hold the bytes
    of any shorter marker. A part that says ``Content-Length: 0`` and holds only
    text up to that line has no picture: the text is the device's own framing and
    is kept. Without a boundary, a picture with a length ends there, and one
    without a length takes the rest of the stream with it. Returns the stream and
    how many pictures were left out.
    """
    boundary = boundary or _boundary_in(content)
    next_part = (
        re.compile(rb"\r?\n--" + re.escape(boundary) + rb"(?:--)?[ \t]*(?:\r?\n|$)")
        if boundary else None
    )
    pieces: List[bytes] = []
    position = 0
    pictures = 0
    while True:
        match = _PICTURE_PART.search(content, position)
        if match is None:
            break
        headers, blank = match.group(1), match.group(2)
        start = match.end()
        length = _CONTENT_LENGTH.search(headers)
        if next_part is not None:
            found = next_part.search(content, start)
            end = found.start() if found else len(content)
            if length is not None and int(length.group(2)) == 0 and _TEXT.fullmatch(content[start:end]):
                end = start
        elif length is not None:
            end = start + int(length.group(2))
        else:
            end = len(content)
        if length is not None:
            headers = _CONTENT_LENGTH.sub(lambda m: m.group(1) + b"0", headers, count=1)
        if end > start:
            pictures += 1
        pieces += [content[position:match.start()], headers, blank]
        position = end
    pieces.append(content[position:])
    return b"".join(pieces), pictures


def _whole_event(part: bytes) -> bool:
    """Whether a part of a stream holds a whole event: XML up to its closing tag, or JSON that parses."""
    start = _EVENT_START.search(part)
    if start is not None:
        return _EVENT_END.search(part, start.end()) is not None
    brace = part.find(b"{")
    if brace < 0:
        return False
    try:
        json.JSONDecoder().raw_decode(part[brace:].decode("utf-8"))  # an object, as it opens with "{"
    except ValueError:  # cut off, or not UTF-8
        return False
    return True


def complete_parts(content: bytes, boundary: Optional[bytes] = None) -> Tuple[bytes, bool]:
    """Cut a recorded alert stream back to its last whole part.

    The recording ends at its end time wherever the data is, often in the middle
    of an event, which the stream reader then cannot parse. The last part is kept
    when it holds a whole event (XML up to its closing tag, or JSON that parses),
    or nothing but white space; otherwise the stream ends where the boundary line
    of that part starts (``boundary``, from the Content-Type header, else the line
    the stream opens with). A stream without a boundary loses an XML event left
    open at its end, from the line it starts on. Returns the stream and whether
    anything was cut.
    """
    boundary = boundary or _boundary_in(content)
    if boundary:
        # Not the closing boundary (--boundary--): the part before it may be cut off too.
        lines = list(re.finditer(rb"(?:^|\r?\n)--" + re.escape(boundary) + rb"[ \t]*(?:\r?\n|$)", content))
        if not lines:
            return content, False
        last = lines[-1]
        part = content[last.end():]
        if not part.strip() or _whole_event(part):
            return content, False
        return content[:last.start()], True
    starts = list(_EVENT_START.finditer(content))
    if not starts or _EVENT_END.search(content, starts[-1].end()) is not None:
        return content, False
    return content[:content.rfind(b"\n", 0, starts[-1].start()) + 1], True


def clean_stream(content: bytes, boundary: Optional[bytes] = None) -> Tuple[bytes, int, int, bool]:
    """Make a recorded alert stream safe to share, and keep it as it came.

    Pictures are left out (see :func:`strip_pictures`) and :func:`redact` is
    applied; everything else is the stream byte for byte, boundaries and part
    headers included, so that it can be used as a test fixture of the stream
    parser. Returns the stream, the number of events (XML or JSON), the number of
    pictures left out, and whether it holds JSON.
    """
    content, pictures = strip_pictures(content, boundary)
    text = content.decode("utf-8", "surrogateescape")
    events = len(re.findall(r"<(?:[\w.-]+:)?EventNotificationAlert\b", text))
    json_events = len(re.findall(r'"eventType"\s*:', text))
    is_json = bool(json_events) or bool(re.search(r"content-type:\s*application/json", text, re.I))
    cleaned = redact(text).encode("utf-8", "surrogateescape")
    return cleaned, events + json_events, pictures, is_json


def _open_stream(client: ISAPIClient, endpoint: str, read_timeout: float) -> Any:
    """Open the alert stream with the client's session and authentication."""
    client._detect_auth_method()  # pylint: disable=protected-access
    try:
        return client._session.get(  # pylint: disable=protected-access
            "%s%s" % (client.base_url, endpoint),
            auth=client._auth,  # pylint: disable=protected-access
            stream=True,
            timeout=(REQUEST_TIMEOUT, read_timeout),
        )
    except requests.exceptions.RequestException as err:
        raise ISAPIConnectionError("Cannot open the event stream: %s" % err) from err


def record_stream(
    open_stream: Callable[[str, float], Any],
    seconds: float,
    clock: Callable[[], float] = time.monotonic,
) -> Tuple[Optional[bytes], str, str]:
    """Record the alert stream for ``seconds``.

    Returns the bytes received (None if it could not be opened), the endpoint
    used or the reason it failed, and the stream's Content-Type header (it
    names the multipart boundary). The recording also ends when the device
    closes the stream or stays silent past the end.
    """
    response = None
    endpoint = STREAM_ENDPOINTS[0]
    for endpoint in STREAM_ENDPOINTS:
        response = open_stream(endpoint, seconds + 5)
        if response.status_code != 404:
            break
        response.close()
    if response is None or response.status_code != 200:
        status = response.status_code if response is not None else 0
        return None, "%s: HTTP %d" % (endpoint, status), ""
    content_type = str(getattr(response, "headers", {}).get("Content-Type", ""))

    deadline = clock() + seconds
    chunks: List[bytes] = []
    try:
        # Small reads, like pyhik's own stream reader, so the end time is noticed
        # even when the device does not use chunked transfer encoding.
        for chunk in response.iter_content(chunk_size=512):
            if chunk:
                chunks.append(chunk)
            if clock() >= deadline:
                break
    except requests.exceptions.RequestException:
        pass  # silence past the end, or the device closed the stream: keep what arrived
    finally:
        response.close()
    return b"".join(chunks), endpoint, content_type


def _describe(response: RawResponse) -> str:
    sub_status = parse_sub_status(response.content)
    return "HTTP %d%s" % (response.status_code, " (%s)" % sub_status if sub_status else "")


def _describe_error(err: ISAPIError) -> str:
    if isinstance(err, ISAPIConnectionError):
        return "no answer (%s)" % err
    if err.status_code:
        return "HTTP %d%s" % (err.status_code, " (%s)" % err.sub_status if err.sub_status else "")
    return str(err)


class _LoginRejected(Exception):
    """A 401 in the middle of the dump: nothing more is sent."""

    def __init__(self, endpoint: str) -> None:
        super().__init__(endpoint)
        self.endpoint = endpoint


class _Detection:
    """What :func:`pyhik.checkisapi.detect_proxy` asks of a client, from what the dump reads.

    The device type is the one the dump has already read (none is asked again), and
    each channel list is read once, raw, so that the bytes saved are the ones the
    detection saw. A list that could not be read keeps its error, so that it is not
    asked again either.
    """

    def __init__(self, client: ISAPIClient, device_type: str, info_problem: str) -> None:
        self._client = client
        self._device_type = device_type
        self._info_problem = info_problem
        self.listings: Dict[bool, Any] = {}  # proxy -> bytes, or the error

    def get_device_type(self) -> str:
        if not self._device_type:
            raise ISAPIError("the device information gave no type (%s)" % self._info_problem)
        return self._device_type

    def get_image_channels(self, proxy: bool = False) -> List[Any]:
        try:
            content = self._client._get_raw_ok(  # pylint: disable=protected-access
                NVR_CHANNELS if proxy else CAMERA_CHANNELS
            )
        except ISAPIError as err:
            self.listings[bool(proxy)] = err
            raise
        self.listings[bool(proxy)] = content
        try:
            return parse_image_channels(content)
        except ET.ParseError as err:
            raise ISAPIError("Invalid image channel list XML: %s" % err) from err


def dump(
    client: ISAPIClient,
    output: Optional[Path] = None,
    proxy: Optional[bool] = None,
    channels: Optional[Sequence[str]] = None,
    log: Callable[[str], None] = print,
    with_events: bool = False,
    stream_seconds: Optional[float] = None,
    open_stream: Optional[Callable[[str, float], Any]] = None,
) -> int:
    """Save the device's image documents to a folder. Returns an exit code.

    Args:
        client: A connected client.
        output: Folder for the files; created if needed. None for a new folder in
            the current directory, named <model>-<firmware>.
        proxy: True for an NVR, False for a camera, None to decide from the
            device type.
        channels: Channel IDs to save; None for all listed channels.
        log: Where progress messages go.
        with_events: Also save the documents the event side of pyhik reads.
        stream_seconds: Also record the live event stream for this long.
        open_stream: Opens the event stream; the client's session by default.
    """
    info_response = client.request_raw("GET", ENDPOINT_DEVICE_INFO)
    if info_response.status_code == 401:
        log("The device rejected the username or password.")
        return EXIT_FAILED
    info = parse_device_info(info_response.content) if info_response.ok else {}
    info_problem = "" if info_response.ok else _describe(info_response)
    if info_problem:
        log("Could not read the device info: %s" % info_problem)

    model = info.get("model", "")
    device_type = info.get("deviceType", "")
    prefix = safe_name(model)
    log("Device: %s, type %s, firmware %s" % (
        model or "unknown model",
        device_type or "unknown",
        info.get("firmwareVersion", "unknown"),
    ))

    # Camera or NVR, as checkisapi decides it: the device type, else the endpoints.
    detection = _Detection(client, device_type, info_problem or "not given")
    try:
        proxy = detect_proxy(detection, proxy, log)
    except ISAPIAuthError as err:
        if err.status_code != 403:
            log("The device rejected the username or password.")
            return EXIT_FAILED
        proxy = bool(proxy)  # not permitted: the documents will say so one by one
    except ISAPIConnectionError:
        proxy = bool(proxy)  # the listing keeps the error
    base = NVR_CHANNELS if proxy else CAMERA_CHANNELS
    log("Reading %s image settings from %s" % ("NVR (proxied camera)" if proxy else "camera", base))

    if output is None:
        output = new_folder(folder_name(info))
    else:
        output.mkdir(parents=True, exist_ok=True)
    saved: List[str] = []
    problems: List[Tuple[str, str]] = []
    refused: List[Tuple[str, str]] = []
    not_offered: List[str] = []
    notes: List[str] = []
    stopped: List[str] = []

    def get(endpoint: str, note: bool = True) -> Optional[RawResponse]:
        """GET a document. None when it gets no answer (noted unless note is False); a 401
        stops the dump."""
        try:
            response = client.request_raw("GET", endpoint)
        except ISAPIConnectionError as err:
            if note:
                problems.append((endpoint, _describe_error(err)))
            log("  %s: %s" % (endpoint, _describe_error(err)))
            return None
        if response.status_code == 401:
            raise _LoginRejected(endpoint)
        return response

    def save(endpoint: str, filename: str) -> Optional[bytes]:
        response = get(endpoint)
        if response is None:
            return None
        if not response.ok:
            problems.append((endpoint, _describe(response)))
            log("  %s: %s" % (endpoint, _describe(response)))
            return None
        (output / filename).write_bytes(redact_bytes(response.content))
        saved.append(filename)
        log("  %s -> %s" % (endpoint, filename))
        return response.content

    def save_first(endpoints: Sequence[str], filename: str, optional: bool) -> None:
        """Save the first endpoint that answers, redacted.

        Every endpoint refused before the last one tried is noted with its status:
        what HikCamera does next can depend on each of them.
        """
        reason = ""
        for position, endpoint in enumerate(endpoints):
            if position:
                refused.append((endpoints[position - 1], reason))
            response = get(endpoint)
            if response is None:
                return  # no answer: noted, and the next endpoint would wait as long
            if response.ok:
                (output / filename).write_text(redact(response.text), encoding="utf-8")
                saved.append(filename)
                notes.append("%s: %s" % (filename, endpoint))
                log("  %s -> %s" % (endpoint, filename))
                return
            reason = _describe(response)
            log("  %s: %s" % (endpoint, reason))
        if optional:
            not_offered.append(endpoints[-1])
        else:
            problems.append((endpoints[-1], reason))

    def without_host(reason: str) -> str:
        """A connection error names the device's host, which may be a name or an address."""
        host = getattr(client, "host", "")
        return redact(reason.replace(host, "the device") if host else reason)

    cameras: List[str] = []
    try:
        listing_name = "image_channels_list-%s.xml" % prefix
        known = detection.listings.get(bool(proxy))
        if isinstance(known, bytes):
            (output / listing_name).write_bytes(redact_bytes(known))
            saved.append(listing_name)
            log("  %s -> %s" % (base, listing_name))
            listing: Optional[bytes] = known
        elif isinstance(known, ISAPIError):
            problems.append((base, _describe_error(known)))
            listing = None
        else:
            listing = save(base, listing_name)
        if channels is None:
            channels = parse_channel_ids(listing) if listing is not None else []
            if not channels and not proxy:
                # Some cameras do not list their channels; the first one is 1.
                channels = ["1"]
        if not channels:
            log("No channels to read.")

        for channel in channels:
            endpoint = "%s/%s" % (base, channel)
            before = len(problems)
            save("%s/capabilities" % endpoint, "image_capabilities-%s-ch%s.xml" % (prefix, safe_name(channel)))
            if problems[before:] and problems[-1][1].startswith("no answer"):
                # The camera on this channel is offline: its values would wait as long.
                problems.append((endpoint, "skipped: the channel did not answer"))
                continue
            save(endpoint, "image_values-%s-ch%s.xml" % (prefix, safe_name(channel)))

        if proxy:
            # The image documents of an NVR's cameras do not say which camera they are.
            response = get(ENDPOINT_INPUT_PROXY_CHANNELS, note=False)
            if response is not None and response.ok:
                for channel_id, camera_model, firmware in parse_proxy_cameras(response.content):
                    cameras.append("camera on channel %s: %s, firmware %s" % (
                        channel_id, camera_model or "model not given", firmware or "not given"))
                log("  %s: %d camera(s)" % (ENDPOINT_INPUT_PROXY_CHANNELS, len(cameras)))
            elif response is not None:
                cameras.append("camera models: not read (%s)" % _describe(response))
                log("  %s: %s" % (ENDPOINT_INPUT_PROXY_CHANNELS, _describe(response)))
            else:
                cameras.append("camera models: not read (no answer)")

        if with_events:
            log("Reading the event documents")
            for stem, endpoints, optional in EVENT_DOCUMENTS:
                save_first(endpoints, "%s-%s.xml" % (stem, prefix), optional)

        if stream_seconds:
            log("Recording the event stream for %g seconds (trigger some events now)" % stream_seconds)
            opener = open_stream or (lambda endpoint, timeout: _open_stream(client, endpoint, timeout))
            try:
                content, used, content_type = record_stream(opener, stream_seconds)
            except ISAPIConnectionError as err:
                content, used, content_type = None, _describe_error(err), ""
            if content is None:
                problems.append(("event stream", used))
                log("  event stream: %s" % used)
            else:
                # Every part saved is whole, so that the file is a test fixture as it is.
                content, cut = complete_parts(content, stream_boundary(content_type))
                cleaned, events, pictures, is_json = clean_stream(content, stream_boundary(content_type))
                # As the test fixtures are named: alert_stream_json-<model>.txt for JSON.
                filename = "alert_stream%s-%s.txt" % ("_json" if is_json else "", prefix)
                (output / filename).write_bytes(cleaned)
                saved.append(filename)
                notes.append(
                    "%s: %s, %g s, %d event(s)%s, %d picture(s) left out%s"
                    % (filename, used, stream_seconds, events, " (JSON)" if is_json else "", pictures,
                       ", the last part left out as the recording ended in it" if cut else "")
                )
                log("  %s -> %s (%d events)" % (used, filename, events))
    except _LoginRejected as rejected:
        stopped.append("stopped: the device rejected the login at %s (HTTP 401); nothing more was "
                       "sent, as more attempts could lock the account" % rejected.endpoint)
        log("  %s: HTTP 401. Stopping: nothing more is sent." % rejected.endpoint)
        if channels is None:
            channels = []

    lines = ["%s: %s" % (name, info[name]) for name in SUMMARY_FIELDS if name in info]
    lines += [
        "endpoints: %s" % ("NVR proxy" if proxy else "camera"),
        "channels: %s" % (", ".join(channels) or "none"),
        "pyhik: %s" % __version__,
        "captured: %s" % datetime.now().astimezone().isoformat(timespec="seconds"),
    ]
    lines += cameras
    lines += notes
    lines += ["refused: %s (%s)" % refusal for refusal in refused]
    lines += ["not offered: %s" % endpoint for endpoint in not_offered]
    lines += ["not read: %s (%s)" % (endpoint, without_host(reason)) for endpoint, reason in problems]
    lines += stopped
    summary = "device-%s.txt" % prefix
    (output / summary).write_text("\n".join(lines) + "\n", encoding="utf-8")

    log("Saved %d file(s) and %s in %s" % (len(saved), summary, output.resolve()))
    log("Look through the files, zip the folder, and attach it to an issue at "
        "https://github.com/mezz64/pyHik/issues/new/choose: pick \"Share a device's files\" if the "
        "device works (its files can then go into pyhik's tests), or \"Camera\" or \"NVR\" to report "
        "a problem. CONTRIBUTING.md shows how to add the folder to test/fixtures/devices/ yourself.")
    if stopped:
        return EXIT_FAILED
    return EXIT_PARTIAL if problems else EXIT_OK


def _ask(prompt: str, secret: bool = False) -> str:
    """Ask in a terminal; without one (``docker exec`` without ``-it``), give nothing."""
    if not sys.stdin.isatty():
        return ""
    try:
        return (getpass.getpass(prompt) if secret else input(prompt)).strip()
    except EOFError:
        return ""


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Command line entry point."""
    parser = argparse.ArgumentParser(
        prog="python -m pyhik dump",
        description="Save a Hikvision device's documents, for an issue or the test fixtures (read-only).",
        epilog="The device and the login come from CAMERA_HOST, CAMERA_USERNAME (default admin), "
               "CAMERA_PASSWORD, CAMERA_PORT, CAMERA_SSL and CAMERA_VERIFY_SSL, as for "
               "python -m pyhik checkisapi; the options win over them. In a terminal, what is "
               "missing is asked.",
    )
    parser.add_argument("--host", help="hostname or IP address (default: CAMERA_HOST)")
    parser.add_argument("--username", help="user name (default: CAMERA_USERNAME, else admin)")
    parser.add_argument("--port", type=int, default=None,
                        help="HTTP(S) port (default: CAMERA_PORT, else 80, or 443 with HTTPS)")
    parser.add_argument("--ssl", action="store_true", help="use HTTPS (default: CAMERA_SSL)")
    parser.add_argument("--no-verify", action="store_true",
                        help="do not verify the HTTPS certificate (default: CAMERA_VERIFY_SSL=0)")
    parser.add_argument("--channel", action="append", help="only this channel ID (repeatable)")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--nvr", dest="proxy", action="store_const", const=True,
                       help="read the cameras behind an NVR (detected automatically)")
    group.add_argument("--camera", dest="proxy", action="store_const", const=False,
                       help="read a camera's own settings (detected automatically)")
    parser.add_argument(
        "--with-events", action="store_true",
        help="also save the event documents (triggers, video channels, motion detection)",
    )
    parser.add_argument(
        "--stream", nargs="?", type=int, const=DEFAULT_STREAM_SECONDS, default=None,
        metavar="SECONDS",
        help="also record the live event stream (default %d seconds)" % DEFAULT_STREAM_SECONDS,
    )
    parser.add_argument(
        "--output", type=Path,
        help="folder for the files (default: a new <model>-<firmware> folder in the current directory)",
    )
    args = parser.parse_args(argv)
    if args.stream is not None and args.stream <= 0:
        parser.error("--stream needs a number of seconds above 0")

    host = args.host or os.environ.get("CAMERA_HOST", "").strip() or _ask("Hostname or IP address: ")
    username = (args.username or os.environ.get("CAMERA_USERNAME", "").strip()
                or _ask("Username [admin]: ") or None)
    password = None
    if not os.environ.get("CAMERA_PASSWORD"):
        password = _ask("Password: ", secret=True) or None
    if not host or (password is None and not os.environ.get("CAMERA_PASSWORD")):
        print("Give the device and the password: set CAMERA_HOST (or --host) and CAMERA_PASSWORD, "
              "or run it in a terminal to type them.", file=sys.stderr)
        return EXIT_FAILED

    settings = settings_from_env(
        password=password, host=host, port=args.port, username=username,
        ssl=True if args.ssl else None, verify_ssl=False if args.no_verify else None,
    )
    client = ISAPIClient(**settings)
    try:
        return dump(
            client,
            args.output,
            proxy=args.proxy,
            channels=args.channel,
            with_events=args.with_events,
            stream_seconds=args.stream,
        )
    except ISAPIConnectionError as err:
        print("Could not reach %s: %s" % (settings["host"], err), file=sys.stderr)
        return EXIT_FAILED
    finally:
        client.close()


if __name__ == "__main__":
    sys.exit(main())
