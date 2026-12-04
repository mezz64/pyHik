"""
pyhik.dump
~~~~~~~~~~
Save a device's image setting documents exactly as it sends them.

Run ``python -m pyhik.dump`` and answer the prompts (hostname or IP
address, username and password; the password is not echoed). For a camera,
or for every camera behind an NVR, it saves the image capabilities and
current values documents, plus the channel list, to a new folder in the
current directory. ``--with-events`` also saves the documents the event
side of pyhik reads (triggers, their capabilities, the video channel list and
the motion detection settings), and ``--stream`` records the device's live
event stream for 60 seconds (or the number of seconds given), XML or JSON, as
it arrives. Only read requests are sent; nothing on the device is changed.

The files are what pyhik parses, so they are useful to report a problem with a
model or to add it to the test fixtures. A ``device-<model>.txt`` summary lists the
model, device type and firmware, and for an NVR the model and firmware of the
camera on each channel; the serial number, MAC address, device name and device
ID are left out. The image documents are saved byte for byte and
hold settings only. In the event documents and the event stream, addresses,
user names, passwords, channel names and card or employee numbers are replaced
with ``REDACTED``, in XML and in JSON, and pictures attached to events are left
out (their part stays, empty). Look through the files before sharing them.

Copyright (c) 2016-2026 John Mihalic <https://github.com/mezz64>
Licensed under the MIT license.
"""

import argparse
from datetime import datetime
import getpass
import os
from pathlib import Path
import re
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
import xml.etree.ElementTree as ET

import requests

