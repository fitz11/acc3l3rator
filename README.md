# acc3l3rator

A drag-run acceleration logger: a Seeed XIAO ESP32C3 and an MPU-6050
(GY-521 breakout). It records forward acceleration (plus the other axes and
the gyro) through a pass and keeps the run in flash, so you can read it out
over USB afterwards.

## Wiring

| GY-521 | XIAO ESP32C3 |
|--------|--------------|
| VCC    | 5V           |
| GND    | GND          |
| SCL    | D5 (GPIO7)   |
| SDA    | D4 (GPIO6)   |
| INT    | D2 (GPIO4)   |
| XDA, XCL, AD0 | not connected |

Status LED (one WS2812B):

| WS2812B | XIAO ESP32C3 |
|---------|--------------|
| VDD     | 5V           |
| GND     | GND          |
| DIN     | D3 (GPIO5), through a 330 Ω resistor |

The XIAO drives DIN at 3.3 V, just under what a 5 V WS2812B formally
needs. It usually works. If the LED flickers or shows wrong colours, power
VDD through a small diode (1N4148 or similar) from 5V; the lower supply
makes 3.3 V a solid "high".

## Status LED

| LED                               | Meaning                                       |
|-----------------------------------|-----------------------------------------------|
| dim white                         | starting up                                   |
| red, fast blink                   | sensor not answering: check wiring            |
| yellow, breathing                 | zeroing: keep the car still                   |
| orange, fast blink                | moved during zeroing; starting over           |
| green                             | armed, waiting for launch                     |
| green, orange blip every 2 s      | armed, storage full: the oldest run will be replaced |
| green, red blip every 2 s         | armed, but runs cannot be saved               |
| blue                              | recording                                     |
| blue, fast blink                  | saving: **do not unplug**                     |
| white, slow blink                 | run saved: safe to unplug                     |
| red                               | saving failed                                 |

## Flashing

```sh
cargo run --release
```

