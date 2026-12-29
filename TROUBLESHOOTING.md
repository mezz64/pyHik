# Troubleshooting and reporting a problem

Something does not work with your camera or NVR? This page shows how to see what pyhik
does, how to capture what your device sends, and what to put in an issue so that it can be
fixed without a round of questions. It is the same whether you use pyhik in your own code
or through a program built on it; where that program matters (Home Assistant, for one), it
says so. Two tools come with pyhik for this. Both only read from the device, unless you
ask `checkisapi` to try a change:

| Tool | What it gives | Changes the device? |
|---|---|---|
| `python -m pyhik dump` | the documents pyhik reads from the device, saved to files: image settings, and with options the event documents and the live event stream | No |
| `python -m pyhik checkisapi` | a check of the image settings code against the device, with a summary | Not without `--write`, `--conflicts` or `--all` ([TESTING.md](TESTING.md)) |

Your device works and you want it in pyhik's tests? See [CONTRIBUTING.md](CONTRIBUTING.md).

## 1. Turn on the debug log

Most problems show up in pyhik's debug log: the requests it sends, what the device
answers, and the events it reads. pyhik logs with Python's `logging` module, under the
logger `pyhik` (and its children, such as `pyhik.hikvision` and `pyhik.isapi`), so
whatever uses pyhik can turn it on.

### In your own code

```python
import logging
logging.basicConfig(level=logging.INFO)
logging.getLogger("pyhik").setLevel(logging.DEBUG)
```

If your program configures logging itself (`logging.config.dictConfig`, a framework's log
settings), set the level of the `pyhik` logger to `DEBUG` there. `python -m pyhik checkisapi -v`
shows it too.

### In a program built on pyhik

Turn on the `DEBUG` level for the logger `pyhik` in that program's log settings; how to do
that depends on the program, and its documentation says. Turn on the program's own debug
log too, for the part that talks to the camera. In the issue, say which program it is and
its version.

### In Home Assistant

Add this to `configuration.yaml` and restart:

```yaml
logger:
  default: warning
  logs:
    pyhik: debug
    homeassistant.components.hikvision: debug
```

Or turn it on for a while from the integration's page (**Enable debug logging**), then
reproduce the problem and turn it off: the log is downloaded when you do.

### Before you share it

The log can hold IP addresses, user names and camera names: look through it before you
share it. pyhik never logs the password.

## 2. Capture what the device sends

To report a problem with a camera or NVR model, or to add it to the test fixtures, save the
documents pyhik reads from it:

```bash
python -m pyhik dump
```

It takes the device and the login from the same environment variables as
`python -m pyhik checkisapi` ([TESTING.md](TESTING.md)): `CAMERA_HOST`, `CAMERA_USERNAME`
(default `admin`), `CAMERA_PASSWORD`, and optionally `CAMERA_PORT`, `CAMERA_SSL=1` and
`CAMERA_VERIFY_SSL=0`. In a terminal, it asks for what is missing (the password is not shown
as you type it). It then decides, as `checkisapi` does, whether the device is a camera or an
NVR (from its device type, else from which image endpoints answer), and saves, for a camera
or for each camera behind an NVR, the image capabilities and current values documents
exactly as the device sends them, plus the channel list. Only read requests are sent;
nothing on the device is changed.

The files go to a new folder in the current directory, named after the device's model and
firmware, for example:

```
DS-2CD2385G1-I-V5.6.3/
  device-DS-2CD2385G1-I.txt                    model, device type, firmware (no serial number, MAC address or device name)
  image_channels_list-DS-2CD2385G1-I.xml       the channel list
  image_capabilities-DS-2CD2385G1-I-ch1.xml    what each setting accepts
  image_values-DS-2CD2385G1-I-ch1.xml          the current values
```

An NVR gives one capabilities and one values file per camera (`-ch1`, `-ch2`, ...), named
after the NVR's model. These documents do not say which camera they are, so for an NVR
`device-<model>.txt` also lists the model and firmware of the camera on each channel, from
the NVR's camera list (only those two are read from it: it also holds addresses and
passwords). The full path of the folder is printed at the end. When there is a folder with
that name already, the new one ends in `-2`, `-3`, ...