from pyhik.constants import __version__
from pyhik.isapi import (
    ENDPOINT_DEVICE_INFO,
    ENDPOINT_INPUT_PROXY_CHANNELS,
    REQUEST_TIMEOUT,
    ISAPIClient,
    ISAPIConnectionError,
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

# Elements (XML) and keys (JSON) whose value is replaced in the event documents
# and the stream.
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
_NEXT_BOUNDARY = re.compile(rb"\r?\n--")

PASSWORD_ENV = "PYHIK_PASSWORD"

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


def is_nvr(device_type: str) -> bool:
    """Return True for a recorder (NVR, DVR, ...), whose cameras are reached by proxy."""
    upper = device_type.upper()
    return "NVR" in upper or "DVR" in upper


def safe_name(text: str) -> str:
    """Turn a model name into something safe for a file name."""
    return re.sub(r"[^A-Za-z0-9._-]+", "_", text).strip("_") or "unknown"


def redact(text: str) -> str:
    """Replace addresses, user names, passwords and names with REDACTED.

    In XML elements and JSON keys, and any IPv4 or MAC address elsewhere.
    """
    text = _REDACT.sub(lambda m: "<%s%s>REDACTED</%s>" % (m.group(1), m.group(2) or "", m.group(1)), text)
    text = _REDACT_JSON.sub(lambda m: '%s"REDACTED"' % m.group(1), text)
    text = _IPV4.sub("REDACTED", text)
    return _MAC.sub("REDACTED", text)


def strip_pictures(content: bytes) -> Tuple[bytes, int]:
    """Leave the pictures out of an alert stream: each picture part stays, empty.

    The part's headers are kept, with ``Content-Length: 0``, so the framing pyhik
    reads is the device's own. A part without a length ends at the next boundary.
    Returns the stream and how many pictures were left out.
    """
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
        if length is not None:
            end = start + int(length.group(2))
            headers = _CONTENT_LENGTH.sub(lambda m: m.group(1) + b"0", headers, count=1)
        else:
            boundary = _NEXT_BOUNDARY.search(content, start)
            end = boundary.start() if boundary else len(content)
        if end > start:
            pictures += 1
        pieces += [content[position:match.start()], headers, blank]
        position = end
    pieces.append(content[position:])
    return b"".join(pieces), pictures


def clean_stream(content: bytes) -> Tuple[bytes, int, int, bool]:
    """Make a recorded alert stream safe to share, and keep it as it came.

    Pictures are left out and :func:`redact` is applied; everything else is the
    stream byte for byte, boundaries and part headers included, so that it can be
    used as a test fixture of the stream parser. Returns the stream, the number of
    events (XML or JSON), the number of pictures left out, and whether it holds JSON.
    """
    content, pictures = strip_pictures(content)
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
) -> Tuple[Optional[bytes], str]:
    """Record the alert stream for ``seconds``.

    Returns the bytes received (None if it could not be opened) and the
    endpoint used or the reason it failed. The recording also ends when the
    device closes the stream or stays silent past the end.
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
        return None, "%s: HTTP %d" % (endpoint, status)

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
    return b"".join(chunks), endpoint


def _describe(response: RawResponse) -> str:
    sub_status = parse_sub_status(response.content)
    return "HTTP %d%s" % (response.status_code, " (%s)" % sub_status if sub_status else "")


def dump(
    client: ISAPIClient,
    output: Path,
    proxy: Optional[bool] = None,
    channels: Optional[Sequence[str]] = None,
    log: Callable[[str], None] = print,
    with_events: bool = False,
    stream_seconds: Optional[float] = None,
    open_stream: Optional[Callable[[str, float], Any]] = None,
) -> int:
    """Save the device's image documents to ``output``. Returns an exit code.

    Args:
        client: A connected client.
        output: Folder for the files; created if needed.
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
    if not info_response.ok:
        log("Could not read the device info: %s" % _describe(info_response))

    model = info.get("model", "")
    device_type = info.get("deviceType", "")
    if proxy is None:
        proxy = is_nvr(device_type)
    base = NVR_CHANNELS if proxy else CAMERA_CHANNELS
    prefix = safe_name(model)
    log("Device: %s, type %s, firmware %s" % (
        model or "unknown model",
        device_type or "unknown",
        info.get("firmwareVersion", "unknown"),
    ))
    log("Reading %s image settings from %s" % ("NVR (proxied camera)" if proxy else "camera", base))

    output.mkdir(parents=True, exist_ok=True)
    saved: List[str] = []
    problems: List[Tuple[str, str]] = []
    not_offered: List[str] = []
    notes: List[str] = []

    def save(endpoint: str, filename: str) -> Optional[bytes]:
        response = client.request_raw("GET", endpoint)
        if not response.ok:
            problems.append((endpoint, _describe(response)))
            log("  %s: %s" % (endpoint, _describe(response)))
            return None
        (output / filename).write_bytes(response.content)
        saved.append(filename)
        log("  %s -> %s" % (endpoint, filename))
        return response.content

    def save_first(endpoints: Sequence[str], filename: str, optional: bool) -> None:
        """Save the first endpoint that answers, redacted."""
        for endpoint in endpoints:
            response = client.request_raw("GET", endpoint)
            if response.ok:
                (output / filename).write_text(redact(response.text), encoding="utf-8")
                saved.append(filename)
                notes.append("%s: %s" % (filename, endpoint))
                log("  %s -> %s" % (endpoint, filename))
                return
            log("  %s: %s" % (endpoint, _describe(response)))
        if optional:
            not_offered.append(endpoints[-1])
        else:
            problems.append((endpoints[-1], _describe(response)))

    listing = save(base, "image_channels_list-%s.xml" % prefix)
    if channels is None:
        channels = parse_channel_ids(listing) if listing is not None else []
        if not channels and not proxy:
            # Some cameras do not list their channels; the first one is 1.
            channels = ["1"]
    if not channels:
        log("No channels to read.")

    for channel in channels:
        endpoint = "%s/%s" % (base, channel)
        save("%s/capabilities" % endpoint, "image_capabilities-%s-ch%s.xml" % (prefix, safe_name(channel)))
        save(endpoint, "image_values-%s-ch%s.xml" % (prefix, safe_name(channel)))

    cameras: List[str] = []
    if proxy:
        # The image documents of an NVR's cameras do not say which camera they are.
        response = client.request_raw("GET", ENDPOINT_INPUT_PROXY_CHANNELS)
        if response.ok:
            for channel_id, camera_model, firmware in parse_proxy_cameras(response.content):
                cameras.append("camera on channel %s: %s, firmware %s" % (
                    channel_id, camera_model or "model not given", firmware or "not given"))
            log("  %s: %d camera(s)" % (ENDPOINT_INPUT_PROXY_CHANNELS, len(cameras)))
        else:
            cameras.append("camera models: not read (%s)" % _describe(response))
            log("  %s: %s" % (ENDPOINT_INPUT_PROXY_CHANNELS, _describe(response)))

    if with_events:
        log("Reading the event documents")
        for stem, endpoints, optional in EVENT_DOCUMENTS:
            save_first(endpoints, "%s-%s.xml" % (stem, prefix), optional)

    if stream_seconds:
        log("Recording the event stream for %g seconds (trigger some events now)" % stream_seconds)
        opener = open_stream or (lambda endpoint, timeout: _open_stream(client, endpoint, timeout))
        content, used = record_stream(opener, stream_seconds)
        if content is None:
            problems.append(("event stream", used))
            log("  event stream: %s" % used)
        else:
            cleaned, events, pictures, is_json = clean_stream(content)
            # As the test fixtures are named: alert_stream_json-<model>.txt for JSON.
            filename = "alert_stream%s-%s.txt" % ("_json" if is_json else "", prefix)
            (output / filename).write_bytes(cleaned)
            saved.append(filename)
            notes.append(
                "%s: %s, %g s, %d event(s)%s, %d picture(s) left out"
                % (filename, used, stream_seconds, events, " (JSON)" if is_json else "", pictures)
            )
            log("  %s -> %s (%d events)" % (used, filename, events))

    lines = ["%s: %s" % (name, info[name]) for name in SUMMARY_FIELDS if name in info]
    lines += [
        "endpoints: %s" % ("NVR proxy" if proxy else "camera"),
        "channels: %s" % (", ".join(channels) or "none"),
        "pyhik: %s" % __version__,
        "captured: %s" % datetime.now().astimezone().isoformat(timespec="seconds"),
    ]
    lines += cameras
    lines += notes
    lines += ["not offered: %s" % endpoint for endpoint in not_offered]
    lines += ["not read: %s (%s)" % problem for problem in problems]
    summary = "device-%s.txt" % prefix
    (output / summary).write_text("\n".join(lines) + "\n", encoding="utf-8")

    log("Saved %d file(s) and %s in %s" % (len(saved), summary, output.resolve()))
    log(
        "Look through the files, then zip the folder and attach it to an issue (pick Camera or NVR) at "
        "https://github.com/mezz64/pyHik/issues/new/choose, or add the files to test/fixtures/ in a pull request."
    )
    return EXIT_PARTIAL if problems else EXIT_OK


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Command line entry point."""
    parser = argparse.ArgumentParser(
        prog="python -m pyhik.dump",
        description="Save a Hikvision device's image setting documents (read-only).",
    )
    parser.add_argument("--host", help="hostname or IP address (asked if missing)")
    parser.add_argument("--username", help="user name (asked if missing)")
    parser.add_argument("--port", type=int, default=None, help="HTTP(S) port (default 80, or 443 with --ssl)")
    parser.add_argument("--ssl", action="store_true", help="use HTTPS")
    parser.add_argument("--no-verify", action="store_true", help="do not verify the HTTPS certificate")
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
        help="folder for the files (default: a new pyhik-dump-<host>-<time> folder in the current directory)",
    )
    args = parser.parse_args(argv)
    if args.stream is not None and args.stream <= 0:
        parser.error("--stream needs a number of seconds above 0")

    host = args.host or input("Hostname or IP address: ").strip()
    username = args.username or input("Username: ").strip()
    password = os.environ.get(PASSWORD_ENV) or getpass.getpass("Password: ")
    if not host or not username:
        print("A hostname or IP address and a username are needed.", file=sys.stderr)
        return EXIT_FAILED

    port = args.port or (443 if args.ssl else 80)
    output = args.output or Path(
        "pyhik-dump-%s-%s" % (safe_name(host), datetime.now().strftime("%Y%m%d-%H%M%S"))
    )
    client = ISAPIClient(host, port, username, password, args.ssl, not args.no_verify)
    try:
        return dump(
            client,
            output,
            proxy=args.proxy,
            channels=args.channel,
            with_events=args.with_events,
            stream_seconds=args.stream,
        )
    except ISAPIConnectionError as err:
        print("Could not reach %s: %s" % (host, err), file=sys.stderr)
        return EXIT_FAILED
    finally:
        client.close()


if __name__ == "__main__":
    sys.exit(main())
