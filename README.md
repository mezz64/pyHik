[![PyPI](https://img.shields.io/pypi/v/pyHik.svg)](https://pypi.python.org/pypi/pyHik)

# Introduction

This is a python module for interacting with Hikvision IP cameras and NVRs. Most rebadged models work as well with full functionality. It provides two ways to talk to a device:

* **`HikCamera`** - connects to a device's ISAPI event stream and tracks event/sensor state changes in real time (motion, line crossing, tamper, I/O, disk errors, etc.), with callbacks on updates. Also supports snapshots, RTSP stream URLs, motion detection toggling, and recording search/download.
* **`ISAPIClient`** - a synchronous ISAPI client for querying and controlling a device: device info/capabilities, storage devices, streaming channels, cameras, I/O ports, event enable/disable, snapshots, RTSP URLs, holiday mode, and reboot.

Code is licensed under the MIT license.

# Requirements

* Python 3.10+
* [requests](https://pypi.org/project/requests/) >= 2.20.0
* [xmltodict](https://pypi.org/project/xmltodict/) >= 0.13.0 - used by `ISAPIClient`

Optional:
* [pyDispatcher](https://pypi.org/project/PyDispatcher/) 2.0.5 - only needed if you want `HikCamera` to also broadcast updates via `pydispatch` signals; the built-in callback mechanism (`add_update_callback`) works without it

# Installation

```
pip install pyhik
```

`ISAPIClient` is included. (`pip install pyhik[isapi]` still works, but the extra is no longer needed.)

# Usage - Event streaming (`HikCamera`)

```python
import pyhik.hikvision as hikvision

camera = hikvision.HikCamera('http://X.X.X.X', port=80, usr='admin', pwd='1234')

# Register a callback, then start the event stream processing thread
camera.add_update_callback(lambda msg: print('Update:', msg), camera.get_id)
camera.start_stream()

print(camera.get_name, camera.current_event_states)

# ...when finished
camera.disconnect()
```

### Callbacks
* `add_update_callback(callback, msg)` - register a callback function, called with `cam_id.event_type.channel` whenever a tracked event changes state.

### Properties
* `get_id` - unique camera/NVR id: the device's `deviceID`, or, when that is missing or 10 characters or fewer, a `uuid.UUID` derived from its serial number and MAC address, the same at every connection. Placeholder serials (`0`, `N/A`, ...) are ignored, and the MAC is read as its 12 hex digits whatever its format. Only a device that reports neither gets a random UUID
* `get_name` - camera/NVR name
* `get_type` - device type (`CAM` or `NVR`)
* `device_model`, `firmware_version`, `firmware_build`, `serial_number`, `mac_address` - from the device information read at start-up, without another request; `''` when the device does not report one. The serial number is as the device reports it. The MAC address is given as `aa:bb:cc:dd:ee:ff` (lowercase, colons), the form device trackers match, when the device reports 12 hex digits with or without `:`, `-` or `.` separators, and as the device reports it otherwise
* `auth_failed` - `True` if the device answered but rejected the credentials, so a missing `get_id` can be told apart from an unreachable device
* `current_event_states` - dictionary of all tracked events and their current state
* `current_motion_detection_state` - current motion detection on/off state
* `stream_connected` - whether the event stream is currently connected
* `stream_auth_failed` - `True` while the device refuses the credentials for the event stream (two refusals without a connection in between). Any other failure, such as an offline device, sets it back to `False`. The stream then tries again only every 30 minutes, since attempts at the usual pace with a rejected password can lock the account, and a locked account or a restored password recovers by itself. Registered callbacks are called when it becomes `True` and when it becomes `False` again

### Functions
* `start_stream()` - start the event stream processing thread
* `disconnect()` - close the event stream session and stop the processing thread
* `get_channels()` - list available channels
* `get_motion_detection()` / `enable_motion_detection()` / `disable_motion_detection()` - read/toggle motion detection
* `get_snapshot(channel=1)` - fetch a JPEG snapshot for a channel
* `get_stream_url(channel=1, protocol='rtsp', stream_type=1)` - build an RTSP stream URL
* `fetch_attributes(event, channel)` - get the state list for a specific sensor/channel
* `get_recording_days(track_id, start_date, end_date)` - list days that have recordings
* `search_recordings(track_id, start_time, end_time, max_results=100)` - search for recordings in a time range
* `download_recording(playback_uri, output_stream=None, chunk_size=65536)` - download a recording found via `search_recordings`

# Usage - Device control (`ISAPIClient`)

```python
from pyhik.isapi import ISAPIClient

with ISAPIClient('X.X.X.X', port=80, username='admin', password='1234') as client:
    print(client.get_device_name(), client.get_firmware_version())
    print(client.get_capabilities())

    snapshot = client.get_snapshot(channel=1)
    rtsp_url = client.get_rtsp_url(channel=1)
```

### Functions
* `get_device_info()` / `get_device_serial()` / `get_device_name()` / `get_device_model()` / `get_device_type()` / `get_firmware_version()` - device identity
* `get_capabilities()` - returns a `DeviceCapabilities` summary of what the device supports
* `get_storage_devices()` - list `StorageDevice` entries (HDD/SD status, capacity)
* `get_alarm_server_info()` / configure via `request()` - alarm server settings
* `get_streaming_channels()` - list `StreamInfo` for available streams
* `get_cameras()` - list `CameraInfo` (useful on NVRs with multiple channels)
* `get_output_ports()` / `get_input_ports()` - list I/O ports
* `get_output_state(output_id)` / `set_output_state(output_id, state)` - read/set an output relay
* `get_holiday_mode_enabled()` / `set_holiday_mode_enabled(enabled)` - read/set holiday mode
* `get_event_states()` / `set_event_enabled(...)` - read/toggle event detection types (see [Detections](#detections))
* `get_snapshot(channel=1, stream_type=1, width=None, height=None)` - fetch a snapshot
* `get_rtsp_url(channel=1, stream_type=1, include_credentials=True)` - build an RTSP stream URL
* `reboot()` - reboot the device
* `custom_request(...)` - issue an arbitrary ISAPI request for endpoints not otherwise wrapped
* `request_raw(method, endpoint, body=None)` - like `custom_request` but sends the body unmodified and returns the unparsed response (`RawResponse`: status code, bytes, case-insensitive headers) without raising on HTTP error statuses (after a 401 the request is retried once with Digest auth)
* `get_image_settings(channel=1, proxy=False)` - list the image settings a camera supports (shutter, gain, WDR, BLC, day/night, ...) with their current values (`ImageSetting` objects, see `pyhik.image`)
* `get_image_values(channel=1, proxy=False)` - read only the current values as `{path: value}`; cheap enough to poll
* `set_image_setting(path, value, channel=1, proxy=False)` - change one image setting; known conflicts between settings are resolved automatically
* `set_image_linked_setting(setting, value, channel=1, proxy=False)` - set a select that also controls an `enabled` flag, such as BLC mode
* `put_image_settings(changes, channel=1, proxy=False)` - lower level: write several `{path: value}` changes in one request, without conflict handling
* `get_image_channels(proxy=False)` - list the channel IDs that have image settings (`ImageChannelInfo`)
* `request_guard` - optional callable, also an `ISAPIClient(..., request_guard=...)` argument, called before every request the client sends; if it raises, the request is not sent. Use it to stop at once when the credentials were rejected elsewhere (see [Rejected credentials](#rejected-credentials))

### Rejected credentials

A method can send more than one request: `get_image_settings()` reads the capabilities, then the values. A 401 on one request raises `ISAPIAuthError` before the next is sent. When another connection learns that the device rejects the password, for example the alert stream of `HikCamera`, a request guard stops the requests of the client too, including those of a method already under way:

```python
rejected = False

def guard():
    if rejected:
        raise ISAPIAuthError("The device rejected the credentials", 401)

client = ISAPIClient(host, port, username, password, request_guard=guard)
# Later, from wherever the rejection is noticed: rejected = True
```

Repeated failed logins can lock the account, so nothing is sent with the rejected password once the guard raises. The guard runs in the thread that calls the client; keep it quick, and raise an `ISAPIError` (or a subclass) so that callers handle it like an error from the device.

### Image settings

Cameras expose their image settings (shutter, gain, WDR, BLC, day/night, supplement light, ...) under `/ISAPI/Image/channels/<n>`. Which settings exist differs per model, so they are discovered from the device:

```python
client = ISAPIClient("192.168.1.100", username="admin", password="secret")
settings = {s.path: s for s in client.get_image_settings()}
settings["Color/brightnessLevel"].value    # '80'
settings["Shutter/ShutterLevel"].options   # ['1/3', '1/6', ..., '1/100000']
```

Reading raises:

* `ISAPINotSupportedError` (a subclass of `ISAPINotFoundError`) if the device does not offer the endpoint (404, 501 or a `notSupport` reply)
* `ISAPIAuthError` for credential or permission problems
* `ISAPIConnectionError` if the device cannot be reached

These exceptions carry `status_code` and `sub_status`, the HTTP status and the device's `subStatusCode`.

Changing a setting:

```python
result = client.set_image_setting("Shutter/ShutterLevel", "1/500")
result.success, result.sub_status          # True, 'ok'
```

#### Write Mechanism

* **Read-Modify-Write:** A write operation reads the full document, changes only the target value as text, and sends the updated document back to the device.
* **Non-Atomic Operations:** Writes are **not atomic**—avoid overlapping or concurrent writes to the same device.

#### Conflict Resolution

Some settings inherently conflict with one another (e.g. enabling WDR while BLC or HLC is active and vice versa). When a conflict occurs:

* **Automatic Override:** The conflicting setting is automatically switched off first to make room for the new setting.
* **Firmware Error Codes:** Firmware reporting conflicts as `HLCMutexWDROrDehaze` or `WDROrDehazeMutexHLC` (HTTP 403) is handled identically:
* HLC is switched off when WDR or defog is turned on.
* WDR and defog are switched off when HLC is turned on.

* **Result Tracking:**
* `ImageWriteResult.also_changed` lists the settings that were automatically disabled (e.g. `{"HLC/enabled": "false"}`).
* If a request fails after that, the error raised has the same list in its `also_changed` attribute. It also lists the settings of a switch-off request that failed without an answer (a timeout for example), since the device may have applied it. Any other exception raised once a setting is listed is raised as an `ISAPIError`, so that the list is not lost.
* `ImageWriteResult.error_description` explains any conflicts that could not be resolved.

#### Linked Selects

* A feature with an `enabled` flag and a mode is reported as one select that sets both (`linked_enabled_path`), with an off option (`off_value`): BLC mode (`CLOSE`), and image flip (`ImageFlip/ImageFlipStyle`). The flip direction has no off option on the device, which omits it while flip is off and refuses flip on without it, so pyhik adds `OFF` (`off_value_written` is false: choosing it writes only the flag). The off option is matched in any letter case, and only the device's own (`CLOSE`) is written to the mode element.

#### Fallback Handling (Sub-Endpoints)

* **`notSupport` Handling:** If a camera rejects writes to the full document with a `notSupport` error, the system automatically attempts to use per-feature sub-endpoints (example `/ISAPI/Image/channels/1/Shutter`).
* **Condition:** This fallback only triggers when all requested changes belong to the **same feature** (such as `BLC/enabled` and `BLC/BLCMode`).

For the cameras attached to an NVR, pass `proxy=True` (`/ISAPI/ContentMgmt/ImageProxy/channels/<id>`) and use the IDs returned by `get_image_channels(proxy=True)`:

```python
for channel in client.get_image_channels(proxy=True):
    settings = client.get_image_settings(channel.id, proxy=True)
```

* The sub-endpoint fallback is not used through the NVR.
* An NVR may list a channel whose camera it cannot proxy; reading it raises `ISAPINotSupportedError`.

Recorders do not always report what they are; be ready to fall back to the NVR endpoints:

* A recorder may report `deviceType` `IPC`, the type a camera reports; the type alone cannot tell an NVR from a camera.
* If the direct listing fails, try `get_image_channels(proxy=True)`.
* An NVR may reject the camera endpoints (`/ISAPI/Image/channels`) with HTTP 503 `serviceUnavailable` or 400 `badXmlContent`. pyhik raises a plain `ISAPIError` for these; catching only `ISAPINotSupportedError` will not catch them.
* `ISAPINotSupportedError` only means that the device says it does not offer the endpoint: HTTP 404, 501 or a `notSupport` reply.
* For any other error, check `status_code` and `sub_status` on the exception.

#### Detections

The detections of a video channel can be turned on and off one by one: `motionDetection`, `lineDetection`, `fieldDetection` (intrusion), `regionEntrance`, `regionExiting`, `tamperDetection`, `sceneChangeDetection` and `videoLoss` (`DETECTIONS`).

```python
client.get_detection_enabled("fieldDetection")            # True
client.set_detection_enabled("fieldDetection", False)     # ImageWriteResult(success=True, ...)
client.get_detection_enabled("lineDetection", channel=2)
```

* Only the flag right below the document's root is read and written, the camera UI's "Enable" checkbox. The regions and lines inside keep their own flags, and the rest of the document is sent back as it was read. Nothing is sent when it is already so, read as `get_detection_enabled()` reads it (`TRUE` is on).
* A write answered with a 2xx is a success, unless its body is a `ResponseStatus` that says otherwise: some devices answer with an empty body or another document. Any other refusal comes back in the result, with the device's sub status.
* A detection the device does not have raises `ISAPINotSupportedError`: 404, 501, `notSupport` or `invalidOperation`, also when it comes with a 403. Cameras answer 403 `notSupport` for the detections they lack; that is not about the credentials.
* A 401, or another 403, to the read or the write, raises `ISAPIAuthError`, whatever comes with it (a `ResponseStatus`, nothing, or a web page). `get_event_states()` now stops on a 401 instead of trying every other detection with the same credentials; a detection refused with a 403 is left out, and the others are still read.

#### Alarm inputs and outputs, and holidays

```python
client.get_output_ports()                 # [OutputPort(id='1', name='Siren'), ...]
client.get_output_active("1")             # False
client.set_output_active("1", True)       # ImageWriteResult: the device's answer
client.get_input_ports()                  # [InputPort(id='1', name='Door', enabled=True)]
client.get_input_active("1")              # True: its signal is on now
client.set_input_enabled("1", False)      # the input no longer raises alarms
client.get_io_status()                    # [IOPortState(id='1', type='input', active=True), ...]
client.get_holidays()                     # [Holiday(id='1', name='Holiday1', enabled=False, mode='date', start='2026-12-24', end='2026-12-26'), ...]
client.set_holiday_enabled("1", True)
```

* On an NVR, `proxy=True` gives the ports of the cameras on its digital channels (`/ISAPI/ContentMgmt/IOProxy`): `get_input_ports(proxy=True)`, `get_output_ports(proxy=True)`, `get_io_status(proxy=True)`. Their IDs are the channel times 100 plus the camera's own port (203: port 3 of the camera on channel 2), and are used as is with the other methods, which go through `/ISAPI/System/IO` as the NVR guide documents for these IDs. The ports and states of `proxy=True` also give the two parts, as `channel` and `channel_port` (None for the device's own); `split_proxy_port_id()` does it for an ID.
* `get_io_status()` reads every state in one request (`/ISAPI/System/IO/status`); the per-port reads are for devices without it.
* A holiday is a set of dates that the recording and arming schedules treat as holidays while it is enabled: there is no device-wide holiday mode. A holiday is written within the holiday list, one GET and one PUT (the ID is compared as text).
* An input and a holiday are written as the detections are: only their `enabled` flag is changed, the rest of the document is sent back as read, and nothing is sent when it is already so. Writes are checked as for the detections too, the output trigger as well: a 2xx is a success unless its body is a `ResponseStatus` that says otherwise.
* A device without them raises `ISAPINotSupportedError` (404, 501, `notSupport` or `invalidOperation`, also with a 403); the port and holiday lists are then empty. A 401, or another 403, to the read or the write, raises `ISAPIAuthError`.
* An output set to pulse on the device goes back by itself once its pulse ends.
* `get_output_state()`, `set_output_state()`, `get_holiday_mode_enabled()` (any holiday enabled) and `set_holiday_mode_enabled()` use them. The getters still return False when they cannot read, a 403 too, but rejected credentials (401) now raise; the setters raise `ISAPIError` when the device refuses.
* `set_holiday_mode_enabled()` enables or disables the first holiday of the list, as before, and leaves the others as they are: `get_holiday_mode_enabled()` can still read True after `set_holiday_mode_enabled(False)`. `set_holiday_enabled()` sets any one holiday.

### Checking the ISAPI image settings

`python -m pyhik checkisapi` tries the image settings code against a real camera or NVR.
[TESTING.md](TESTING.md) has the instructions to use it.

# Troubleshooting and reporting a problem

[TROUBLESHOOTING.md](TROUBLESHOOTING.md) shows how to turn on pyhik's debug log, how to save
what your device sends with `python -m pyhik dump` (image settings, event documents and the
live event stream, XML or JSON, with addresses and names redacted), and what to put in an
issue. When you [open an issue](https://github.com/mezz64/pyHik/issues/new/choose), pick
**Camera** or **NVR**: the form lists what to give.

```bash
python -m pyhik dump                          # image settings, read-only
python -m pyhik dump --with-events --stream   # also the event documents and 60 s of the event stream
```


# TODO

* Support IR day/night status and ability to switch between day/night/auto
