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
2. Look through the files. The image documents hold settings only; in the event files and
   the stream, addresses, user names, passwords and names are already replaced with
   `REDACTED`, and pictures are left out. Remove anything else you do not want to share.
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

Add the files to `test/fixtures/` in a pull request, with the names `python -m pyhik dump`
gives them:

| File | What it is |
|---|---|
| `image_channels_list-<model>.xml` | the channel list |
| `image_capabilities-<model>-ch<N>.xml` | what each image setting accepts |
| `image_values-<model>-ch<N>.xml` | the current image settings |
| `alert_stream-<model>.txt` | an XML event stream, as recorded |
| `alert_stream_json-<model>.txt` | a JSON event stream, as recorded |
| `device-<model>.txt` | the model, type and firmware (and an NVR's cameras): keep it with the others, so that it stays known where they come from |

For an NVR, you can put the camera's model after the NVR's in the name, for example
`image_capabilities-DS-7608NXI-K2-DS-2CD2385G1-I-ch1.xml` and the same for its values file.

`test/test_fixtures.py` checks every model and every stream it finds there the same way:
the image documents parse, every value fits its setting and can be written on its own, and
pyhik's stream reader gets events out of every recorded stream. Adding the files is enough.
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

Contributions are under the project's MIT license.
