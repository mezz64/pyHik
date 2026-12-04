# Testing the image settings on a real camera or NVR

The unit tests (`python -m unittest discover test -v`) never touch a device. This page is
for trying the code on real hardware before it is released and for reporting what
happens. `python -m pyhik checkisapi` does the work.

## Before you start

- Use an account that has remote configuration rights. The script never prints the
  password and stops at the first authentication error.
- Everything that changes a value puts it back afterwards, even after an error, and then
  reads the device to check. If it could not, it says `NOT RESTORED` (or `NOT TRIED` after
  an authentication error, `NOT CHECKED` when the device could not be read) and tells you
  the value to set by hand.
- Try a camera you do not mind experimenting on. The changes are small (one brightness
  step, WDR and HLC toggled, or the one setting you pick with `--path`) but they are
  real writes.

```bash
git clone git@github.com:mezz64/pyHik.git
cd pyHik
python -m venv .venv && . .venv/bin/activate && pip install -e .
```

## Required Environment Variables

```bash
export CAMERA_HOST=192.168.1.100 # IP address or hostname of your camera or NVR, or a URL such as http://cam:8080
export CAMERA_USERNAME=admin
export CAMERA_PASSWORD='passwd123'
```
> For security, the password is read exclusively from the environment.

## Optional Environment Variables

```bash
export CAMERA_PORT=8080    # Custom port (default: the one in CAMERA_HOST, else 80, or 443 with HTTPS)
export CAMERA_SSL=1        # Use HTTPS (or give CAMERA_HOST as https://...). The port alone does not: with port 443, set this too
export CAMERA_VERIFY_SSL=0 # Disable SSL cert verification
```

`CAMERA_SSL` and `CAMERA_VERIFY_SSL` take 1 or 0 (or true/false, yes/no, on/off). A value the
script does not understand, or a `CAMERA_PORT` that is not a port number, stops it with a message.

You may also use arguments:

* `--host IP/hostname` (`CAMERA_HOST=...`; a URL too)
* `--username admin`   (`CAMERA_USERNAME=...`)
* `--port 8080`        (`CAMERA_PORT=...`)
* `--ssl` / `--no-ssl` (`CAMERA_SSL=1` / `0`; HTTPS on port 443 unless a port is given, or HTTP)
* `--verify` / `--no-verify` (`CAMERA_VERIFY_SSL=1` / `0`)

The arguments win over the environment, and over the scheme and port of a host given as a URL.

## What to run

