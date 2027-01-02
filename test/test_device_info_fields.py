"""Tests for the serial number and MAC address HikCamera keeps from deviceInfo."""

import unittest
from unittest.mock import MagicMock, patch

import requests

from pyhik.hikvision import HikCamera, _device_id, _mac_address

DEVICE_INFO_XML = """<?xml version="1.0" encoding="UTF-8"?>
<DeviceInfo version="2.0" xmlns="http://www.hikvision.com/ver20/XMLSchema">
<deviceName>Front door</deviceName>
<deviceID>48443031-3a5d-11b5-8001-c8bfa1b2c3d4</deviceID>
<model>DS-2CD2385G1-I</model>
<serialNumber>DS-2CD2385G1-I20200101AAWRD12345678</serialNumber>
<macAddress>C8:BF:A1:B2:C3:D4</macAddress>
<firmwareVersion>V5.6.3</firmwareVersion>
<firmwareReleasedDate>build 200101</firmwareReleasedDate>
<deviceType>IPCamera</deviceType>
</DeviceInfo>"""


def make_camera(device_info):
    """Initialize with a deviceInfo dictionary and no device I/O."""
    with patch.object(HikCamera, 'get_device_info', return_value=device_info) as asked, \
         patch.object(HikCamera, 'get_event_triggers', return_value={}), \
         patch.object(HikCamera, 'get_motion_detection', return_value=None):
        camera = HikCamera(host='example.invalid', usr='test-user', pwd='test-password')
    return camera, asked