The runner in `.cargo/config.toml` passes `--partition-table partitions.csv`,
which adds the `runlog` partition that stores runs and the `config` partition
that holds the settings (see [Settings](#settings)). Flashing without it means
runs are not saved and settings are not read. Reflashing does not erase
stored runs or settings.

## At the track

1. Mount the board rigidly, at any angle. Pointing the sensor's X axis
   forward (or setting `forward_axis`, see [Settings](#settings)) makes the
   `fwd_g` column read straight away; the desktop app works out the real
   forward direction either way.
2. At the line, power it from a USB power bank with the car level and
   still. It zeroes for 1 second (yellow), measuring which way is down,
   then arms (green).
3. Make the pass. A push of over 0.25 g in any horizontal direction, held
   for 80 ms, starts the recording, which keeps the 1 s before launch and
   the 59 s after (with the default settings). Braking, cornering and
   reversing count as pushes too, so arm it at the line rather than in the
   pits, or press Restart board in the app once staged. To trigger on
   forward pushes only, set `trigger_mode=forward` (then keep the forward
   axis within about 45° of forward).
4. The run is saved to flash. Wait for the slow white blink before
   unplugging. Each power-up records **one** run, so the
   drive back cannot overwrite it. Power-cycle before the next pass.

Up to 8 runs are kept; when all slots are full the oldest is replaced.

## Desktop app

`tools/gui.py` does all of this in one window: flash the firmware, watch
the console and a live sensor chart, download runs, and plot them.

```sh
uv run tools/gui.py                      # fetches pyserial + matplotlib itself
# or: pip install pyserial matplotlib && python3 tools/gui.py
```

- **Monitor**: the board's console, quick commands, and a live readout of
  the horizontal push and forward acceleration against the launch trigger.
- **Runs**: the runs on the board. Double-click one to download it as CSV
  (to `runs/` by default) and plot it. A download takes about 25 s.
  *Download all* fetches every run not yet downloaded this session.
- **Plot**: any of the axes, plus speed, 60 ft and ⅛ mile *estimated* by
  integrating forward acceleration. Tick "Overlay runs" to compare passes;
  the **Runs** checkboxes show or hide each loaded run (here and on the
  Orientation tab), and each run keeps its own colour in every chart.
  The **inferred forward** chart works out which way the car points from
  the run itself, so the board can sit askew: it takes gravity from the
  second before launch, then finds the direction the car accelerated in
  during the first 4 s (a drag car goes straight). The board can be
  canted at any angle, even on its edge or upside down, and the default
  launch trigger works at any angle too. It shades accelerating
  green and braking red, and speed uses this axis when the fit is clear.
  It is not trusted (and says why) when the launch had too much sideways
  motion, or the sensor rotated, which means it isn't mounted firmly.
- **Orientation**: a sanity check on the inferred forward axis. It draws
  each loaded run's forward axis (and the "up" it measured before launch)
  against the sensor's own x, y and z, in a 3D view you can turn and seen
  from above the board, with the configured axis for comparison. Runs from
  the same mounting should point the same way; the summary says how
  closely the trusted ones agree. A canted board's forward axis leaves the
  board's plane: its "elevation" says by how much.
- **Flash**: flashes firmware with `partitions.csv`; stored runs and
  settings survive. Pick the firmware: this repo's own build (built first
  if ticked), any [release](#releases-and-updates), the firmware a packaged
  app came with, or any ELF file. By default it downloads the board's runs
  first. Beside the button: the firmware the board runs. **Board settings** edits the settings (below), with the
  run length worked out as you type, and checks them against the same
  limits as the firmware. *Write to board* writes just the settings, no
  build or flash needed; *Read from board* loads the board's. The app
  remembers the last settings written in `acc3l3rator.config`.

**Restart board (re-arm)** restarts the logger so it records the next run,
without unplugging it. Opening the port restarts the board too.

**Demo Mode** (a toggle) swaps in five synthetic passes, no board needed:
the same pass with the board mounted square, askew, backwards, loose
(which the inference flags), and canted 50°. Use them to try the Plot and Orientation
tabs. The board status reads `--DEMO--` while it's on. Press it again, or
open or download a real run, to go back to your own runs.

Tests for the forward-axis inference, the demo runs and the orientation
view: `uv run --with pytest --with pyserial --with matplotlib pytest tools/`.

If the fonts look blocky, that Python's Tk has no font smoothing (true of
Pythons installed by uv or mise on Linux). Use the system one:
`uv run --python /usr/bin/python3 tools/gui.py`.

### Running it without the repo

Run from this repo, the app keeps everything here: firmware from
`target/`, runs in `runs/`, settings in `acc3l3rator.config`. Anywhere else
it uses the user's own folders:

| | In the repo | Packaged, or away from the repo |
| --- | --- | --- |
| Runs | `runs/` | `Documents/acc3l3rator/runs` |
| Last settings written | `acc3l3rator.config` | `%LOCALAPPDATA%\acc3l3rator` (Windows), `~/.config/acc3l3rator` (Linux), `~/Library/Application Support/acc3l3rator` (macOS) |
| Firmware, `partitions.csv`, espflash | the repo, `target/`, `PATH` | inside the app |

To package it as a folder that runs with no Python, Rust or espflash
installed, build the firmware, then freeze the app on the OS it is for
(PyInstaller can't cross-compile):

```sh
cargo build --release
uv run --with pyinstaller --with pyserial --with matplotlib \
    pyinstaller --noconfirm tools/acc3l3rator.spec
```

That gives `dist/acc3l3rator/`, with `acc3l3rator` (`.exe` on Windows) to
start it. It carries the firmware it was built with and flashes that; Build
first is greyed out. On Windows, `iscc /DAppVersion=X.Y.Z installer\acc3l3rator.iss`
(Inno Setup 6) wraps that folder in `dist\acc3l3rator-setup-X.Y.Z.exe`. See
`docs/windows-app-design.md` for the design.

### On Windows

The installer carries everything the app needs; nothing else has to be
installed on Windows 10 or 11.

- **USB driver: none.** The XIAO ESP32-C3's USB port is a standard USB
  serial device, and Windows 10 and 11 load their own driver for it. It
  shows as "USB Serial Device (COMx)" in Device Manager, and the app finds
  it by itself. A second entry, "USB JTAG/serial debug unit", may show
  without a driver: that's the chip's debug interface, which the app
  doesn't use. Leave it be. (Windows 7 and 8 would need a driver, and
  aren't supported.)
- **A data cable.** Many USB-C cables only charge. If no COM port shows
  up when the board is plugged in, try another cable.
- **One program at a time.** Only one program can hold the port: close
  the Arduino IDE's serial monitor, PuTTY and the like, or the app can't
  connect or flash.
- **The Visual C++ runtime** (`VCRUNTIME140.dll`), which espflash needs,
  ships inside the app next to espflash, so it doesn't need installing.
  Running `tools/gui.py` from source with espflash downloaded separately
  does need it: install Microsoft's "Visual C++ Redistributable (x64)" if
  espflash says `VCRUNTIME140.dll` was not found.
- **First run of the installer.** It isn't signed yet, so SmartScreen says
  "Windows protected your PC": press *More info*, then *Run anyway*. It
  installs for your user only (no admin prompt), to
  `%LOCALAPPDATA%\Programs\acc3l3rator`.
- **If the board won't connect or flash** (after a crash, or a bad
  flash): unplug it, hold the BOOT button while plugging it back in, then
  flash. That starts its built-in loader, which always answers.

To run `tools/gui.py` from source on Windows instead: install Python from
python.org (Tk comes with it) or uv, and get espflash from its
[releases](https://github.com/esp-rs/espflash/releases)
(`espflash-x86_64-pc-windows-msvc.zip`), put somewhere on `PATH` or in
`%USERPROFILE%\.cargo\bin`. `cargo install espflash` also works, but needs
Rust and the Visual Studio C++ build tools.

## Releases and updates

The app can flash any published firmware release, newer or older, and keep
itself up to date. One version number covers both, Cargo.toml's `version`.

**Publishing a release.** `.github/workflows/release.yml` runs on a version
tag. It builds the firmware and the Windows installer, then publishes them
as one GitHub Release: the ELF, `partitions.csv`, `manifest.json` (the
version, SHA-256s, storage format and protocol) and
`acc3l3rator-setup-X.Y.Z.exe` with its `.sha256`.

```sh
# bump `version` in Cargo.toml, commit, then:
git tag -a v0.2.0 -m "What changed (this becomes the release notes)"
git push origin v0.2.0
```

A tag with a hyphen (`v0.2.0-rc1`) makes a pre-release: its firmware is
offered, but apps don't update to it. Bump `STORAGE_FORMAT` in
`src/config.rs` when the way runs are stored changes.

**The serial protocol.** `PROTOCOL` in `src/config.rs` numbers what the app
relies on in the firmware: the commands, every line it prints (a dump's
CSV too), the state names and the settings keys.
`tools/serial-protocol.txt` records all of these for the current number.
The tests and the release workflow run `python3 tools/protocol.py check`,
which fails, showing the difference, once the firmware changes any of
them. Then decide:

- If an app that knows the current number would misread or misdrive the
  new firmware (a command, key or parsed line renamed or removed, a CSV
  column changed), bump `PROTOCOL` and the newest of `APP_PROTOCOLS` in
  `tools/updates.py`, then `python3 tools/protocol.py record`.
- If old apps still work (reworded messages the app doesn't parse, new
  commands, lines or keys), keep the number:
  `python3 tools/protocol.py record --compatible`.

The app refuses to flash firmware with a protocol outside `APP_PROTOCOLS`,
and warns when the connected board's firmware has one.

**In the app.**
- *Flash* lists the releases with firmware, with their notes. Flashing
  one downloads it and checks its SHA-256 (it's kept, so it flashes
  offline next time), downloads the board's runs, flashes, then checks the
  board came back with the new version. It warns before a release that
  stores runs differently from the board's firmware, or rolls it back, and
  refuses one that needs a newer app.
- At start, at most once a day, and on *Check for updates*, the app looks
  for a newer release of itself. An installed Windows app offers *Update
  now*: it downloads the installer, checks its SHA-256, closes, installs
  silently and opens the new version. Runs and settings are kept. Other
  copies point to the release page.

**Where releases come from.** `GITHUB_REPO` in `tools/updates.py` names
the GitHub repo releases come from: [fitz11/acc3l3rator](https://github.com/fitz11/acc3l3rator/releases).
It must stay public:
the app has no token to read a private one.

To try releases and updates without publishing, make a local feed, which the app
reads the same way as GitHub's:

```sh
cargo build --release
python3 tools/release.py assets --out dist/release --notes "What changed"
python3 tools/release.py feed dist/feed dist/release   # add --installer for an .exe
ACC3L3RATOR_RELEASES=dist/feed uv run tools/gui.py
```

`ACC3L3RATOR_RELEASES` also takes "owner/repo" or an https:// URL, to
point a copy at another set of releases. `python3 tools/updates.py
dist/feed` lists what a feed offers.

## Getting the data

Plug the board into a laptop. With `espflash monitor` (or any serial
terminal) you can type:

| Command     | What it does                         |
|-------------|--------------------------------------|
| `list`      | stored runs                          |
| `dump [id]` | print a run as CSV (newest if no id) |
| `live`      | toggle a 10 Hz sensor readout        |
| `status`    | what the logger is doing             |
| `erase yes` | delete every stored run              |

To save a run to a file instead:

```sh
pip install pyserial matplotlib
python3 tools/capture.py /dev/ttyACM0 --plot
```

A run CSV starts with a header of `# key=value` lines in sections, then
the data:

```
# acc3l3rator run format=2
# [config]
# sample_rate_hz=200
# accel_range_g=8
# trigger_mode=horizontal
# trigger_threshold_g=0.25
# trigger_hold_ms=80
# [run]
# run_id=3
# samples=12000
# trigger_index=200
# forward_axis=+x
# bias_g=-0.0830,0.0500,1.0950
# gaps=0
# [data]
t_s,ax_g,ay_g,az_g,gx_dps,gy_dps,gz_dps,fwd_g
-1.0000,-0.0684,-0.0146,1.1035,-1.05,0.55,3.34,0.0146
...
```

- `[config]`: the settings the run was **recorded** with, stored with the
  run, so changing the settings later doesn't change them. Runs recorded
  before a setting was stored leave it out.
- `[run]`: facts about the recording: `trigger_index` is the launch
  sample, `bias_g` the at-rest reading, `gaps` the count of missed samples.
- `[data]`: `t_s` (seconds from launch), `ax_g ay_g az_g` (raw, gravity
  included), `gx_dps gy_dps gz_dps`, and `fwd_g` (forward axis with the
  at-rest reading subtracted).

Readers ignore keys and sections they don't know, so later firmware can
add settings. Runs saved before format 2 have one `#` line with no
sections; the desktop app reads both. Spreadsheets can skip the `#`
lines as comments.

## Settings

The settings live as text in the board's `config` flash partition, so they
change without rebuilding the firmware. The board reads them at power-up;
`settings` on the console (or the boot message) shows the ones in use.

| Setting | Default | Allowed | |
|---|---|---|---|
| `sample_rate_hz` | 200 | 100, 125, 200, 250 | samples per second |
| `accel_range_g` | 8 | 2, 4, 8, 16 | ±g before readings clip; ±2 g can clip a hard launch |
| `run_samples` | 12000 | 1000 to 12000 | samples per run: at 200 Hz, 12000 is 60 s |
| `pre_trigger_samples` | 1 s worth | 0 to half of `run_samples` | samples kept from before launch |
| `trigger_mode` | horizontal | horizontal, forward | what starts a run: a push in any horizontal direction, or forward along `forward_axis` only |
| `trigger_threshold_g` | 0.25 | 0.05 to 2.0, at most half the range | how hard the push must be |
| `trigger_hold_ms` | 80 | 10 to 1000 | how long it must last, so bumps don't count |
| `forward_axis` | +x | +x, -x, +y, -y, +z, -z | the sensor axis that points forward, for `fwd_g` and the forward trigger |
| `led_brightness` | 100 | 10 to 255 | status LED brightness |

A settings file is one `key=value` per line, `#` starting a comment:

```
sample_rate_hz=200
accel_range_g=8
trigger_threshold_g=0.3
```

The Flash tab writes it. Without the app, write it with
`espflash write-bin 0xe000 acc3l3rator.config` (`0xe000` is the `config`
partition in `partitions.csv`). A missing setting uses its default; a value
out of range, an unknown key, or a malformed line is reported on the console
and that setting uses its default, so a bad file can't stop the logger
working. Each run records the settings it was made with (see the CSV's
`[config]` section).

The gyro range (±500 °/s), the sensor's 44 Hz filter, and the zeroing
window are fixed in the firmware (`src/settings.rs`, `src/config.rs`).

## License

MIT: see [LICENSE](LICENSE).
