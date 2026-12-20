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
which adds the `runlog` partition that stores runs. Flashing without it means
runs are not saved. Reflashing does not erase stored runs.

## At the track

1. Mount the board rigidly with the sensor's X axis pointing forward, or
   change `FORWARD_AXIS` / `FORWARD_SIGN` in `src/config.rs`.
2. Power it from a USB power bank with the car level and still. It zeroes
   for 1 second (yellow), then arms (green).
3. Make the pass. A sustained push over 0.25 g starts the recording, which
   keeps the 1 s before launch and the 39 s after.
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
  forward acceleration against the launch trigger.
- **Runs**: the runs on the board. Double-click one to download it as CSV
  (to `runs/` by default) and plot it. A download takes about 20 s.
- **Plot**: any of the axes, plus speed, 60 ft and ⅛ mile *estimated* by
  integrating forward acceleration. Tick "Overlay runs" to compare passes.
  The **inferred forward** chart works out which way the car points from
  the run itself, so the board can sit askew: it takes gravity from the
  second before launch, then finds the direction the car accelerated in
  during the first 4 s (a drag car goes straight). It shades accelerating
  green and braking red, and speed uses this axis when the fit is clear.
  It is not trusted (and says why) when the launch had too much sideways
  motion, or the sensor rotated, which means it isn't mounted firmly.
- **Flash**: builds and flashes with `partitions.csv`. Stored runs survive.

**Restart board (re-arm)** restarts the logger so it records the next run,
without unplugging it. Opening the port restarts the board too.

Tests for the forward-axis inference:
`uv run --with pytest --with pyserial --with matplotlib pytest tools/test_forward.py`.

If the fonts look blocky, that Python's Tk has no font smoothing (true of
Pythons installed by uv or mise on Linux). Use the system one:
`uv run --python /usr/bin/python3 tools/gui.py`.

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

CSV columns: `t_s` (seconds from launch), `ax_g ay_g az_g` (raw, gravity
included), `gx_dps gy_dps gz_dps`, and `fwd_g` (forward axis with the
at-rest reading subtracted).

## Settings

Everything tunable is in `src/config.rs`: range (±8 g by default), filter,
sample rate (250 Hz), run length, trigger threshold, and mounting axis.