| Command | What it checks | Changes the device? |
|---|---|---|
| `python -m pyhik checkisapi` | channels, settings (with options and ranges), current values | No |
| `python -m pyhik checkisapi --write` | changes one number by one step (brightness), reads it back, restores it. With `--path` it can change a switch or a select instead (see below). If the change switched another setting off to make room, that one is put back too | Briefly |
| `python -m pyhik checkisapi --conflicts` | WDR, HLC, BLC and defog cannot all be on together. For every pair that the device offers it turns one on, then the other and prints a table of what happened. Checks that pyhik switches the other one off by itself and shows the refusal code the device used | Briefly (restores everything) |
| `python -m pyhik checkisapi --bad-password` | a wrong password is reported as an authentication failure by each client: `ISAPIAuthError` 401 from `ISAPIClient` and `HikCamera.auth_failed` | No but it makes at least four failed logins (each client tries Digest, then Basic) and the device may log them. Do not use it on an account close to being locked |
| `python -m pyhik checkisapi --holidays` | how the device lists its holidays, unused slots included (see [below](#help-wanted-holidays-and-alarm-ports-of-an-nvr)) | No |
| `python -m pyhik checkisapi --io-proxy` | the alarm ports of the cameras on an NVR's channels, and whether the NVR answers their per-port endpoints (see [below](#help-wanted-holidays-and-alarm-ports-of-an-nvr)). Nothing is triggered | No |
| `python -m pyhik checkisapi --all` | all of the above | Briefly |
| add `--proxy` / `--no-proxy` | force the NVR (ImageProxy) or the camera endpoints. Normally not needed: the script uses the NVR endpoints for an NVR or DVR, and for any device whose camera image endpoints fail while the NVR endpoints work | as above |
| add `--channel N` | use channel ID N instead of the first listed | as above |
| add `--path Some/path` | with `--write`, change this setting instead of brightness. Take the path from the list the read-only run prints (a plain `--write` also suggests a few switch and select paths). A number moves one step, a switch flips (true to false or false to true), a select takes the first option that is not the current one. Always put back afterwards | as above |
| add `-v` | print pyhik's debug log, which shows every retry and how a conflict is resolved, during `--conflicts` too | |

Each check ends with `PASS`, `FAIL` or `SKIP` and the run ends with a summary. The exit
code is 0 when nothing failed, 1 when a check failed and 2 when the device could not be
reached or refused the login.

A `SKIP` is normal: for example `--conflicts` is skipped on a device that offers fewer than
two of WDR, HLC, BLC and defog, and `--write --path` is skipped when the path is not in the
list, the setting has no other value to try, or the device does not report it right now
(the list also shows what belongs to a mode that is off, with its default value).

### Changing a switch or a select

```bash
python -m pyhik checkisapi --channel 1 --write --path enableImageLossDetection
```

The script prints what it changes (`path (switch): true -> false`), the result, the value
read back, and `restore ...: restored`. Use the exact path from the read-only run: an NVR
can list settings with other names than a camera does.

A select shown as `(linked to BLC/enabled)` is the mode of a feature that also has an on/off
flag. It is changed and put back together with that flag: its off option switches the feature
off, any other option switches it on with that mode.

### What the `--conflicts` table looks like

```
   already on    | turn on: WDR=open    WDR=auto    HLC         BLC=CENTER
   -------------------------------------------------------------------------
   WDR=open      |          -           -           >           >
   HLC           |          >           >           -           =
   BLC=CENTER    |          >           >           =           -

   = both can be on     > the other one was switched off, the change worked
   X refused            ? could not be tried     - same setting
   WDR on, then HLC: WDR was switched off (by pyhik: WDR/mode) after WDROrDehazeMutexHLC
   HLC on, then WDR=open: HLC was switched off (by pyhik: HLC/enabled) after HLCMutexWDROrDehaze
   ...
```

Read it as "with the row on, turn the column on". `>` is the normal result on a camera that
has the conflict: the device refused with the code shown, pyhik switched the other setting off
and the change went through. `=` means this device allows both. `X` is a failure: the device
refused and pyhik did not know how to resolve it. That is the case to report, with the code
shown. `?` means the case could not be set up, because the device refused to switch one of
the settings on or off beforehand; the line under the table says which. The cases depend on
which of WDR, HLC, BLC and defog your device offers; with fewer than two the check is skipped.
The camera's original values are put back at the end (`restore ...: restored` for each setting
that the last case left different). That includes a setting pyhik switched off by itself to
make room, even one that is not in the table.

After a restore, the script compares everything else with what it read at the start. If
a setting it did not change is different now, it prints a `note: also different from
before ...` line and leaves that setting alone: the device changed it by itself (some
reset a level when its feature is switched), or someone else did. Check those by hand.

## NVRs

Nothing special is needed: the script asks the device for its type and, for an NVR or DVR (or a device
whose camera endpoints fail while the NVR endpoints work), lists the attached cameras as channels and reads and writes them through the ImageProxy
endpoints. It prints `proxy endpoints: yes ...` with the reason, so you can see what it chose.
`--write` and `--conflicts` act on the first channel, or on the one given with `--channel`,
so you can test one camera behind the NVR at a time. Run the read-only check first.
If you report an issue, say whether the NVR is a Hikvision or a rebranded one.

### When the device information cannot be read

If the device information request fails, the script prints, for example,
`device: model=?, type=?, firmware=? (ISAPIError: Request failed with status 503)` and carries
on: it asks only once, and falls back to trying the camera endpoints and then the NVR endpoints.
That line is not a failure of the check. Please include it in a report, because it has the error.
An account that may not read the device information (403) is carried on from the same way.

A rejected login (401) is not carried on from: the run stops at that request, here as
everywhere else; a wrong password is not tried again. A missing permission (403) does not count
toward the device's lock of the account: a setting the check changed is still put back after one,
that check is reported as failed (`not permitted`), and the other checks and the summary still run.

## Help wanted: holidays and alarm ports of an NVR

Two questions about NVRs can only be answered with output from real devices. If you have an
NVR (or a camera with holidays or alarm ports), please run, read-only:

```bash
python -m pyhik checkisapi --holidays --io-proxy
```

and paste the full output in an issue. It sends only GET requests, never triggers an
output and changes nothing.

- `--holidays` shows every holiday slot: its ID, flag, mode and dates, so that we can see
  what an unused slot looks like (empty, or filled with a default name and dates). A name
  is shown only when it looks like a device's default (`Holiday3`); any other name may be
  personal, so only its length is shown.
- `--io-proxy` lists the alarm ports of the cameras on the NVR's channels (IDs such as 201:
  channel 2, port 1) and whether `/ISAPI/System/IO/inputs/<ID>` and its `status` answer
  for them. It prints IDs, HTTP codes and states only, never the documents: the NVR's lists
  hold the cameras' passwords.

As in the other checks, a 403 on the holiday list or on the NVR's port lists fails that
report (`not permitted`) and the run goes on. A 403 from one of the per-port endpoints is
only shown: whether the NVR answers them is what `--io-proxy` reports.

## Reporting a problem

Open an issue with the full output of the run (with `-v` for anything that failed), the
exact command you ran, and whether the setting really changed on the device (its own web
page shows the truth). [TROUBLESHOOTING.md](TROUBLESHOOTING.md) has the rest: the debug log,
the device's documents from `python -m pyhik dump`, and the issue forms for a camera or an
NVR. Do not include the password, serial number or MAC address.