class DeviceInfoFieldsTests(unittest.TestCase):

    def test_read_from_the_device_information(self):
        """The real parse of a deviceInfo document, with one request."""
        session = MagicMock()
        session.return_value.get.return_value = MagicMock(
            status_code=requests.codes.ok, text=DEVICE_INFO_XML)
        with patch('pyhik.hikvision.requests.Session', session), \
             patch.object(HikCamera, 'get_event_triggers', return_value={}), \
             patch.object(HikCamera, 'get_motion_detection', return_value=None):
            camera = HikCamera(host='example.invalid', usr='u', pwd='p')
        self.assertEqual(camera.serial_number, 'DS-2CD2385G1-I20200101AAWRD12345678')
        self.assertEqual(camera.mac_address, 'c8:bf:a1:b2:c3:d4')
        self.assertEqual(camera.device_model, 'DS-2CD2385G1-I')
        device_info_requests = [
            call for call in session.return_value.get.call_args_list
            if call.args[0].endswith('/ISAPI/System/deviceInfo')]
        self.assertEqual(len(device_info_requests), 1)

    def test_the_mac_address_as_trackers_match_it(self):
        for reported, kept in (
                ('aa:bb:cc:dd:ee:ff', 'aa:bb:cc:dd:ee:ff'),
                ('AA:BB:CC:DD:EE:FF', 'aa:bb:cc:dd:ee:ff'),
                ('aa-bb-cc-dd-ee-ff', 'aa:bb:cc:dd:ee:ff'),
                ('AABBCCDDEEFF', 'aa:bb:cc:dd:ee:ff'),
                ('aabb.ccdd.eeff', 'aa:bb:cc:dd:ee:ff'),
                # As in an example of Hikvision's guide: a space before it.
                (' 00:40:48:4C:7F:F2', '00:40:48:4c:7f:f2'),
                ('00:40:48:4C:7F:F2\n', '00:40:48:4c:7f:f2')):
            with self.subTest(reported=reported):
                camera, _ = make_camera({'deviceID': '12345678901', 'macAddress': reported})
                self.assertEqual(camera.mac_address, kept)

    def test_a_value_that_is_not_a_mac_address_is_kept_as_reported(self):
        for reported, kept in ((' aa:bb:cc ', 'aa:bb:cc'),
                               ('gg:bb:cc:dd:ee:ff', 'gg:bb:cc:dd:ee:ff'),
                               ('aa:bb:cc:dd:ee:ff:00', 'aa:bb:cc:dd:ee:ff:00')):
            with self.subTest(reported=reported):
                camera, _ = make_camera({'deviceID': '12345678901', 'macAddress': reported})
                self.assertEqual(camera.mac_address, kept)

    def test_the_serial_number_as_reported(self):
        for reported, kept in (('DS-2CD2385G1-I20200101AAWRD12345678', 'DS-2CD2385G1-I20200101AAWRD12345678'),
                               ('  AB123 \n', 'AB123'), ('ab-12', 'ab-12')):
            with self.subTest(reported=reported):
                camera, _ = make_camera({'deviceID': '12345678901', 'serialNumber': reported})
                self.assertEqual(camera.serial_number, kept)

    def test_placeholders_are_left_out(self):
        """Many devices report the same placeholder: it would match one tracker for all of them."""
        for serial, mac in (('N/A', '00:00:00:00:00:00'), ('n/a', 'FF:FF:FF:FF:FF:FF'), ('0', '00-00-00-00-00-00'),
                            ('00000000', '000000000000'), ('Unknown', 'N/A'), ('NULL', '0'), ('none', 'na'),
                            ('default', ' 0000.0000.0000 '), ('ffffffff', 'None')):
            with self.subTest(serial=serial, mac=mac):
                camera, _ = make_camera({'deviceID': '12345678901', 'serialNumber': serial, 'macAddress': mac})
                self.assertEqual((camera.serial_number, camera.mac_address), ('', ''))

    def test_the_same_values_as_get_id_are_placeholders(self):
        """Kept when get_id uses it, '' when get_id does not (it then makes a random ID)."""
        for info in ({'serialNumber': 'N/A'}, {'serialNumber': 'AB123'}, {'macAddress': '00:00:00:00:00:00'},
                     {'macAddress': 'AA-BB-CC-DD-EE-FF'}, {'serialNumber': '0', 'macAddress': 'ff:ff:ff:ff:ff:ff'},
                     {'serialNumber': 'Unknown', 'macAddress': 'a1:b2:c3:d4:e5:f6'}):
            with self.subTest(info=info):
                info = dict(info, deviceID='1')
                camera, _ = make_camera(info)
                used_by_get_id = _device_id(info) == _device_id(info)
                self.assertEqual(bool(camera.serial_number or camera.mac_address), used_by_get_id)

    def test_left_out_or_empty(self):
        # An empty element is parsed as None.
        for info in ({'deviceID': '12345678901'},
                     {'deviceID': '12345678901', 'serialNumber': None, 'macAddress': None},
                     {'deviceID': '12345678901', 'serialNumber': ' ', 'macAddress': ''}):
            with self.subTest(info=info):
                camera, _ = make_camera(info)
                self.assertEqual((camera.serial_number, camera.mac_address), ('', ''))

    def test_no_device_information(self):
        camera, _ = make_camera(None)
        self.assertEqual((camera.serial_number, camera.mac_address), ('', ''))

    def test_the_device_id_does_not_change(self):
        """The ID still comes from the values as reported."""
        info = {'deviceID': '1', 'serialNumber': 'AB123', 'macAddress': 'AA-BB-CC-DD-EE-FF'}
        camera, asked = make_camera(info)
        self.assertEqual((camera.cam_id, camera.id_source), _device_id(info))
        asked.assert_called_once()

    def test_mac_address_helper(self):
        self.assertEqual(_mac_address(''), '')
        self.assertEqual(_mac_address('a1:B2:c3:D4:e5:F6'), 'a1:b2:c3:d4:e5:f6')
        self.assertEqual(_mac_address('a1-b2:c3.d4e5f6'), 'a1:b2:c3:d4:e5:f6')
        self.assertEqual(_mac_address('00:00:00:00:00:00'), '')
        self.assertEqual(_mac_address('N/A'), '')


if __name__ == '__main__':
    unittest.main()
