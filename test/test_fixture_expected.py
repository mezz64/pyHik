#!/usr/bin/env python3
"""Checks that HikCamera does what it did with every device's files.

``test_fixture_replay.py`` checks what must hold for every device. This module
also records what HikCamera made of each device whose folder has the event
documents, in that folder's ``expected.json``:

- ``device``: the type, model and firmware it read, whether motion detection
  is on, and the channels it reports;
- ``sensors``: the sensors it made;
- ``streams``: for each recorded stream, what its events did (the sensor each
  one updated, or why none did), the state changes it published, in order, and
  the state each sensor it updated was left in.

A test compares these with ``expected.json``. When a change to pyhik changes
them on purpose, write the file again and commit it with the change, so that
the review shows what it does to real devices::

    python -m test.test_fixture_expected --write                      # every device
    python -m test.test_fixture_expected --write test/fixtures/devices/<folder>

The clock stands still while a device is replayed. HikCamera clears a sensor
that has had no event for five seconds; with the stream played in a moment, a
slow test run could otherwise clear one where a fast one does not. So that
clearing is never replayed: a sensor whose recording ends while it is active is
left active here. ``test_hikvision.py`` covers it.

An event of a type pyhik does not know counts as ``unknown: <type>``; one it
knows but skips on purpose (``duration``) as ``ignored: <type>``.
"""

from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Optional, Sequence
import argparse
import datetime
import io
import json
import sys
import tempfile
import unittest
from unittest.mock import patch

from pyhik.constants import SENSOR_MAP
from pyhik.hikvision import HikCamera
from test.test_dump import alert
from test.test_fixture_replay import (
    DEVICES_WITH_EVENTS,
    KEEP_ALIVE,
    Device,
    dump_made_up_camera,
    made_up_stream,
    sensors,
    set_up,
)
from test.test_fixtures import device_folders, read_stream

EXPECTED = "expected.json"
COMMAND = "python -m test.test_fixture_expected --write"
# The time at which the clock stands still during a replay.
FROZEN_NOW = datetime.datetime(2026, 1, 1, 12, 0, 0)


class _FrozenDatetime(datetime.datetime):
    @classmethod
    def now(cls, tz=None):
        return FROZEN_NOW if tz is None else FROZEN_NOW.replace(tzinfo=tz)


@contextmanager
def frozen_clock() -> Iterator[None]:
    """pyhik.hikvision sees a clock that stands still; nothing else does."""
    with patch("pyhik.hikvision.datetime",
               SimpleNamespace(datetime=_FrozenDatetime, timedelta=datetime.timedelta)):
        yield


def shown(folder: Path) -> str:
    """A device's folder as the command takes it, from the top of the repository."""
    try:
        return folder.resolve().relative_to(Path(__file__).resolve().parent.parent).as_posix()
    except ValueError:
        return folder.as_posix()


def sensor_name(event: str, channel: Any) -> str:
    return "%s on channel %s" % (event, channel)


def play_stream(camera: HikCamera, stream: bytes) -> Dict[str, Any]:
    """Play a recorded stream through the camera and say what each event did."""
    outcomes: Counter = Counter()
    changes: List[str] = []
    updated: Dict[str, List[Any]] = {}
    process_stream = camera.process_stream
    fetch_attributes = camera.fetch_attributes
    publish_changes = camera.publish_changes
    # The first sensor process_stream looks up for an event is the one it is for.
    current: Dict[str, Any] = {}

    def fetch(event, channel):
        found = fetch_attributes(event, channel)
        current.setdefault("looked_up", (event, channel, found))
        return found

    def process(tree, raw=None):
        current.clear()
        process_stream(tree, raw)
        if "looked_up" not in current:
            etype = camera.element_text(tree, "eventType")
            known = etype is None or etype.lower() in SENSOR_MAP
            outcomes["%s: %s" % ("ignored" if known else "unknown", etype or "no event type")] += 1
            return
        event, channel, found = current["looked_up"]
        if found is not None:
            outcomes[sensor_name(event, channel)] += 1
            updated[sensor_name(event, channel)] = fetch_attributes(event, channel)
        elif event == KEEP_ALIVE:
            outcomes["keep-alive on channel %s" % channel] += 1
        else:
            outcomes["no sensor: %s" % sensor_name(event, channel)] += 1

    def publish(event, channel):
        state = fetch_attributes(event, channel)
        changes.append("%s: %s" % (sensor_name(event, channel),
                                   "active" if state and state[0] else "inactive"))
        publish_changes(event, channel)

    camera.fetch_attributes = fetch
    camera.process_stream = process
    camera.publish_changes = publish
    _, events, _ = read_stream(stream, camera)
    return {
        "events": len(events),
        "outcomes": dict(sorted(outcomes.items())),
        "changes": changes,
        "final": {
            name: {"active": state[0], "count": state[2], "target": state[4] if len(state) > 4 else None}
            for name, state in sorted(updated.items())
        },
    }


