# Contributing to pyhik

Thanks for helping. There are three ways to help with a device, plus code changes:

| You want to | Do this |
|---|---|
| report something that does not work | [TROUBLESHOOTING.md](TROUBLESHOOTING.md), then the **Camera** or **NVR** issue form |
| share the files of a model, a rebranded device or a new firmware, so that pyhik is tested with it | the **Share a device's files** issue form ([below](#share-a-devices-files)) |
| add those files to the tests yourself | a pull request ([below](#add-the-files-yourself)) |

[Open an issue](https://github.com/mezz64/pyHik/issues/new/choose) and pick the form; each
lists what to give.

## Share a device's files

pyhik's tests run against the documents real devices send. Every model added to them is
checked by every test run, so a change cannot break it unnoticed.

1. Save what the device sends, read-only:

   ```bash
   python -m pyhik dump                          # image settings
   python -m pyhik dump --with-events --stream   # also the event documents and 60 s of the event stream
   ```

   Use the second form for a device whose events matter (a door station, a camera with
   smart events), and trigger some events while it records. [TROUBLESHOOTING.md](TROUBLESHOOTING.md#2-capture-what-the-device-sends)
   explains every file and option.
2. Look through the files. In all of them, addresses, user names, passwords and
   names are already replaced with `REDACTED`, and pictures are left out of the stream. Remove anything else you do not want to share.
3. Zip the folder and open the **Share a device's files** form. It asks for the model as
   printed on the label (and the brand, for a rebranded device), the firmware, and your
   agreement that the files are added to the tests under the project's MIT license.

**The model.** The image documents do not say which device they come from.
`python -m pyhik dump` names every file after the model the device reports, and writes
`device-<model>.txt` with that model, the device type and the firmware. A rebranded device
may report the model of the original: that is why the form also asks for the label.

**An NVR.** The files are named after the NVR's model, one capabilities and one values file
per camera (`-ch1`, `-ch2`, ...). `device-<model>.txt` lists the model and firmware of the
camera on each channel.

## Add the files yourself

Put the folder `python -m pyhik dump` wrote in `test/fixtures/devices/`, and open a pull
request. The dump names it `<model>-<firmware>` (for example `DS-2CD2385G1-I-V5.6.3`): name
it so if you used `--output`. Keep the files in it as the dump saved them, names included:

| File | What it is |
|---|---|
| `device-<model>.txt` | the model, type and firmware (and an NVR's cameras), which endpoint each file came from and which ones the device refused: keep it, so that it stays known where the files come from |
| `image_channels_list-<model>.xml` | the channel list |
| `image_capabilities-<model>-ch<N>.xml` | what each image setting accepts |
| `image_values-<model>-ch<N>.xml` | the current image settings |
| `event_triggers-<model>.xml`, `event_triggers_cap-<model>.xml`, `video_channels-<model>.xml`, `motion_detection-<model>.xml` | with `--with-events`: what the event side of pyhik reads when it starts |
| `alert_stream-<model>.txt` | with `--stream`: an XML event stream, as recorded |
| `alert_stream_json-<model>.txt` | with `--stream`: a JSON event stream, as recorded |

Every device is checked the same way:

- `test/test_fixtures.py`: the image documents parse, every value fits its setting and can
  be written on its own, and pyhik's stream reader gets every event out of a recorded
  stream. No file may hold anything the dump takes out: addresses, user names, passwords,
  serial numbers or names (`pyhik.dump.redact()` replaces them with `REDACTED`).
- `test/test_fixture_replay.py`, for a dump made with `--with-events`: `HikCamera` starts
  with the device's files standing in for the device. Its type (camera or NVR) must be the
  one the dump found, and every event in a recorded stream must reach one of the sensors it
  made.
- `test/test_fixture_expected.py`, for the same dumps: what `HikCamera` made of the device
  must be what the folder's `expected.json` says. That is the device's type, model, firmware
  and channels, its sensors, and for each recorded stream what each event did, the state
  changes it published and the state each sensor was left in.

A folder dumped with `--with-events` needs its `expected.json`. Write it, look through it (are
those the sensors the device should have? does an `unknown: <type>` event need one?), and commit it with the folder:

```bash
python -m test.test_fixture_expected --write test/fixtures/devices/<folder>
```

Run the tests before you open the pull request:

```bash
python -m unittest discover -s test -v
```

## Code changes

- The tests run on every pull request, on Python 3.10 to 3.13, with the command above. They
  never touch a device. Add tests for what you change.
- To try image settings code on a real camera or NVR, use `python -m pyhik checkisapi`
  ([TESTING.md](TESTING.md)).
- Say in the pull request which devices and firmware you tried it on.
- If `test_fixture_expected.py` fails, your change does something else with a real device's
  files: the failure shows what. If that is what the change is for, write the files again
  with `python -m test.test_fixture_expected --write` and commit them with the change, so
  that the review shows what it does to each device. If it is not, it is a regression.

Contributions are under the project's MIT license.
