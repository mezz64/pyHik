#!/usr/bin/env python3
"""Checks that every camera model in test/fixtures goes through.

Every ``image_capabilities*.xml`` file in ``test/fixtures`` is a model; its
values are the file of the same name with ``image_values`` instead (for
example ``image_capabilities-DS-2CD2385G1-I-ch1.xml`` and
``image_values-DS-2CD2385G1-I-ch1.xml``, as ``python -m pyhik dump`` saves
them). Every ``alert_stream*.txt`` file is a recorded event stream
(``alert_stream_json-<model>.txt`` for JSON), read through pyhik's own stream
reader. Adding such files is enough for a new model to be checked; tests that
expect the values of one particular camera live in the other test files.
"""

from pathlib import Path
from typing import List, Optional, Tuple
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

from pyhik.image import (
    ImageSettingType,
    apply_image_changes,
    parse_image_capabilities,
    parse_image_values,
)

FIXTURES = Path(__file__).parent / "fixtures"

# Written to every value by the write check; the "&" also checks escaping.
PROBE = "pyhik&probe"


def models() -> List[Tuple[str, str, Optional[str]]]:
    """Return (name, capabilities, values or None) for every model in the fixtures."""
    found = []
    for capabilities in sorted(FIXTURES.glob("image_capabilities*.xml")):
        values = capabilities.with_name(
            capabilities.name.replace("image_capabilities", "image_values", 1)
        )
        name = capabilities.stem.replace("image_capabilities", "", 1).lstrip("_-")
        found.append((
            name,
            capabilities.read_text(encoding="utf-8"),
            values.read_text(encoding="utf-8") if values.exists() else None,
        ))
    return found


MODELS = models()


def changed_region(before: str, after: str) -> Tuple[str, str]:
    """Return the part of each text that differs, between the common start and end."""
    start = 0
    while start < min(len(before), len(after)) and before[start] == after[start]:
        start += 1
    end = 0
    while (
        end < min(len(before), len(after)) - start
        and before[-1 - end] == after[-1 - end]
    ):
        end += 1
    return before[start:len(before) - end], after[start:len(after) - end]


class TestFixtureModels(unittest.TestCase):
    """The same checks for every model; each failure names the model and path."""

    def test_fixtures_are_found(self):
        self.assertTrue(MODELS, "no image_capabilities*.xml in %s" % FIXTURES)

    def test_every_model_has_its_values(self):
        for name, _, values in MODELS:
            with self.subTest(model=name):
                self.assertIsNotNone(values, "image_values file missing for %s" % name)

    def test_documents_parse(self):
        for name, capabilities, values in MODELS:
            with self.subTest(model=name):
                self.assertTrue(parse_image_capabilities(capabilities, values))
                if values is not None:
                    self.assertTrue(parse_image_values(values))

    def test_each_setting_is_reported_once(self):
        for name, capabilities, values in MODELS:
            with self.subTest(model=name):
                paths = [s.path for s in parse_image_capabilities(capabilities, values)]
                self.assertEqual(
                    sorted({p for p in paths if paths.count(p) > 1}), [], "repeated paths"
                )

    def test_settings_are_well_formed(self):
        for name, capabilities, values in MODELS:
            for setting in parse_image_capabilities(capabilities, values):
                with self.subTest(model=name, path=setting.path):
                    if setting.type is ImageSettingType.NUMBER:
                        self.assertIsNotNone(setting.min_value)
                        self.assertIsNotNone(setting.max_value)
                        self.assertLessEqual(setting.min_value, setting.max_value)
                    elif setting.type is ImageSettingType.SELECT:
                        self.assertTrue(setting.options)
                        self.assertNotIn("", setting.options)
                    else:
                        self.assertEqual(setting.options, [])

    def test_current_values_fit_their_setting(self):
        for name, capabilities, values in MODELS:
            if values is None:
                continue
            for setting in parse_image_capabilities(capabilities, values):
                if setting.value is None:
                    continue
                with self.subTest(model=name, path=setting.path, value=setting.value):
                    if setting.type is ImageSettingType.NUMBER:
                        number = float(setting.value)
                        self.assertGreaterEqual(number, setting.min_value)
                        self.assertLessEqual(number, setting.max_value)
                    elif setting.type is ImageSettingType.SELECT:
                        self.assertIn(setting.value, setting.options)
                    else:
                        self.assertIn(setting.value.lower(), ("true", "false"))

    def test_linked_selects(self):
        for name, capabilities, values in MODELS:
            settings = parse_image_capabilities(capabilities, values)
            paths = {s.path for s in settings}
            for setting in settings:
                if setting.linked_enabled_path is None:
                    continue
                with self.subTest(model=name, path=setting.path):
                    self.assertIs(setting.type, ImageSettingType.SELECT)
                    # The device's own off option: "close" for BLC, "off" for image flip.
                    self.assertIsNotNone(setting.off_value)
                    self.assertIn(setting.off_value, setting.options)
                    # The enabled flag is folded into the select, not reported again.
                    self.assertNotIn(setting.linked_enabled_path, paths)

    def test_every_value_can_be_written_on_its_own(self):
        """A write changes the text of exactly the element it targets, nothing else."""
        for name, _, values in MODELS:
            if values is None:
                continue
            before = parse_image_values(values)
            for path in before:
                with self.subTest(model=name, path=path):
                    edited, missing = apply_image_changes(values, {path: PROBE})
                    self.assertEqual(missing, [])
                    ET.fromstring(edited.encode("utf-8"))
                    self.assertEqual(parse_image_values(edited), {**before, path: PROBE})
                    old, new = changed_region(values, edited)
                    self.assertNotIn("<", old + new, "more than the element text changed")


def streams() -> List[Tuple[str, bytes]]:
    """Return (file name, content) for every recorded event stream in the fixtures."""
    return [(path.name, path.read_bytes()) for path in sorted(FIXTURES.glob("alert_stream*.txt"))]


STREAMS = streams()


def events_read_by_pyhik(stream: bytes) -> List[ET.Element]:
    """The events HikCamera reads from a recorded stream, as it reads a live one."""
    from test.test_hikvision import make_camera, stream_once

    camera = make_camera()
    with patch.object(camera, "process_stream", wraps=camera.process_stream) as process:
        stream_once(camera, stream.splitlines())
    return [call.args[0] for call in process.call_args_list]


class TestFixtureStreams(unittest.TestCase):
    """Every recorded event stream gives its events; each failure names the file."""

    def test_streams_are_found(self):
        self.assertTrue(STREAMS, "no alert_stream*.txt in %s" % FIXTURES)

    def test_every_stream_gives_events(self):
        for name, stream in STREAMS:
            with self.subTest(stream=name):
                events = events_read_by_pyhik(stream)
                self.assertTrue(events, "pyhik read no event")
                for event in events:
                    self.assertTrue(event.findtext("eventType"), ET.tostring(event))

    def test_the_name_says_json(self):
        for name, stream in STREAMS:
            with self.subTest(stream=name):
                is_json = b'"eventType"' in stream
                self.assertEqual(name.startswith("alert_stream_json"), is_json,
                                 "alert_stream_json-<model>.txt for JSON, alert_stream-<model>.txt for XML")

    def test_pictures_are_left_out(self):
        for name, stream in STREAMS:
            with self.subTest(stream=name):
                # A picture would not be text; python -m pyhik dump leaves them out.
                stream.decode("utf-8")


if __name__ == "__main__":
    unittest.main()