def results(device: Device) -> Dict[str, Any]:
    """What HikCamera makes of the device's files, as expected.json holds it."""
    with frozen_clock():
        camera, _ = set_up(device)
        found: Dict[str, Any] = {
            "device": {
                "type": camera.device_type,
                "model": camera.device_model,
                "firmware": camera.firmware_version,
                "build": camera.firmware_build,
                "motion_detection": camera.motion_detection,
                "channels": camera.get_channels(),
            },
            "sensors": sensors(camera),
            "streams": {},
        }
        for stream in device.streams:
            # A camera of its own for each stream, as each was recorded from a fresh start.
            camera, _ = set_up(device)
            found["streams"][stream.name] = play_stream(camera, stream.read_bytes())
    return found


def as_json(found: Dict[str, Any]) -> str:
    return json.dumps(found, indent=2) + "\n"


def write_expected(device: Device) -> str:
    """Write the device's expected.json. Returns what happened to it."""
    path = device.folder / EXPECTED
    text = as_json(results(device))
    before = path.read_text(encoding="utf-8") if path.exists() else None
    if before == text:
        return "unchanged"
    path.write_text(text, encoding="utf-8")
    return "written" if before is None else "changed"


class TestFixtureExpected(unittest.TestCase):
    """HikCamera does with every device's files what expected.json says."""

    maxDiff = None

    def setUp(self):
        if not DEVICES_WITH_EVENTS:
            self.skipTest("no device folder made by python -m pyhik dump --with-events yet")

    def test_every_device_has_its_expected_results(self):
        for device in DEVICES_WITH_EVENTS:
            with self.subTest(device=device.name):
                self.assertTrue((device.folder / EXPECTED).is_file(),
                                "no %s: run %s %s" % (EXPECTED, COMMAND, shown(device.folder)))

    def test_results_are_as_expected(self):
        for device in DEVICES_WITH_EVENTS:
            path = device.folder / EXPECTED
            if not path.is_file():
                continue
            with self.subTest(device=device.name):
                self.assertEqual(
                    results(device), json.loads(path.read_text(encoding="utf-8")),
                    "HikCamera now does something else with this device's files. If that is "
                    "what the change is for, run %s %s and commit the new %s with it, so "
                    "that the review shows the difference" % (COMMAND, shown(device.folder), EXPECTED),
                )

    def test_expected_results_are_written_as_the_command_writes_them(self):
        """So that writing the file again only shows what changed."""
        for device in DEVICES_WITH_EVENTS:
            path = device.folder / EXPECTED
            if not path.is_file():
                continue
            with self.subTest(device=device.name):
                text = path.read_text(encoding="utf-8")
                self.assertEqual(text, as_json(json.loads(text)), "run %s" % COMMAND)


class TestFixtureExpectedLayout(unittest.TestCase):
    def test_only_devices_with_event_documents_have_expected_results(self):
        """A folder without the event documents is not set up, so nothing would check it."""
        for folder in device_folders():
            if (folder / EXPECTED).exists():
                with self.subTest(device=folder.name):
                    self.assertTrue(Device(folder).has_event_documents)