For a problem with events (motion, line crossing, a door station's calls, ...), add:

- `--with-events` to also save the documents the event side of pyhik reads:
  `event_triggers-<model>.xml`, `event_triggers_cap-<model>.xml`, `video_channels-<model>.xml`
  and `motion_detection-<model>.xml`.
- `--stream` to record the live event stream for 60 seconds (`--stream 120` for another
  length) into `alert_stream-<model>.txt`, or `alert_stream_json-<model>.txt` for a device
  that sends its events as JSON (door stations, for example). Trigger the events while it
  records, for example by walking in front of the camera. The stream is saved as it came,
  with its part boundaries and headers, up to its last whole part: when the recording ends
  in the middle of an event, that event is left out, and `device-<model>.txt` says so.

In all the files, IP and MAC addresses, user names, passwords, channel names and card or
employee numbers are replaced with `REDACTED`, in XML and in JSON; the rest of an
image document is saved unchanged. Pictures attached to events are left out, up to the
stream's next boundary line (their part stays, empty).

A document that cannot be read, or that gets no answer (a camera that is offline on one
channel of an NVR, for example), is listed under `not read` in `device-<model>.txt`, and the
others are still saved. When pyhik has another endpoint to try for a document, one refused
before it is listed under `refused`. A rejected login (401) stops it at once, as more attempts could lock
the account.

Options: `--host`, `--username`, `--port`, `--ssl`, `--no-verify` (they win over the
environment variables), `--channel ID` (repeatable), `--nvr` / `--camera` (normally
detected), `--with-events`, `--stream [SECONDS]`, `--output FOLDER` (instead of the new
folder). `python -m pyhik.dump` works too. The exit code is 0 when everything was saved, 1
when some documents could not be read and 2 when the device could not be reached or refused
the login.

Run it with a Python that has pyhik installed: `pip install pyhik` is enough, or the
environment of the program that uses pyhik (its virtual environment or container), so that
it is the same pyhik version.

In Home Assistant, whose Hikvision integration installs pyhik, once it uses a pyhik release
that includes this module: `docker exec -it homeassistant python -m pyhik dump`. The folder
is then created in the container's current directory, normally `/config`. Without a
terminal (`docker exec` without `-it`), give the device and the password in the environment
instead, for example
`docker exec -e CAMERA_HOST=192.168.1.64 -e CAMERA_PASSWORD="$CAMERA_PASSWORD" homeassistant python -m pyhik dump`.

## 3. Check the image settings

`python -m pyhik checkisapi` runs pyhik's image settings code against the device: it lists
every setting with its options and current value, and with `--write` or `--conflicts` it
tries changes and puts everything back. [TESTING.md](TESTING.md) explains how to run it and
what each check does. Paste its full output (with `-v` for anything that failed) in the
issue.

## 4. Open an issue

[Open an issue](https://github.com/mezz64/pyHik/issues/new/choose) and pick **Camera** or
**NVR**: the form lists what to give. In short:

1. The device: model, firmware, and whether it is a camera or an NVR (and for an NVR, the
   models of the cameras on the channels concerned). Say if it is rebranded.
2. The pyhik version (`pip show pyhik`, or `python -c "import pyhik; print(pyhik.__version__)"`
   in the program's environment). If you use pyhik through a program, its name and version
   (Home Assistant 2026.12, for example).
3. What you did, what you expected, and what happened. For a setting, whether it really
   changed on the device: its own web page shows the truth.
4. The debug log around the problem (section 1).
5. The files from `python -m pyhik dump` (section 2), zipped: drag the zip into the issue.
   For an image setting, the output of `python -m pyhik checkisapi` (section 3).

Before you send anything, look through it: remove host names, IP addresses, user names and
anything else that identifies you or your home. Never include a password, a serial number
or a MAC address.

## 5. Share the files of a new model

Your device works but is not in pyhik's tests yet, or it is rebranded, or it has a new
firmware? Its files from `python -m pyhik dump` are welcome: [CONTRIBUTING.md](CONTRIBUTING.md)
shows how to share them with the **Share a device's files** form, or add them to the tests
yourself in a pull request.