class TestFixtureExpectedChecks(unittest.TestCase):
    """The results say what they are for, with a folder that python -m pyhik dump
    writes here from a made-up camera."""

    maxDiff = None

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self._tmp.name) / "DS-2CD2385G1-I-V5.6.3"

    def tearDown(self):
        self._tmp.cleanup()

    def made_up(self) -> Device:
        on_channel_2 = alert().replace(b"<channelID>1</channelID>", b"<channelID>2</channelID>")
        return dump_made_up_camera(self.folder, stream=made_up_stream(
            alert(), alert(), alert(b"videoloss", b"inactive"), alert(b"storageDetection"),
            alert(b"duration"),
            on_channel_2, alert(b"VMD", b"inactive"),
        ))

    def test_what_each_event_did(self):
        self.assertEqual(results(self.made_up()), {
            "device": {"type": "CAM", "model": "DS-2CD2385G1-I", "firmware": "V5.6.3",
                       "build": "build 200101", "motion_detection": True, "channels": [1]},
            "sensors": ["Motion on channel 1"],
            "streams": {"alert_stream-DS-2CD2385G1-I.txt": {
                "events": 7,
                "outcomes": {
                    "Motion on channel 1": 3,
                    "ignored: duration": 1,
                    "keep-alive on channel 1": 1,
                    "no sensor: Motion on channel 2": 1,
                    "unknown: storageDetection": 1,
                },
                # Only a change of state is published: the second active event is not.
                "changes": ["Motion on channel 1: active", "Motion on channel 1: inactive"],
                "final": {"Motion on channel 1": {"active": False, "count": 1, "target": None}},
            }},
        })

    def test_the_results_are_the_same_every_time(self):
        device = self.made_up()
        self.assertEqual(results(device), results(device))

    def test_the_clock_stands_still_for_pyhik_only(self):
        import pyhik.hikvision

        with frozen_clock():
            self.assertEqual(pyhik.hikvision.datetime.datetime.now(), FROZEN_NOW)
            self.assertNotEqual(datetime.datetime.now(), FROZEN_NOW)
        self.assertIs(pyhik.hikvision.datetime, datetime)

    def test_written_and_compared(self):
        device = self.made_up()
        self.assertEqual(write_expected(device), "written")
        self.assertEqual(write_expected(device), "unchanged")
        written = (self.folder / EXPECTED).read_text(encoding="utf-8")
        self.assertEqual(json.loads(written), results(device))
        self.assertTrue(written.endswith("}\n"))

    def test_a_folder_that_does_not_exist_is_an_error(self):
        """Nothing is written then, not even for the folders that exist."""
        self.made_up()
        with patch("sys.stderr", new_callable=io.StringIO) as stderr:
            with self.assertRaises(SystemExit) as stopped:
                main(["--write", str(self.folder), str(self.folder) + "-typo"])
        self.assertEqual(stopped.exception.code, 2)
        self.assertIn("no such folder: %s-typo" % self.folder.as_posix(), stderr.getvalue())
        self.assertFalse((self.folder / EXPECTED).exists())

    def test_a_change_in_pyhik_shows_in_the_results(self):
        device = self.made_up()
        write_expected(device)
        before = json.loads((self.folder / EXPECTED).read_text(encoding="utf-8"))
        with patch.dict(SENSOR_MAP, {"vmd": "Movement"}):
            after = results(device)
        self.assertNotEqual(after, before)
        self.assertEqual(after["sensors"], ["Movement on channel 1"])
        self.assertEqual(write_expected(device), "unchanged", "written without the change")


def main(argv: Optional[Sequence[str]] = None) -> None:
    parser = argparse.ArgumentParser(
        prog="python -m test.test_fixture_expected",
        description="Without --write, run these tests.",
    )
    parser.add_argument("--write", nargs="*", metavar="FOLDER",
                        help="write expected.json for these device folders (every device's without one)")
    args, rest = parser.parse_known_args(argv)
    if args.write is None:
        unittest.main(argv=[sys.argv[0]] + rest)
        return
    missing = [folder for folder in args.write if not Path(folder).is_dir()]
    if missing:
        parser.error("no such folder: %s" % ", ".join(missing))
    devices = [Device(Path(folder)) for folder in args.write] or DEVICES_WITH_EVENTS
    for device in devices:
        if not device.has_event_documents:
            print("%s: skipped, it has no event documents (dump it with --with-events)" % shown(device.folder))
            continue
        print("%s/%s: %s" % (shown(device.folder), EXPECTED, write_expected(device)))


if __name__ == "__main__":
    main()
