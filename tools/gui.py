#!/usr/bin/env python3
# /// script
# requires-python = ">=3.9"
# dependencies = ["pyserial>=3.5", "matplotlib>=3.6"]
# ///
"""Desktop tool for the acc3l3rator logger: flash, monitor, download, plot.

    uv run tools/gui.py                       # fetches the dependencies itself
    pip install pyserial matplotlib && python3 tools/gui.py

Needs Tk, which ships with Python (on some Linux distributions it is a
separate `python3-tk` / `tk` package). Flashing also needs `espflash`, and
`cargo` if you build before flashing.

Run from the repo, it keeps everything in the repo. Packaged with
`tools/acc3l3rator.spec`, or run away from the repo, it puts runs in
Documents/acc3l3rator/runs and settings in the user's app-data folder.

Only one program can hold the serial port: close `espflash monitor` and
`tools/capture.py` first.
"""

from __future__ import annotations

import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import tkinter as tk
import webbrowser
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from tkinter import filedialog, font as tkfont, messagebox, scrolledtext, ttk


def _point_tk_at_its_library() -> None:
    """Python builds that bundle Tcl/Tk (python-build-standalone, which uv and
    mise install) can't find it from inside a virtualenv, such as the one
    `uv run` makes. Point Tk at the base install's copy."""
    if "TCL_LIBRARY" in os.environ or getattr(sys, "frozen", False):  # PyInstaller sets its own
        return
    lib = Path(sys.base_prefix) / "lib"
    for tcl in sorted(lib.glob("tcl[89].*"), reverse=True):
        if (tcl / "init.tcl").is_file():
            os.environ["TCL_LIBRARY"] = str(tcl)
            tk_dir = lib / tcl.name.replace("tcl", "tk", 1)
            if tk_dir.is_dir():
                os.environ.setdefault("TK_LIBRARY", str(tk_dir))
            return


_point_tk_at_its_library()

try:
    import serial
    from serial.tools import list_ports
except ImportError:
    sys.exit("pyserial is missing: `pip install pyserial`, or run with `uv run tools/gui.py`.")

try:
    import matplotlib

    matplotlib.use("TkAgg")
    import numpy as np
    from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg, NavigationToolbar2Tk
    from matplotlib.colors import to_hex
    from matplotlib.figure import Figure
    from mpl_toolkits.mplot3d.art3d import Poly3DCollection

    HAVE_MPL = True
except ImportError:
    HAVE_MPL = False

import updates  # noqa: E402  (beside this file)

# Where things live. Three ways to run the app:
#  - from a checkout of the repo: everything in the repo, as a developer expects
#    (firmware from target/, runs in runs/, settings in acc3l3rator.config);
#  - packaged with PyInstaller (sys.frozen): partitions.csv, the firmware and
#    espflash ship inside the app; runs and settings go to the user's folders;
#  - this script on its own, away from the repo: like packaged, but with the
#    tools found on PATH.
FROZEN = bool(getattr(sys, "frozen", False))
# The files that ship with the app: the repo checkout, or PyInstaller's bundle folder.
ROOT = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent)) if FROZEN else Path(__file__).resolve().parent.parent
IN_REPO = not FROZEN and (ROOT / "Cargo.toml").is_file()
APP_NAME = "acc3l3rator"


def user_data_dir() -> Path:
    """Where the app keeps its own files, outside any install folder, so they
    survive reinstalls and updates."""
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    elif sys.platform == "darwin":
        base = str(Path.home() / "Library" / "Application Support")
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / APP_NAME


def user_cache_dir() -> Path:
    """Where downloaded firmware and installers are kept: they can be fetched again."""
    if os.name == "nt":
        return user_data_dir()
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / APP_NAME
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / APP_NAME


def documents_dir() -> Path:
    """The user's Documents folder, wherever it really is (OneDrive can move
    it on Windows, and Linux desktops can rename it)."""
    if os.name == "nt":
        try:
            import ctypes
            import uuid
            from ctypes import wintypes

            folder_id = uuid.UUID("{FDD39AD0-238F-46AF-ADB4-6C85480369C7}")  # FOLDERID_Documents
            guid = (ctypes.c_byte * 16).from_buffer_copy(folder_id.bytes_le)
            out = ctypes.c_wchar_p()
            shell32 = ctypes.windll.shell32
            shell32.SHGetKnownFolderPath.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.HANDLE,
                                                     ctypes.POINTER(ctypes.c_wchar_p)]
            if shell32.SHGetKnownFolderPath(ctypes.byref(guid), 0, None, ctypes.byref(out)) == 0:
                path = out.value
                ctypes.windll.ole32.CoTaskMemFree(out)
                if path:
                    return Path(path)
        except (OSError, AttributeError, ValueError):
            pass
    elif sys.platform != "darwin":
        config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
        try:
            for line in (config / "user-dirs.dirs").read_text(encoding="utf-8").splitlines():
                m = re.match(r'\s*XDG_DOCUMENTS_DIR="(.*)"\s*$', line)
                if m:
                    path = Path(m.group(1).replace("$HOME", str(Path.home())))
                    if path != Path.home():  # a desktop with no Documents folder points it at home
                        return path
        except OSError:
            pass
    return Path.home() / "Documents"


PARTITIONS = ROOT / "partitions.csv"
if FROZEN:
    DEFAULT_ELF = ROOT / "firmware" / f"{APP_NAME}.elf"
else:
    DEFAULT_ELF = ROOT / "target" / "riscv32imc-unknown-none-elf" / "release" / APP_NAME
if IN_REPO:
    SETTINGS_FILE = ROOT / "acc3l3rator.config"  # the settings last written, reloaded at start
    FILES_DIR = ROOT  # where file dialogs start
else:
    SETTINGS_FILE = user_data_dir() / "acc3l3rator.config"
    FILES_DIR = documents_dir() / APP_NAME
RUNS_DIR = FILES_DIR / "runs"
# One version for the app and the firmware: Cargo.toml's, or the one written into a packaged app.
APP_VERSION = updates.app_version(ROOT, FROZEN)
UPDATE_SCHEDULE = user_data_dir() / "updates.json"


def existing_dir(path: Path) -> str:
    """`path`, or its nearest folder that exists: where a file dialog can start."""
    path = path.expanduser()
    while not path.is_dir() and path != path.parent:
        path = path.parent
    return str(path if path.is_dir() else Path.home())

ESPRESSIF_VID = 0x303A
BAUD = 115200
G = 9.80665
MPH_PER_MPS = 2.236936
FT_PER_M = 3.28084
LIVE_SECONDS = 20

NUM = r"([-+]?\d+(?:\.\d+)?)"
# The horizontal push (what the default trigger watches) is missing from older firmware.
LIVE_RE = re.compile(
    rf"fwd\s*{NUM} g \| accel x\s*{NUM} y\s*{NUM} z\s*{NUM} g \| gyro x\s*{NUM} y\s*{NUM} z\s*{NUM} dps"
    rf"(?: \| horiz\s*{NUM} g)?"
)
RUN_RE = re.compile(r"run\s+(\d+): ([\d.]+) s after launch, (\d+) Hz, (\d+) gaps \(slot (\d+)\)")
SLOTS_RE = re.compile(r"(\d+) of (\d+) run slots used")
STATUS_RE = re.compile(r"Status: (\w+)")
# `Settings (config partition): sample_rate_hz=200 ...`, at boot and on `settings`.
SETTINGS_RE = re.compile(r"^Settings \(([^)]*)\): (.*\S)\s*$")
TRIGGER_RE = re.compile(r"trigger ([\d.]+) g(?: (horizontal|forward))?")  # no mode: older firmware, forward
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
# Emoji and other characters that some Tk builds draw as `\uXXXX`.
UNDRAWABLE_RE = re.compile(r"[^\t\n\x20-\x7e\xa0-\xff]+ ?")


def printable(text: str) -> str:
    return UNDRAWABLE_RE.sub("", ANSI_RE.sub("", text))

# Board state, from the firmware's own messages: (line prefix, label).
STATE_LINES = [
    ("Zeroing.", "Zeroing"),
    ("Moved during zeroing", "Zeroing (moved)"),
    ("Armed.", "Armed"),
    ("Launch detected", "Recording"),
    ("Recording complete", "Saving: don't unplug"),
    ("Saved run", "Saved: safe to unplug"),
    ("ERROR: saving the run failed", "Save failed"),
    ("ERROR: run captured but storage", "Run not saved"),
    ("ERROR: sensor not responding", "Sensor not responding"),
    ("PANIC", "Crashed"),
]
STATUS_NAMES = {
    "Starting": "Starting",
    "SensorError": "Sensor not responding",
    "Zeroing": "Zeroing",
    "Armed": "Armed",
    "Recording": "Recording",
    "Saving": "Saving: don't unplug",
    "Saved": "Saved: safe to unplug",
    "SaveFailed": "Save failed",
}
DEMO_COLOR = "#6a1b9a"
DEMO_STATE = "--DEMO--"

STATE_COLORS = {
    "Armed": "#2e7d32",
    "Recording": "#1565c0",
    "Saving": "#1565c0",
    "Saved": "#555555",
    "Zeroing": "#b8860b",
}

SERIES = {
    "inferred": ("inferred forward", "inferred"),
    "fwd_g": ("forward", "accel"),
    "ax_g": ("accel x", "accel"),
    "ay_g": ("accel y", "accel"),
    "az_g": ("accel z", "accel"),
    "gx_dps": ("gyro x", "gyro"),
    "gy_dps": ("gyro y", "gyro"),
    "gz_dps": ("gyro z", "gyro"),
    "speed": ("speed (est.)", "speed"),
}
LINE_STYLES = ["-", "--", ":", "-."]  # per series, when colour marks the run
GROUP_LABELS = {
    "inferred": "inferred forward (g)",
    "accel": "acceleration (g)",
    "gyro": "rotation (°/s)",
    "speed": "speed (mph, est.)",
}


# ---------------------------------------------------------------------------
# Serial link


class Link:
    """Owns the serial port. A reader thread turns its output into events."""

    def __init__(self, device: str, events: queue.Queue):
        self.events = events
        self.ser = serial.Serial()
        self.ser.port = device
        self.ser.baudrate = BAUD
        self.ser.timeout = 0.1
        # Keep DTR/RTS low so we don't hold the chip in reset or boot mode.
        self.ser.dtr = False
        self.ser.rts = False
        self.ser.open()
        self.expect_dump = False
        self._dump: dict | None = None
        self._runs: list[dict] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._read_loop, daemon=True)
        self._thread.start()

    def send(self, text: str) -> None:
        self.ser.write((text + "\r").encode())

    def restart_board(self) -> None:
        # On the ESP32-C3's USB serial, RTS high with DTR low resets the chip
        # into its normal (not download) boot.
        self.ser.dtr = False
        self.ser.rts = True
        time.sleep(0.1)
        self.ser.rts = False

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=1)
        try:
            self.ser.close()
        except Exception:
            pass

    def _read_loop(self) -> None:
        buf = b""
        try:
            while not self._stop.is_set():
                chunk = self.ser.read(self.ser.in_waiting or 1)
                if not chunk:
                    continue
                buf += chunk
                *lines, buf = buf.split(b"\n")
                for raw in lines:
                    self._line(raw.decode(errors="replace").rstrip("\r"))
        except (serial.SerialException, OSError, TypeError) as e:
            if not self._stop.is_set():
                self.events.put(("lost", str(e)))

    def _line(self, line: str) -> None:
        put = self.events.put
        dump = self._dump
        if dump is not None:
            if line.startswith("=== END RUN"):
                self._dump = None
                put(("dump_done", dump["run_id"], dump["lines"], line))
            elif not line or LIVE_RE.search(line):
                pass  # a live readout line interleaved with the dump
            else:
                dump["lines"].append(line)
                if line.startswith("#"):
                    meta = parse_meta(line)
                    if "samples" in meta:  # one key per line since format 2
                        dump["total"] = int(meta["samples"] or 0)
                elif line[0] in "-0123456789":
                    dump["n"] += 1
                    if dump["n"] % 200 == 0:
                        put(("dump_progress", dump["n"], dump["total"]))
            return

        if line.startswith("=== BEGIN RUN"):
            self.expect_dump = False
            self._dump = {"run_id": int(line.split()[-1]), "lines": [], "n": 0, "total": 0}
            put(("dump_begin", self._dump["run_id"]))
            return
        if self.expect_dump and line.startswith("ERROR"):
            self.expect_dump = False
            put(("dump_error", line))

        m = LIVE_RE.search(line)
        if m:
            put(("live", tuple(None if v is None else float(v) for v in m.groups())))
            return
        m = RUN_RE.search(line)
        if m:
            run_id, secs, hz, gaps, slot = m.groups()
            self._runs.append(
                {"id": int(run_id), "secs": float(secs), "hz": int(hz), "gaps": int(gaps), "slot": int(slot)}
            )
        m = SLOTS_RE.search(line)
        if m:
            put(("runs", self._runs, int(m.group(1)), int(m.group(2))))
            self._runs = []
        m = SETTINGS_RE.match(line)
        if m:
            put(("board_settings", m.group(1), parse_meta(m.group(2))))
        fw = updates.parse_firmware_line(line)
        if fw:
            put(("board_firmware", fw))
        put(("text", line))


def parse_meta(line: str) -> dict:
    return dict(kv.split("=", 1) for kv in line.lstrip("#").split() if "=" in kv)


SECTION_RE = re.compile(r"#\s*\[(\w+)\]\s*$")


def parse_header(lines) -> tuple[dict, dict]:
    """Reads a run CSV's `#` header lines. Returns every key in one dict,
    and the keys of each `# [section]` by section name.

    Format 2 (one key per line) has `[config]`, the firmware settings the
    run was recorded with, `[run]`, facts about the recording, and `[data]`,
    after which the column names start the samples. Format 1 is a single
    `#` line of keys with no sections. Unknown keys and sections are kept
    but not used, so newer firmware can add more."""
    meta: dict = {}
    sections: dict[str, dict] = {}
    section = None
    for line in lines:
        m = SECTION_RE.match(line)
        if m:
            section = m.group(1)
            sections.setdefault(section, {})
            continue
        kv = parse_meta(line)
        meta.update(kv)
        if section is not None:
            sections[section].update(kv)
    return meta, sections


def recording_config(meta: dict, sections: dict) -> dict:
    """The firmware settings a run was recorded with: its `[config]`
    section, or for a format-1 file the settings its single line holds."""
    if "config" in sections:
        return dict(sections["config"])
    return {k: meta[k] for k in ("sample_rate_hz",) if k in meta}


def describe_config(config: dict) -> list[str]:
    """Readable fields for a run's recording settings, known ones first."""
    known = {"sample_rate_hz", "accel_range_g", "trigger_mode", "trigger_threshold_g", "trigger_hold_ms"}
    fields = []
    if "sample_rate_hz" in config:
        fields.append(f"recorded at {config['sample_rate_hz']} Hz")
    if "accel_range_g" in config:
        fields.append(f"±{config['accel_range_g']} g")
    if "trigger_mode" in config:
        text = f"trigger {config.get('trigger_threshold_g', '?')} g {config['trigger_mode']}"
        if "trigger_hold_ms" in config:
            text += f" for {config['trigger_hold_ms']} ms"
        fields.append(text)
    fields += [f"{k}={v}" for k, v in config.items() if k not in known]
    return fields


# ---------------------------------------------------------------------------
# Board settings: written as text to the `config` partition, read by the
# firmware at power-up (src/settings.rs). The limits here mirror the
# firmware's, which checks again and falls back to defaults on anything bad.

SAMPLE_RATES = (100, 125, 200, 250)
ACCEL_RANGES_G = (2, 4, 8, 16)
RUN_SAMPLES_LIMITS = (1_000, 12_000)
THRESHOLD_LIMITS_G = (0.05, 2.0)
HOLD_LIMITS_MS = (10, 1_000)
LED_LIMITS = (10, 255)
FORWARD_AXES = ("+x", "-x", "+y", "-y", "+z", "-z")
TRIGGER_MODES = ("horizontal", "forward")
SETTINGS_PARTITION = "config"
SETTINGS_MAX_BYTES = 4096

DEFAULT_SETTINGS = {
    "sample_rate_hz": 200,
    "accel_range_g": 8,
    "run_samples": 12_000,
    "pre_trigger_samples": 200,
    "trigger_mode": "horizontal",
    "trigger_threshold_g": 0.25,
    "trigger_hold_ms": 80,
    "forward_axis": "+x",
    "led_brightness": 100,
}


def check_settings(raw: dict) -> tuple[dict, dict[str, str]]:
    """Converts form or file values (strings are fine) and checks them as the
    firmware does. Returns the values that passed and a reason for each key
    that didn't."""
    values, errors = {}, {}

    def number(key, kind, lo, hi, why):
        try:
            v = kind(str(raw[key]).strip())
        except (KeyError, ValueError):
            errors[key] = "not a whole number" if kind is int else "not a number"
            return
        if not lo <= v <= hi:
            errors[key] = why
        else:
            values[key] = v

    def choice(key, kind, options, why):
        try:
            v = kind(str(raw[key]).strip())
        except (KeyError, ValueError):
            v = None
        if v in options:
            values[key] = v
        else:
            errors[key] = why

    choice("sample_rate_hz", int, SAMPLE_RATES, "must be 100, 125, 200 or 250")
    choice("accel_range_g", int, ACCEL_RANGES_G, "must be 2, 4, 8 or 16")
    number("run_samples", int, *RUN_SAMPLES_LIMITS, "must be 1000 to 12000")
    number("pre_trigger_samples", int, 0, RUN_SAMPLES_LIMITS[1] // 2, "must be 0 to 6000")
    choice("trigger_mode", str, TRIGGER_MODES, "must be horizontal or forward")
    number("trigger_threshold_g", float, *THRESHOLD_LIMITS_G, "must be 0.05 to 2.0")
    number("trigger_hold_ms", int, *HOLD_LIMITS_MS, "must be 10 to 1000")
    choice("forward_axis", str, FORWARD_AXES, "must be like +x or -z")
    number("led_brightness", int, *LED_LIMITS, "must be 10 to 255")
    # Values that depend on others.
    if "run_samples" in values and values.get("pre_trigger_samples", 0) > values["run_samples"] // 2:
        errors["pre_trigger_samples"] = "at most half the samples per run"
        values.pop("pre_trigger_samples", None)
    if "accel_range_g" in values and values.get("trigger_threshold_g", 0) > values["accel_range_g"] / 2:
        errors["trigger_threshold_g"] = "at most half the accelerometer range"
        values.pop("trigger_threshold_g", None)
    return values, errors


def settings_text(values: dict) -> str:
    """The settings file: what is written to the board as-is."""
    lines = ["# acc3l3rator settings: written to the board's `config` partition, read at power-up.",
             "# One key=value per line; # starts a comment. Anything missing or out of range",
             "# uses its default (see the README)."]
    lines += [f"{k}={values[k]:g}" if isinstance(values[k], float) else f"{k}={values[k]}"
              for k in DEFAULT_SETTINGS if k in values]
    return "\n".join(lines) + "\n"


def parse_settings_text(text: str) -> tuple[dict, list[str]]:
    """Reads a settings file. Returns its key=value pairs (as text) and a
    note for each line that isn't one or has an unknown key."""
    found, notes = {}, []
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        if "=" not in line:
            notes.append(f"ignored `{line}` (not key=value)")
            continue
        k, v = (x.strip() for x in line.split("=", 1))
        if k not in DEFAULT_SETTINGS:
            notes.append(f"ignored unknown setting `{k}`")
            continue
        found[k] = v
    return found, notes


def run_timing(values: dict) -> str:
    """How long a run lasts with these settings."""
    try:
        rate, n, pre = values["sample_rate_hz"], values["run_samples"], values["pre_trigger_samples"]
    except KeyError:
        return ""
    return (f"A run is {n / rate:.1f} s: {pre / rate:.1f} s before launch, {(n - pre) / rate:.1f} s after, "
            f"{n * 16 / 1000:.0f} KB on the board.")


def partition_offset(table: Path, name: str) -> int:
    """The flash offset of partition `name` in an ESP-IDF partition CSV."""
    for line in table.read_text(encoding="utf-8").splitlines():
        cols = [c.strip() for c in line.split("#", 1)[0].split(",")]
        if len(cols) >= 5 and cols[0] == name:
            return int(cols[3], 0)
    raise ValueError(f"{table.name} has no `{name}` partition")


# On Windows, a console program started from a windowed app opens a console window of its own.
NO_CONSOLE_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def find_tool(name: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    exe = name + (".exe" if os.name == "nt" else "")
    candidate = Path.home() / ".cargo" / "bin" / exe
    return str(candidate) if candidate.exists() else None


def find_espflash() -> str | None:
    """The espflash that ships with a packaged app, else the one installed."""
    bundled = ROOT / ("espflash.exe" if os.name == "nt" else "espflash")
    if FROZEN and bundled.is_file():
        return str(bundled)
    return find_tool("espflash")


def build_unavailable() -> str:
    """Why this machine can't build the firmware, or "" if it can.

    Building needs the firmware source and Rust installed through rustup:
    rustup reads rust-toolchain.toml and fetches the compiler and the
    ESP32-C3 target on first use. A packaged copy of the app (PyInstaller
    sets `sys.frozen`) has neither and flashes the firmware it came with."""
    if getattr(sys, "frozen", False):
        return "this copy of the app flashes the firmware it came with"
    if not (ROOT / "Cargo.toml").is_file() or not (ROOT / "src").is_dir():
        return "the firmware source isn't on this computer"
    missing = [t for t in ("cargo", "rustup") if not find_tool(t)]
    if missing:
        return f"Rust isn't installed ({' and '.join(missing)} not found; see rustup.rs)"
    return ""


def port_label(p) -> str:
    if p.vid == ESPRESSIF_VID:
        what = "ESP32 (Espressif)"
    else:
        what = p.product or p.description or "serial port"
    return f"{p.device}  ·  {what}"


# ---------------------------------------------------------------------------
# Runs on disk


@dataclass
class ForwardFit:
    """The car's forward direction, inferred from a run, in sensor axes."""

    vector: object  # unit vector (x, y, z), horizontal
    gravity: object  # the at-rest reading (g), pointing up
    fit: float  # share of horizontal acceleration along `vector`, 0..1
    accel: object  # acceleration along `vector` per sample (g), gravity removed
    smooth: object  # `accel` averaged over SMOOTH_S
    off_deg: float | None  # angle from the configured forward axis
    tilt_deg: float  # how far the sensor's z axis is from vertical
    rotation_dps: float  # typical rotation rate while fitting

    @property
    def doubt(self) -> str:
        """Why not to rely on this fit, or "" when it is sound."""
        if self.rotation_dps > MAX_ROTATION_DPS:
            # Gravity was measured before launch: once the sensor turns, part
            # of it shows up as false horizontal acceleration.
            return f"the sensor rotated during the launch ({self.rotation_dps:.0f}°/s); is it mounted firmly?"
        if self.fit < MIN_FIT:
            return "too much sideways motion during the launch."
        return ""

    @property
    def confident(self) -> bool:
        return not self.doubt

    def describe(self) -> str:
        fx, fy, fz = self.vector
        text = f"forward ~ {fx:+.2f} x {fy:+.2f} y {fz:+.2f} z"
        if self.off_deg is not None:
            text += f", {self.off_deg:.0f}° off the configured axis"
        return text + f", fit {self.fit:.0%}"


@dataclass
class Run:
    name: str
    path: Path
    meta: dict
    data: dict  # column name -> numpy array
    config: dict = field(default_factory=dict)  # firmware settings when recorded
    forward: ForwardFit | None = None
    forward_error: str = ""
    speed_source: str = ""  # which acceleration the speed estimate integrates
    t_pos: object = None  # t >= 0
    speed_mph: object = None
    dist_ft: object = None
    color: str = ""  # matplotlib colour ("C3"), the same in every chart while the run is loaded
    shown: bool = True  # plotted and shown on the Orientation tab


# Forward-axis inference.
REST_BEFORE_S = -0.05  # samples before this are "at rest" (launch is t = 0)
MOTION_G = 0.05  # horizontal acceleration below this is treated as noise
LAUNCH_WINDOW_S = 1.0  # the launch, which sets which way is forward
FIT_WINDOW_S = 4.0  # fit the axis here: a drag car goes straight, before any turn-off
SMOOTH_S = 0.1  # averaging window for the acceleration curve
MIN_FIT = 0.8  # below this the direction is too unclear to rely on
MAX_ROTATION_DPS = 15.0  # a rigidly mounted logger turns slower than this during a launch


def infer_forward(run: Run) -> ForwardFit:
    """Finds which way the car points, in the sensor's axes, from the run
    itself, so the board can be mounted askew.

    The at-rest reading before launch is gravity. With it removed, what is
    left is the car's own acceleration. In the first seconds after launch a
    drag car goes straight, so its horizontal part points along the car: the
    direction that carries most of it is the forward axis, and the launch
    says which way along it is forward. Later in the recording (turn-off,
    drive back) cornering would mislead the fit, so it is left out. Raises
    ValueError when the run can't tell.
    """
    d = run.data
    if not all(c in d for c in ("ax_g", "ay_g", "az_g")):
        raise ValueError("the run has no raw x/y/z acceleration")
    t = d["t_s"]
    acc = np.column_stack([d["ax_g"], d["ay_g"], d["az_g"]])

    rest = t < REST_BEFORE_S
    if rest.sum() >= 25:
        gravity = acc[rest].mean(axis=0)
    elif "bias_g" in run.meta:
        gravity = np.array([float(v) for v in run.meta["bias_g"].split(",")])
    else:
        raise ValueError("no at-rest data before launch to find gravity")
    up = gravity / np.linalg.norm(gravity)

    moving_accel = acc - gravity
    horizontal = moving_accel - np.outer(moving_accel @ up, up)
    in_fit = (t >= 0) & (t < FIT_WINDOW_S)
    moving = in_fit & (np.linalg.norm(horizontal, axis=1) > MOTION_G)
    if moving.sum() < 25:
        raise ValueError("too little motion after launch to find the forward axis")

    # The direction through the origin that carries most of the horizontal
    # acceleration: the top eigenvector of its second-moment matrix.
    h = horizontal[moving]
    eigvals, eigvecs = np.linalg.eigh(h.T @ h)
    forward = eigvecs[:, -1]
    fit = float(eigvals[-1] / max(eigvals[-1] + eigvals[-2], 1e-12))

    launch = (t >= 0) & (t < LAUNCH_WINDOW_S)
    if (horizontal[launch] @ forward).sum() < 0:
        forward = -forward

    along = moving_accel @ forward
    rate = float(run.meta.get("sample_rate_hz") or 1 / np.median(np.diff(t)))
    width = max(1, round(SMOOTH_S * rate))
    smooth = np.convolve(along, np.ones(width) / width, mode="same")

    off_deg = None
    configured = configured_forward(run.meta)
    if configured is not None:
        off_deg = float(np.degrees(np.arccos(np.clip(forward @ configured, -1, 1))))
    tilt_deg = float(np.degrees(np.arccos(min(1.0, abs(up[2])))))
    rotation_dps = 0.0
    if all(c in d for c in ("gx_dps", "gy_dps", "gz_dps")):
        gyro = np.column_stack([d["gx_dps"], d["gy_dps"], d["gz_dps"]])
        still = gyro[rest].mean(axis=0) if rest.sum() >= 25 else 0.0  # gyro offset
        rotation_dps = float(np.sqrt(np.mean(np.sum((gyro[in_fit] - still) ** 2, axis=1))))
    return ForwardFit(forward, gravity, fit, along, smooth, off_deg, tilt_deg, rotation_dps)


def load_run_csv(path: Path) -> Run:
    """Reads a run CSV: the `#` header (see `parse_header`), then the
    column names, then one row per sample."""
    header: list[str] = []
    cols: list[str] | None = None
    rows: list[list[float]] = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("==="):
                continue
            if line.startswith("#"):
                header.append(line)
                continue
            if cols is None:
                cols = line.split(",")
                continue
            parts = line.split(",")
            if len(parts) != len(cols):
                continue
            try:
                rows.append([float(v) for v in parts])
            except ValueError:
                continue
    if not cols or "t_s" not in cols or not rows:
        raise ValueError(f"{path.name} doesn't look like a run CSV from the logger.")
    meta, sections = parse_header(header)
    arr = np.array(rows)
    data = {c: arr[:, i] for i, c in enumerate(cols)}
    name = f"run {meta['run_id']}" if "run_id" in meta else path.stem
    return analyse(Run(name, path, meta, data, config=recording_config(meta, sections)))


def analyse(run: Run) -> Run:
    """Infers the forward axis and the speed estimate of a freshly read run."""
    try:
        run.forward = infer_forward(run)
    except ValueError as e:
        run.forward_error = str(e)
    derive_speed(run)
    return run


def derive_speed(run: Run) -> None:
    """Integrates forward acceleration from launch (t = 0) into speed and
    distance, along the inferred axis when it is clear, else the configured
    one. Small errors add up, so treat these as estimates."""
    if run.forward is not None and run.forward.confident:
        accel, run.speed_source = run.forward.accel, "inferred axis"
    elif "fwd_g" in run.data:
        accel, run.speed_source = run.data["fwd_g"], "configured axis"
    else:
        return
    t = run.data["t_s"]
    keep = t >= 0
    tt = t[keep]
    a = accel[keep] * G
    if len(tt) < 2:
        return
    dt = np.diff(tt)
    v = np.concatenate([[0.0], np.cumsum((a[1:] + a[:-1]) / 2 * dt)])
    x = np.concatenate([[0.0], np.cumsum((v[1:] + v[:-1]) / 2 * dt)])
    run.t_pos, run.speed_mph, run.dist_ft = tt, v * MPH_PER_MPS, x * FT_PER_M


def pack_fields(fields: list[str], width: int | None, first: str = "", sep: str = "   ",
                indent: int = 4) -> str:
    """Joins `fields` after `first`, starting a new line (indented by
    `indent`) rather than splitting a field when a line would pass `width`
    characters. A field too long for a line of its own wraps at spaces.
    With no width, everything goes on one line."""
    if width is None:
        return first + sep.join(fields)
    pad = " " * indent
    lines, line, fresh = [], first, True
    for field in fields:
        if not fresh and len(line) + len(sep) + len(field) <= width:
            line += sep + field
            continue
        if not fresh:
            lines.append(line)
            line = pad
        line += field
        fresh = False
        if len(line) > width:
            *done, line = textwrap.wrap(line, width, subsequent_indent=pad + "  ", break_long_words=False)
            lines.extend(done)
    lines.append(line)
    return "\n".join(lines)


def run_stats(run: Run, width: int | None = None) -> str:
    """The run's headline numbers and its forward-axis fit, wrapped to
    `width` characters if given."""
    d = run.data
    parts = []
    t_all = d["t_s"]
    if run.forward is not None and run.forward.confident:
        # Peaks of the averaged curve, as the inferred-forward chart marks them.
        after = np.flatnonzero(t_all >= 0)
        a = run.forward.smooth[after]
        i, j = after[np.argmax(a)], after[np.argmin(a)]
        parts.append(f"peak {run.forward.smooth[i]:+.2f} g at {t_all[i]:.2f} s")
        parts.append(f"peak braking {run.forward.smooth[j]:+.2f} g at {t_all[j]:.2f} s")
    elif "fwd_g" in d:
        i = int(np.argmax(d["fwd_g"]))
        parts.append(f"peak {d['fwd_g'][i]:+.2f} g at {t_all[i]:.2f} s")
    if run.speed_mph is not None:
        t, v, x = run.t_pos, run.speed_mph, run.dist_ft

        def first(mask, what):
            idx = np.flatnonzero(mask)
            return f"{what} {t[idx[0]]:.2f} s" if len(idx) else f"{what} -"

        parts.append(first(x >= 60, "60 ft"))
        parts.append(first(v >= 60, "0-60 mph"))
        eighth = np.flatnonzero(x >= 660)
        if len(eighth):
            k = eighth[0]
            parts.append(f"1/8 mile {t[k]:.2f} s @ {v[k]:.0f} mph")
        parts.append(f"top speed {v.max():.0f} mph ({run.speed_source})")
    parts += describe_config(run.config)
    gaps = run.meta.get("gaps")
    if gaps and gaps != "0":
        parts.append(f"WARNING: {gaps} missed-sample gaps")
    lines = [pack_fields(parts, width, first=f"{run.name}:  ", sep="   ·   ")]
    f = run.forward
    if f is not None:
        fields = f.describe().split(", ") + [f"sensor tilted {f.tilt_deg:.0f}° from level"]
        lines.append(pack_fields(fields, width, first="    ", sep=", "))
        if not f.confident:
            lines.append(pack_fields([f"not relied on: {f.doubt} Speed uses the configured axis."],
                                     width, first="    "))
    elif run.forward_error:
        lines.append(pack_fields([f"forward axis not inferred: {run.forward_error}"], width, first="    "))
    return "\n".join(lines)


def configured_forward(meta: dict):
    """The firmware's configured forward axis (`forward_axis=+x`) as a unit
    vector in sensor axes, or None."""
    axis = meta.get("forward_axis", "")
    if len(axis) != 2 or axis[0] not in "+-" or axis[1] not in "xyz":
        return None
    v = np.zeros(3)
    v["xyz".index(axis[1])] = -1.0 if axis[0] == "-" else 1.0
    return v


def heading_deg(vector) -> float:
    """Direction of `vector` in the sensor's x-y plane, in degrees from +x
    towards +y."""
    return float(np.degrees(np.arctan2(vector[1], vector[0])))


def elevation_deg(vector) -> float:
    """How far `vector` (a unit vector) leaves the sensor's x-y plane,
    towards +z: non-zero when the board is canted."""
    return float(np.degrees(np.arcsin(np.clip(vector[2], -1, 1))))


def orientation_summary(runs: list[Run], width: int | None = None) -> str:
    """One entry per run: where its inferred forward axis points in the
    sensor's axes, then how far apart the trusted runs are. Wrapped to
    `width` characters if given."""
    name_w = max((len(r.name) for r in runs), default=0)
    # Continuation lines line up under the first field, unless the names
    # take too much of the width.
    indent = name_w + 2 if width is None or name_w + 2 <= width // 3 else 4
    lines = []
    for r in runs:
        first = f"{r.name:<{name_w}}  "
        f = r.forward
        if f is None:
            lines.append(pack_fields([f"not inferred: {r.forward_error}"], width, first, indent=indent))
            continue
        fx, fy, fz = f.vector
        fields = [f"forward {fx:+.2f}x {fy:+.2f}y {fz:+.2f}z",  # round() first: no "-0°"
                  f"heading {round(heading_deg(f.vector)):+4d}° from +x",
                  f"elevation {round(elevation_deg(f.vector)):+3d}°", f"tilt {f.tilt_deg:2.0f}°"]
        if f.off_deg is not None:
            fields.append(f"{f.off_deg:3.0f}° off configured {r.meta.get('forward_axis')}")
        fields.append(f"fit {f.fit:.0%}")
        if not f.confident:
            fields.append(f"UNRELIABLE: {f.doubt}")
        lines.append(pack_fields(fields, width, first, indent=indent))
    trusted = [r for r in runs if r.forward is not None and r.forward.confident]
    if len(trusted) >= 2:
        worst, pair = -1.0, ("", "")
        for i, a in enumerate(trusted):
            for b in trusted[i + 1:]:
                ang = float(np.degrees(np.arccos(np.clip(a.forward.vector @ b.forward.vector, -1, 1))))
                if ang > worst:
                    worst, pair = ang, (a.name, b.name)
        lines.append(pack_fields([f"Trusted runs agree within {worst:.0f}° (widest: {pair[0]} vs {pair[1]}).",
                                  "Runs from the same mounting should agree within a few degrees."],
                                 width, sep=" ", indent=0))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Demo runs: synthetic passes, to try the plots without a board


def mounting(yaw_deg: float, pitch_deg: float, roll_deg: float):
    """Sensor axes expressed in car axes (car: x forward, y left, z up). A
    car-axes vector v reads as `v @ mounting(...)` on the sensor."""
    y, p, r = np.radians([yaw_deg, pitch_deg, roll_deg])
    rz = np.array([[np.cos(y), -np.sin(y), 0], [np.sin(y), np.cos(y), 0], [0, 0, 1]])
    ry = np.array([[np.cos(p), 0, np.sin(p)], [0, 1, 0], [-np.sin(p), 0, np.cos(p)]])
    rx = np.array([[1, 0, 0], [0, np.cos(r), -np.sin(r)], [0, np.sin(r), np.cos(r)]])
    return rz @ ry @ rx


# name, (yaw, pitch, roll) of the board in the car, launch g, loose mount
DEMO_RUNS = [
    ("demo 1 · square", (0, 0, 0), 1.00, False),
    ("demo 2 · askew", (28, 4, -6), 1.05, False),
    ("demo 3 · backwards", (172, -3, 5), 0.95, False),
    ("demo 4 · loose", (-15, 2, 0), 0.90, True),
    ("demo 5 · canted", (20, 50, 0), 1.00, False),
]
DEMO_RATE = 200  # as the firmware records


def demo_pass(t, launch_g: float):
    """Forward and sideways acceleration (g) of a pass: launch, three gear
    changes, lift at the stripe, braking, then a slow turn-off and a stop."""
    a = np.where(t >= 0, launch_g * (1 - np.exp(-t / 0.12)) * np.exp(-t / 9.0), 0.0)
    for shift in (1.6, 3.4, 5.9):
        a = np.where((t > shift) & (t < shift + 0.25), 0.2 * a, a)
    a = np.where(t > 11.0, -0.12, a)  # off the throttle: drag and engine braking
    a = np.where((t > 12.5) & (t < 19.0), -0.6, a)  # brakes
    a = np.where(t >= 19.0, -0.15, a)  # rolling to the turn-off
    v = np.cumsum(a) / DEMO_RATE
    stopped = (t > 12) & (v <= 0)
    if stopped.any():
        a = np.where(t >= t[np.argmax(stopped)], 0.0, a)
    turn = (t > 20) & (t < 26)
    side = np.where(turn, 0.35 * np.sin(np.pi * (t - 20) / 6), 0.0)
    return a, side, turn


def demo_run(name: str, angles, launch_g: float, loose: bool, seed: int) -> Run:
    """A synthetic run in the logger's format: the board mounted at `angles`
    (yaw, pitch, roll) in the car, configured with +x as forward."""
    rng = np.random.default_rng(seed)
    t = np.arange(-DEMO_RATE, 59 * DEMO_RATE) / DEMO_RATE
    fwd, side, turn = demo_pass(t, launch_g)
    moving = (t >= 0) & (np.abs(fwd) + np.abs(side) > 0)
    rot = mounting(*angles)

    car_rate = np.zeros((len(t), 3))  # rotation rate in car axes (°/s)
    car_rate[:, 2] = np.where(turn, 25 * np.sin(np.pi * (t - 20) / 6), 0.0)
    car = np.column_stack([fwd, side, np.ones_like(t)])  # specific force: +1 g up
    if loose:
        # The board rocks in pitch on its mount, so gravity leaks into x.
        wobble = np.where(moving, np.radians(3) * np.sin(2 * np.pi * 3 * t), 0.0)
        car[:, 0] += np.sin(wobble)
        car_rate[:, 1] += np.degrees(np.gradient(wobble, t))

    noise = np.where(moving, 0.03, 0.01)[:, None]  # the engine shakes the board
    accel = car @ rot + rng.normal(0, 1, (len(t), 3)) * noise
    gyro = car_rate @ rot + rng.normal(0, 0.8, (len(t), 3)) + rng.normal(0, 1.0, 3)
    rest = accel[t < 0].mean(axis=0)  # what the firmware's zeroing measures
    data = {
        "t_s": t,
        "ax_g": accel[:, 0], "ay_g": accel[:, 1], "az_g": accel[:, 2],
        "gx_dps": gyro[:, 0], "gy_dps": gyro[:, 1], "gz_dps": gyro[:, 2],
        "fwd_g": accel[:, 0] - rest[0],  # as the firmware writes it: +x, zeroed
    }
    meta = {
        "run_id": str(seed), "sample_rate_hz": str(DEMO_RATE), "samples": str(len(t)),
        "trigger_index": str(DEMO_RATE), "forward_axis": "+x", "gaps": "0",
        "bias_g": ",".join(f"{v:.4f}" for v in rest), "demo": "1",
    }
    config = {"sample_rate_hz": str(DEMO_RATE)}
    return analyse(Run(name, Path(f"<{name}>"), meta, data, config=config))


def demo_runs() -> list[Run]:
    runs = [demo_run(name, angles, g, loose, seed=i + 1) for i, (name, angles, g, loose) in enumerate(DEMO_RUNS)]
    for i, run in enumerate(runs):
        run.color = f"C{i}"
    return runs


def unique_path(folder: Path, stem: str, content: str) -> Path:
    """`stem.csv` in folder, or the same file if it already holds this
    content, or `stem_2.csv`, `stem_3.csv`... so nothing is overwritten."""
    n = 1
    while True:
        path = folder / (f"{stem}.csv" if n == 1 else f"{stem}_{n}.csv")
        if not path.exists():
            return path
        try:
            if path.read_text(encoding="utf-8", errors="replace") == content:
                return path
        except OSError:
            pass
        n += 1


def draw_orientation(fig, runs: list[Run]) -> None:
    """Each run's inferred forward axis against the sensor's x, y and z: in
    3D, and seen from above the board, in each run's colour."""
    fig.clear()
    fitted = [(r.color or f"C{i}", r) for i, r in enumerate(runs) if r.forward is not None]
    if not fitted:
        ax = fig.add_subplot()
        ax.set_axis_off()
        ax.text(0.5, 0.5, "Download a run, open a CSV, or press Demo runs to see how the board sat."
                if not runs else "None of the loaded runs has an inferred forward axis.",
                ha="center", va="center", color="#888888")
        return
    configured = {}
    for r in runs:
        v = configured_forward(r.meta)
        if v is not None:
            configured[r.meta["forward_axis"]] = v
    gs = fig.add_gridspec(1, 2, width_ratios=(1.2, 1))
    _draw_orientation_3d(fig.add_subplot(gs[0], projection="3d"), fitted, configured)
    _draw_orientation_top(fig.add_subplot(gs[1]), fitted, configured)


def _draw_orientation_3d(ax, fitted, configured) -> None:
    # The board, flat in its own x-y plane, so which way up it sat reads at a glance.
    board = [[(-0.55, -0.4, 0), (0.55, -0.4, 0), (0.55, 0.4, 0), (-0.55, 0.4, 0)]]
    ax.add_collection3d(Poly3DCollection(board, facecolor="#2e7d32", alpha=0.10, edgecolor="#2e7d32", lw=0.8))
    for i, name in enumerate("xyz"):
        e = np.zeros(3)
        e[i] = 1.0
        ax.plot(*np.column_stack([-e, e]), color="#cccccc", lw=0.8)
        ax.quiver(0, 0, 0, *(1.1 * e), color="#444444", lw=1, arrow_length_ratio=0.08)
        ax.text(*(1.25 * e), f"+{name}", color="#444444", fontsize=10, ha="center", va="center")
    for color, r in fitted:
        f = r.forward
        ax.quiver(0, 0, 0, *f.vector, color=color, lw=2.4,
                  linestyles="solid" if f.confident else "dashed", arrow_length_ratio=0.12)
        up = f.gravity / np.linalg.norm(f.gravity)
        ax.quiver(0, 0, 0, *(0.7 * up), color=color, lw=1.2, linestyles="dotted", arrow_length_ratio=0.15)
    for v in configured.values():  # last, so it shows over a run pointing the same way
        ax.quiver(0, 0, 0, *v, color="#555555", lw=1.2, linestyles="dashed", arrow_length_ratio=0.1)
    lim = 1.2
    ax.set(xlim=(-lim, lim), ylim=(-lim, lim), zlim=(-lim, lim))
    ax.set_box_aspect((1, 1, 1), zoom=1.4)
    ax.set_axis_off()
    ax.view_init(elev=22, azim=-58)
    ax.set_title("Sensor axes in 3D", fontsize=10)
    ax.text2D(0.0, 0.0, "thick: forward    dotted: up (gravity before launch)    grey dashed: configured forward",
              transform=ax.transAxes, fontsize=8, color="#666666")


def _draw_orientation_top(ax, fitted, configured) -> None:
    ring = np.linspace(0, 2 * np.pi, 181)
    ax.plot(np.cos(ring), np.sin(ring), color="#dddddd", lw=0.8)
    for deg in range(0, 360, 30):
        a = np.radians(deg)
        ax.plot([0.94 * np.cos(a), np.cos(a)], [0.94 * np.sin(a), np.sin(a)], color="#bbbbbb", lw=0.8)
    ax.plot([-1, 1], [0, 0], color="#dddddd", lw=0.6)
    ax.plot([0, 0], [-1, 1], color="#dddddd", lw=0.6)
    for x, y, text in ((1.14, 0, "+x"), (0, 1.12, "+y"), (-1.14, 0, "-x"), (0, -1.12, "-y")):
        ax.text(x, y, text, ha="center", va="center", fontsize=10, color="#444444")

    def arrow(v, color, ls, lw):
        if np.hypot(v[0], v[1]) > 0.03:  # pointing along z: nothing to draw in this plane
            ax.annotate("", xy=(v[0], v[1]), xytext=(0, 0), arrowprops=dict(
                arrowstyle="-|>", color=color, lw=lw, ls=ls, shrinkA=0, shrinkB=0, mutation_scale=14))

    for color, r in fitted:
        f = r.forward
        ls = "-" if f.confident else "--"
        arrow(f.vector, color, ls, 2.2)
        label = f"{r.name}: {round(heading_deg(f.vector)):+d}°"
        elev = elevation_deg(f.vector)
        if abs(elev) >= 10:  # canted: the arrow here is shortened, the 3D view shows it whole
            label += f", {elev:+.0f}° out of plane"
        if not f.confident:
            label += ", unreliable"
        ax.plot([], [], color=color, ls=ls, lw=2.2, label=label)
    for name, v in configured.items():  # last, so it shows over a run pointing the same way
        arrow(v, "#555555", "--", 1.2)
        ax.plot([], [], color="#555555", ls="--", lw=1.2, label=f"configured forward ({name})")
    ax.set_aspect("equal")
    ax.set(xlim=(-1.3, 1.3), ylim=(-1.3, 1.3))
    ax.set_axis_off()
    ax.set_title("Seen from the +z side (heading from +x)", fontsize=10)
    ax.legend(fontsize=8, loc="upper left", bbox_to_anchor=(1.0, 1.0), frameon=False)


# ---------------------------------------------------------------------------
# The window


class App(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title(f"acc3l3rator {APP_VERSION}".strip())
        self.geometry("1180x760")
        self.minsize(900, 600)

        self.events: queue.Queue = queue.Queue()
        self.link: Link | None = None
        self.link_serial: str | None = None
        self.port_map: dict = {}
        self.live_on = False
        self.live = deque(maxlen=LIVE_SECONDS * 10)
        self.live_dirty = False
        self.trigger_g = 0.25
        self.trigger_mode: str | None = None  # "horizontal" or "forward", once the board says
        self.pending_dump: dict | None = None
        self.downloaded: dict[int, Path] = {}
        self.runs: list[Run] = []
        self.flash_proc: subprocess.Popen | None = None
        self.flashing = False  # from the first espflash (or cargo) step to the last
        self.last_sent = ""
        self.link_widgets: list[ttk.Widget] = []
        self.board_state = "not connected"  # the board's real state, shown unless in demo mode
        self.pre_demo_runs: list[Run] = []  # the runs loaded before demo mode, given back after
        self.run_pickers: list[ttk.Frame] = []  # one per tab, each with a checkbox per run
        self.run_vars: list[tk.BooleanVar] = []
        # Releases and updates (tools/updates.py).
        self.board_fw: updates.BoardFirmware | None = None  # what the connected board runs
        self.expect_fw: str | None = None  # the version just flashed, to confirm after reconnecting
        self.releases: list[updates.Release] = []
        self.releases_checked = False  # this session
        self.checking_releases = False
        self.app_update: updates.Release | None = None
        self.fw_job = False  # downloading firmware or an installer
        self.backup: dict | None = None  # downloading every run on the board, maybe before flashing

        self._style()
        self._build_topbar()
        self._build_update_bar()
        self.nb = ttk.Notebook(self)
        self.nb.pack(fill="both", expand=True, padx=10, pady=(0, 6))
        self._build_monitor()
        self._build_runs()
        self._build_plot()
        self._build_orientation()
        self._build_flash()
        self.status_var = tk.StringVar(value="Pick the board's port and press Connect.")
        ttk.Label(self, textvariable=self.status_var, style="Hint.TLabel").pack(
            fill="x", padx=12, pady=(0, 8)
        )

        self.refresh_ports(auto=True)
        self._set_connected(False)
        self.protocol("WM_DELETE_WINDOW", self._quit)
        self.nb.bind("<<NotebookTabChanged>>", self._tab_changed)
        self.after(50, self._poll)
        self.after(2000, self._startup_check)

    # -- look -----------------------------------------------------------------

    def _style(self) -> None:
        style = ttk.Style(self)
        if sys.platform.startswith("linux") and "clam" in style.theme_names():
            style.theme_use("clam")
        base = tkfont.nametofont("TkDefaultFont")
        self.font_big = base.copy()
        self.font_big.configure(size=30, weight="bold")
        self.font_mid = base.copy()
        self.font_mid.configure(size=12)
        self.font_state = base.copy()
        self.font_state.configure(size=11, weight="bold")
        self.font_mono = tkfont.nametofont("TkFixedFont").copy()
        style.configure("Hint.TLabel", foreground="#666666")
        style.configure("State.TLabel", font=self.font_state, padding=(10, 3))
        style.configure("Danger.TButton", foreground="#b00020")
        # Demo Mode is a toggle: a plain button when off, filled when on.
        style.configure("DemoOn.TButton", background=DEMO_COLOR, foreground="white",
                        lightcolor=DEMO_COLOR, darkcolor=DEMO_COLOR, bordercolor=DEMO_COLOR)
        style.map("DemoOn.TButton", background=[("pressed", "#4a148c"), ("active", "#7b1fa2")],
                  foreground=[("disabled", "#dddddd")])

    # -- top bar --------------------------------------------------------------

    def _build_topbar(self) -> None:
        bar = ttk.Frame(self, padding=(10, 10, 10, 8))
        bar.pack(fill="x")
        self.topbar = bar
        ttk.Label(bar, text="Port").pack(side="left")
        self.port_var = tk.StringVar()
        self.port_box = ttk.Combobox(bar, textvariable=self.port_var, state="readonly", width=42)
        self.port_box.pack(side="left", padx=(6, 4))
        ttk.Button(bar, text="Rescan", command=self.refresh_ports).pack(side="left")
        self.connect_btn = ttk.Button(bar, text="Connect", width=11, command=self.toggle_connect)
        self.connect_btn.pack(side="left", padx=(8, 4))
        b = ttk.Button(bar, text="Restart board (re-arm)", command=self.restart_board)
        b.pack(side="left", padx=4)
        self.link_widgets.append(b)
        ttk.Separator(bar, orient="vertical").pack(side="left", fill="y", padx=8)
        self.demo_on = False
        self.demo_btn = ttk.Button(bar, text="Demo Mode", command=self.toggle_demo)
        self.demo_btn.pack(side="left")

        self.state_var = tk.StringVar(value="not connected")
        self.state_label = ttk.Label(bar, textvariable=self.state_var, style="State.TLabel")
        self.state_label.pack(side="right")
        ttk.Label(bar, text="Board:").pack(side="right")

    def refresh_ports(self, auto: bool = False, prefer_serial: str | None = None) -> None:
        ports = sorted(list_ports.comports(), key=lambda p: (p.vid != ESPRESSIF_VID, p.device))
        self.port_map = {port_label(p): p for p in ports}
        self.port_box["values"] = list(self.port_map)
        current = self.port_var.get()
        pick = None
        if prefer_serial:
            pick = next((k for k, p in self.port_map.items() if p.serial_number == prefer_serial), None)
        if pick is None and (auto or current not in self.port_map):
            # Only pick a port on our own if it is an ESP32: never guess.
            pick = next((k for k, p in self.port_map.items() if p.vid == ESPRESSIF_VID), "")
        if pick is not None:
            self.port_var.set(pick)

    def selected_port(self):
        return self.port_map.get(self.port_var.get())

    # -- connection -----------------------------------------------------------

    def toggle_connect(self) -> None:
        if self.link:
            self.disconnect()
        else:
            self.connect()

    def connect(self) -> bool:
        p = self.selected_port()
        if p is None:
            messagebox.showwarning("No port", "No board found. Plug it in (with a data cable) and press Rescan.")
            return False
        try:
            self.link = Link(p.device, self.events)
        except (serial.SerialException, OSError) as e:
            messagebox.showerror("Can't open the port", f"{p.device}: {e}\n\nIs another program using it?")
            return False
        self.link_serial = p.serial_number
        self.board_fw = None
        self.board_fw_var.set("On the board: waiting for it to say...")
        self.after(3000, self._ask_firmware)
        self.live_on = False
        self.live.clear()
        self._set_connected(True)
        self.console_note(f"Connected to {p.device}. The board restarts when the port opens.")
        self.status(f"Connected to {p.device}.")
        return True

    def disconnect(self, note: str = "Disconnected.") -> None:
        if self.link:
            self.link.close()
            self.link = None
        self.live_on = False
        self.pending_dump = None
        if self.backup:
            self._backup_failed("the board disconnected")
        self._set_connected(False)
        self.console_note(note)
        self.status(note)

    def _set_connected(self, on: bool) -> None:
        self.connect_btn.configure(text="Disconnect" if on else "Connect")
        for w in self.link_widgets:
            w.state(["!disabled"] if on else ["disabled"])
        self.port_box.state(["disabled"] if on else ["!disabled", "readonly"])
        self.live_btn.configure(text="Stop live readout" if self.live_on else "Start live readout")
        if not on:
            self.set_state("not connected")
        else:
            self.set_state("connecting...")

    def send(self, cmd: str) -> None:
        if not self.link:
            return
        self.last_sent = cmd
        try:
            self.link.send(cmd)
        except (serial.SerialException, OSError) as e:
            self.disconnect(f"Lost the board: {e}")

    def restart_board(self) -> None:
        if self.link:
            self.link.restart_board()
            self.live_on = False
            self.live_btn.configure(text="Start live readout")
            self.console_note("Restarting the board: it zeroes, then arms for a new run.")

    def set_state(self, text: str) -> None:
        self.board_state = text
        self._show_state()

    def _show_state(self) -> None:
        """Shows the board's state, or DEMO over it while in demo mode."""
        if self.demo_on:
            self.state_var.set(DEMO_STATE)
            self.state_label.configure(foreground=DEMO_COLOR)
            return
        text = self.board_state
        self.state_var.set(text)
        color = next((c for k, c in STATE_COLORS.items() if text.startswith(k)), None)
        if color is None:
            bad = any(w in text for w in ("fail", "not saved", "not responding", "Crashed"))
            color = "#b00020" if bad else "#555555"
        self.state_label.configure(foreground=color)

    def track_state(self, line: str) -> None:
        m = STATUS_RE.match(line)
        if m:
            self.set_state(STATUS_NAMES.get(m.group(1), m.group(1)))
        else:
            for prefix, label in STATE_LINES:
                if line.startswith(prefix):
                    self.set_state(label)
                    break
        m = TRIGGER_RE.search(line)
        if m:
            self.trigger_g = float(m.group(1))
            self.trigger_mode = m.group(2) or "forward"
        if line.startswith("Live readout"):
            self.live_on = line.rstrip(".").endswith("on")
            self.live_btn.configure(text="Stop live readout" if self.live_on else "Start live readout")

    # -- Monitor tab ----------------------------------------------------------

    def _build_monitor(self) -> None:
        tab = ttk.Frame(self.nb, padding=8)
        self.nb.add(tab, text="Monitor")
        tab.columnconfigure(0, weight=3)
        tab.columnconfigure(1, weight=2)
        tab.rowconfigure(0, weight=1)

        left = ttk.Frame(tab)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        left.rowconfigure(1, weight=1)
        left.columnconfigure(0, weight=1)

        quick = ttk.Frame(left)
        quick.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        for text, cmd in (("Status", "status"), ("List runs", "list"), ("Help", "help")):
            b = ttk.Button(quick, text=text, command=lambda c=cmd: self.send(c))
            b.pack(side="left", padx=(0, 4))
            self.link_widgets.append(b)
        self.live_btn = ttk.Button(quick, text="Start live readout", command=lambda: self.send("live"))
        self.live_btn.pack(side="left", padx=(0, 4))
        self.link_widgets.append(self.live_btn)
        ttk.Button(quick, text="Clear", command=self.clear_console).pack(side="right")

        self.console = scrolledtext.ScrolledText(
            left, font=self.font_mono, wrap="word", state="disabled", height=10, relief="flat",
            background="#fbfbfa", borderwidth=1,
        )
        self.console.grid(row=1, column=0, sticky="nsew")
        self.console.tag_configure("error", foreground="#b00020")
        self.console.tag_configure("warn", foreground="#a15c00")
        self.console.tag_configure("cmd", foreground="#1565c0")
        self.console.tag_configure("note", foreground="#888888", font=self.font_mono)

        entry_row = ttk.Frame(left)
        entry_row.grid(row=2, column=0, sticky="ew", pady=(6, 0))
        entry_row.columnconfigure(0, weight=1)
        self.cmd_var = tk.StringVar()
        entry = ttk.Entry(entry_row, textvariable=self.cmd_var, font=self.font_mono)
        entry.grid(row=0, column=0, sticky="ew")
        entry.bind("<Return>", lambda _e: self._send_typed())
        b = ttk.Button(entry_row, text="Send", command=self._send_typed)
        b.grid(row=0, column=1, padx=(4, 0))
        self.link_widgets += [entry, b]

        right = ttk.LabelFrame(tab, text="Live sensor", padding=10)
        right.grid(row=0, column=1, sticky="nsew")
        right.columnconfigure(0, weight=1)
        right.rowconfigure(3, weight=1)
        self.fwd_var = tk.StringVar(value="- g")
        self.big_label_var = tk.StringVar(value="forward")
        ttk.Label(right, textvariable=self.big_label_var).grid(row=0, column=0, sticky="w")
        ttk.Label(right, textvariable=self.fwd_var, font=self.font_big).grid(row=1, column=0, sticky="w")
        self.axes_var = tk.StringVar(value="accel  x -   y -   z -  g\ngyro   x -   y -   z -  °/s\n")
        ttk.Label(right, textvariable=self.axes_var, font=self.font_mono).grid(
            row=2, column=0, sticky="w", pady=(4, 8)
        )
        if HAVE_MPL:
            self.live_fig = Figure(figsize=(4, 3), dpi=100, layout="constrained")
            self.live_ax = self.live_fig.add_subplot()
            self.live_canvas = FigureCanvasTkAgg(self.live_fig, master=right)
            self.live_canvas.get_tk_widget().grid(row=3, column=0, sticky="nsew")
            self._draw_live()
        else:
            ttk.Label(right, text="Install matplotlib for the live chart.", style="Hint.TLabel").grid(
                row=3, column=0
            )

    def _send_typed(self) -> None:
        cmd = self.cmd_var.get().strip()
        if not cmd:
            return
        if cmd.startswith("erase") and cmd != "erase" and not self._confirm_erase():
            return
        if cmd.startswith("dump"):
            # Route through the downloader so 10 000 lines don't flood the console.
            arg = cmd[4:].strip()
            self.download(int(arg) if arg.isdigit() else None, plot=False)
        else:
            self.send(cmd)
        self.cmd_var.set("")

    def console_write(self, line: str, tag: str | None = None) -> None:
        c = self.console
        at_end = c.yview()[1] > 0.98
        c.configure(state="normal")
        c.insert("end", printable(line) + "\n", tag or ())
        lines = int(c.index("end-1c").split(".")[0])
        if lines > 4000:
            c.delete("1.0", f"{lines - 3000}.0")
        c.configure(state="disabled")
        if at_end:
            c.see("end")

    def console_note(self, text: str) -> None:
        self.console_write(f"» {text}", "note")

    def clear_console(self) -> None:
        self.console.configure(state="normal")
        self.console.delete("1.0", "end")
        self.console.configure(state="disabled")

    def _draw_live(self) -> None:
        ax = self.live_ax
        ax.clear()
        # Forward and the horizontal push only: one of them triggers a run,
        # and the raw axes (z sits at 1 g) would stretch the scale flat.
        limit = max(0.5, self.trigger_g * 2)
        horizontal = self.trigger_is_horizontal
        if self.live:
            t0 = self.live[-1][0]
            t = [s[0] - t0 for s in self.live]
            fwd = [s[1] for s in self.live]
            ax.plot(t, fwd, color="#1565c0", lw=1.4 if not horizontal else 0.9, label="forward")
            limit = max(limit, max(abs(v) for v in fwd) * 1.15)
            pts = [(ti, s[5]) for ti, s in zip(t, self.live) if s[5] is not None]
            if pts:
                ax.plot(*zip(*pts), color="#e65100", lw=1.4 if horizontal else 0.9, label="horizontal push")
                limit = max(limit, max(v for _t, v in pts) * 1.15)
        ax.axhline(self.trigger_g, color="#2e7d32", ls="--", lw=0.8,
                   label=f"launch trigger ({'horizontal push' if horizontal else 'forward'})")
        ax.axhline(0, color="#999999", lw=0.5)
        ax.set_xlim(-LIVE_SECONDS, 0)
        ax.set_ylim(-limit, limit)
        ax.set_xlabel("seconds ago", fontsize=8)
        ax.set_ylabel("g", fontsize=8)
        ax.tick_params(labelsize=8)
        ax.grid(alpha=0.25)
        if self.live:
            ax.legend(fontsize=7, loc="upper left")
        else:
            ax.text(-LIVE_SECONDS / 2, limit / 2, "Start live readout to see the sensor",
                    ha="center", va="center", color="#888888", fontsize=9)
        self.live_canvas.draw_idle()

    @property
    def trigger_is_horizontal(self) -> bool:
        """Whether the board triggers on the horizontal push: it says so, or
        it reports that push without saying (the newer firmware's default)."""
        if self.trigger_mode is not None:
            return self.trigger_mode == "horizontal"
        return any(s[5] is not None for s in self.live)

    def on_live(self, v: tuple) -> None:
        fwd, ax_, ay, az, gx, gy, gz, horiz = v
        self.live.append((time.monotonic(), fwd, ax_, ay, az, horiz))
        big = horiz if horiz is not None and self.trigger_is_horizontal else None
        self.big_label_var.set("horizontal push (trigger)" if big is not None else "forward")
        self.fwd_var.set(f"{big:.3f} g" if big is not None else f"{fwd:+.3f} g")
        third = f"fwd    {fwd:+.3f} g" + (f"   horizontal {horiz:.3f} g" if horiz is not None else "")
        self.axes_var.set(
            f"accel  x {ax_:+.3f}  y {ay:+.3f}  z {az:+.3f}  g\n"
            f"gyro   x {gx:+6.1f}  y {gy:+6.1f}  z {gz:+6.1f}  °/s\n" + third
        )
        self.live_dirty = True
        if not self.live_on:
            self.live_on = True
            self.live_btn.configure(text="Stop live readout")

    # -- Runs tab -------------------------------------------------------------

    def _build_runs(self) -> None:
        tab = ttk.Frame(self.nb, padding=8)
        self.nb.add(tab, text="Runs")
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(1, weight=1)

        top = ttk.Frame(tab)
        top.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        for text, fn in (
            ("Refresh list", lambda: self.send("list")),
            ("Download", lambda: self.download_selected(plot=False)),
            ("Download && plot", lambda: self.download_selected(plot=True)),
            ("Download all", self.download_all),
        ):
            b = ttk.Button(top, text=text.replace("&&", "&"), command=fn)
            b.pack(side="left", padx=(0, 4))
            self.link_widgets.append(b)
        b = ttk.Button(top, text="Erase all runs...", style="Danger.TButton", command=self.erase_all)
        b.pack(side="right")
        self.link_widgets.append(b)
        self.slots_var = tk.StringVar(value="")
        ttk.Label(top, textvariable=self.slots_var, style="Hint.TLabel").pack(side="right", padx=12)

        cols = ("run", "length", "rate", "gaps", "slot", "file")
        self.tree = ttk.Treeview(tab, columns=cols, show="headings", selectmode="browse")
        for c, text, w, anchor in (
            ("run", "Run", 60, "center"),
            ("length", "Length after launch", 150, "center"),
            ("rate", "Rate", 80, "center"),
            ("gaps", "Missed samples", 110, "center"),
            ("slot", "Slot", 60, "center"),
            ("file", "Saved to", 420, "w"),
        ):
            self.tree.heading(c, text=text)
            self.tree.column(c, width=w, anchor=anchor, stretch=(c == "file"))
        self.tree.grid(row=1, column=0, sticky="nsew")
        self.tree.bind("<Double-1>", lambda _e: self.download_selected(plot=True))

        bottom = ttk.Frame(tab)
        bottom.grid(row=2, column=0, sticky="ew", pady=(8, 0))
        bottom.columnconfigure(1, weight=1)
        ttk.Label(bottom, text="Save CSVs to").grid(row=0, column=0, sticky="w")
        self.runs_dir_var = tk.StringVar(value=str(RUNS_DIR))
        ttk.Entry(bottom, textvariable=self.runs_dir_var).grid(row=0, column=1, sticky="ew", padx=6)
        ttk.Button(bottom, text="Browse...", command=self._pick_runs_dir).grid(row=0, column=2)
        self.dl_progress = ttk.Progressbar(bottom, mode="determinate", maximum=1)
        self.dl_progress.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(8, 0))
        ttk.Label(
            bottom,
            text="Double-click a run to download and plot it. Each power-up records one run: "
            "use Restart board to arm for the next.",
            style="Hint.TLabel",
        ).grid(row=2, column=0, columnspan=3, sticky="w", pady=(6, 0))

    def _pick_runs_dir(self) -> None:
        d = filedialog.askdirectory(initialdir=existing_dir(Path(self.runs_dir_var.get() or RUNS_DIR)))
        if d:
            self.runs_dir_var.set(d)

    def on_runs(self, runs: list[dict], used: int, total: int) -> None:
        self.tree.delete(*self.tree.get_children())
        for r in sorted(runs, key=lambda r: -r["id"]):
            saved = self.downloaded.get(r["id"])
            self.tree.insert(
                "", "end", iid=str(r["id"]),
                values=(r["id"], f"{r['secs']:.1f} s", f"{r['hz']} Hz", r["gaps"], r["slot"],
                        str(saved) if saved else ""),
            )
        self.slots_var.set(f"{used} of {total} slots used")
        if runs:
            self.tree.selection_set(self.tree.get_children()[0])
        b = self.backup
        if b and b["queue"] is None:
            b["queue"] = sorted(r["id"] for r in runs if r["id"] not in self.downloaded)
            self._backup_next()

    def download_selected(self, plot: bool) -> None:
        sel = self.tree.selection()
        if not sel:
            if not self.tree.get_children():
                self.status("No runs on the board yet. Refresh the list after a run.")
                return
            sel = (self.tree.get_children()[0],)
        self.download(int(sel[0]), plot)

    def download(self, run_id: int | None, plot: bool) -> None:
        if not self.link:
            return
        if self.pending_dump:
            self.status("A download is already running.")
            return
        self.pending_dump = {"run_id": run_id, "plot": plot, "started": time.monotonic()}
        self.link.expect_dump = True
        self.dl_progress.configure(value=0)
        self.status(f"Downloading {'run ' + str(run_id) if run_id is not None else 'newest run'}...")
        self.send(f"dump {run_id}" if run_id is not None else "dump")
        self.after(6000, self._check_dump_started)

    def _check_dump_started(self) -> None:
        p = self.pending_dump
        if p and not p.get("begun") and time.monotonic() - p["started"] >= 5.5:
            self.pending_dump = None
            if self.link:
                self.link.expect_dump = False
            self.status("The board didn't answer the download. Is it still connected?")
            if self.backup:
                self._backup_failed("the board didn't answer a download")

    def on_dump_done(self, run_id: int, lines: list[str], end_line: str) -> None:
        p = self.pending_dump or {"plot": False}
        self.pending_dump = None
        self.dl_progress.configure(value=1)
        content = "\n".join(lines) + "\n"
        folder = Path(self.runs_dir_var.get()).expanduser()
        try:
            folder.mkdir(parents=True, exist_ok=True)
            path = unique_path(folder, f"run_{run_id}", content)
            path.write_text(content, encoding="utf-8")
        except OSError as e:
            messagebox.showerror("Couldn't save the run", str(e))
            if self.backup:
                self._backup_failed(f"run {run_id} couldn't be saved")
            return
        self.downloaded[run_id] = path
        if self.tree.exists(str(run_id)):
            self.tree.set(str(run_id), "file", str(path))
        samples = sum(1 for ln in lines if ln and ln[0] in "-0123456789")
        ok = "checksum=ok" in end_line
        msg = f"Run {run_id}: {samples} samples saved to {path}."
        if not ok:
            msg += f"  WARNING: {end_line.split(' ', 3)[-1]}: the data may be damaged."
            self.console_write(f"WARNING: run {run_id} {end_line}", "warn")
        self.console_note(msg)
        self.status(msg)
        if p.get("plot"):
            self.open_run(path, switch=True)
        b = self.backup
        if b and b.get("current") == run_id:
            b["saved"] += 1
            self.after(300, self._backup_next)

    def erase_all(self) -> None:
        if self._confirm_erase():
            self.send("erase yes")
            self.after(800, lambda: self.send("list"))

    def _confirm_erase(self) -> bool:
        return messagebox.askyesno(
            "Erase all runs?",
            "This deletes every run stored on the board. Runs you've already downloaded are kept.",
            icon="warning", default="no",
        )

    # -- Plot tab -------------------------------------------------------------

    def _build_plot(self) -> None:
        tab = ttk.Frame(self.nb, padding=8)
        self.nb.add(tab, text="Plot")
        self.plot_tab = tab
        if not HAVE_MPL:
            ttk.Label(tab, text="Plotting needs matplotlib: pip install matplotlib").pack(pady=40)
            return
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(3, weight=1)

        top = ttk.Frame(tab)
        top.grid(row=0, column=0, sticky="ew")
        ttk.Button(top, text="Open CSV...", command=self._open_dialog).pack(side="left")
        ttk.Button(top, text="Clear", command=self._clear_plot).pack(side="left", padx=4)
        self.overlay_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(top, text="Overlay runs", variable=self.overlay_var).pack(side="left", padx=(12, 0))
        # Text buttons that drive matplotlib's (unshown) toolbar: its icon
        # buttons draw as blank boxes with some Tk builds.
        self.view_mode_var = tk.StringVar(value="")
        ttk.Button(top, text="Save image...", command=lambda: self.toolbar.save_figure()).pack(side="right")
        for text, mode in (("Zoom", "zoom"), ("Pan", "pan")):
            ttk.Button(top, text=text, command=lambda m=mode: self._view_mode(m)).pack(side="right", padx=(0, 4))
        ttk.Button(top, text="Reset view", command=lambda: self.toolbar.home()).pack(side="right", padx=(0, 4))
        ttk.Label(top, textvariable=self.view_mode_var, style="Hint.TLabel").pack(side="right", padx=8)

        pick = ttk.Frame(tab)
        pick.grid(row=1, column=0, sticky="ew", pady=6)
        self.series_vars = {}
        defaults = {"inferred", "speed"}
        last_group = None
        for key, (label, group) in SERIES.items():
            if last_group and group != last_group:
                ttk.Separator(pick, orient="vertical").pack(side="left", fill="y", padx=8)
            last_group = group
            v = tk.BooleanVar(value=key in defaults)
            ttk.Checkbutton(pick, text=label, variable=v, command=self.redraw_plot).pack(side="left", padx=2)
            self.series_vars[key] = v
        self._add_run_picker(tab, row=2)

        frame = ttk.Frame(tab)
        frame.grid(row=3, column=0, sticky="nsew")
        self.fig = Figure(figsize=(8, 5), dpi=100, layout="constrained")
        self.canvas = FigureCanvasTkAgg(self.fig, master=frame)
        self.toolbar = NavigationToolbar2Tk(self.canvas, frame, pack_toolbar=False)
        self.canvas.get_tk_widget().pack(side="top", fill="both", expand=True)

        self.stats_var = tk.StringVar(value="")
        ttk.Label(tab, textvariable=self.stats_var, font=self.font_mono, justify="left").grid(
            row=4, column=0, sticky="w", pady=(6, 0)
        )
        self.plot_hint = ttk.Label(
            tab,
            text="Speed, 60 ft and 1/8 mile are estimates from integrating forward acceleration; "
            "small errors add up over a run.",
            style="Hint.TLabel", justify="left",
        )
        self.plot_hint.grid(row=5, column=0, sticky="w")
        tab.bind("<Configure>", lambda _e: self._rewrap(), add="+")
        self.redraw_plot()

    def _view_mode(self, mode: str) -> None:
        """Toggles pan or zoom, like matplotlib's own toolbar buttons."""
        getattr(self.toolbar, mode)()
        hint = {"pan/zoom": "Pan: drag the plot. Right-drag to stretch.",
                "zoom rect": "Zoom: drag a box around what to see."}
        self.view_mode_var.set(hint.get(str(self.toolbar.mode), ""))

    def _open_dialog(self) -> None:
        initial = existing_dir(Path(self.runs_dir_var.get() or RUNS_DIR))
        paths = filedialog.askopenfilenames(
            initialdir=initial, filetypes=[("Run CSV", "*.csv"), ("All files", "*")]
        )
        for i, p in enumerate(paths):
            self.open_run(Path(p), switch=True, overlay=self.overlay_var.get() or i > 0)

    def open_run(self, path: Path, switch: bool = False, overlay: bool | None = None) -> None:
        if not HAVE_MPL:
            self.status(f"Saved {path}. Install matplotlib to plot it.")
            return
        try:
            run = load_run_csv(path)
        except (OSError, ValueError) as e:
            messagebox.showerror("Can't open run", str(e))
            return
        self.leave_demo(redraw=False)
        if overlay is None:
            overlay = self.overlay_var.get()
        if not overlay:
            self.runs.clear()
        self.runs = [r for r in self.runs if r.path != run.path] + [run]
        names = [r.name for r in self.runs]
        if names.count(run.name) > 1:
            run.name = path.stem
        self.runs_changed()
        if switch:
            self.nb.select(self.plot_tab)

    def toggle_demo(self) -> None:
        if self.demo_on:
            self.leave_demo()
            self.status("Left demo mode.")
        else:
            self.enter_demo()

    def enter_demo(self) -> None:
        """Puts synthetic runs in place of the loaded ones: the same pass with
        the board mounted square, askew, backwards and loose."""
        if not HAVE_MPL:
            self.status("Demo mode needs matplotlib: pip install matplotlib")
            return
        self.pre_demo_runs, self.runs = self.runs, demo_runs()
        self._set_demo(True)
        self.runs_changed()
        self.nb.select(self.plot_tab)
        self.status("Demo mode: synthetic runs, not real data. The Orientation tab shows how each board "
                    "was mounted. Press Demo Mode again to go back to your runs.")

    def leave_demo(self, redraw: bool = True) -> None:
        """Gives back the runs that were loaded before demo mode."""
        if not self.demo_on:
            return
        self.runs, self.pre_demo_runs = self.pre_demo_runs, []
        self._set_demo(False)
        if redraw:
            self.runs_changed()

    def _set_demo(self, on: bool) -> None:
        self.demo_on = on
        self.demo_btn.configure(style="DemoOn.TButton" if on else "TButton")
        self._show_state()

    def _clear_plot(self) -> None:
        self.leave_demo(redraw=False)
        self.runs.clear()
        self.runs_changed()

    def runs_changed(self) -> None:
        """After runs are added or removed: colours, run pickers, charts."""
        used = {r.color for r in self.runs}
        for r in self.runs:
            if not r.color:
                r.color = next((c for c in (f"C{i}" for i in range(10)) if c not in used), "C9")
                used.add(r.color)
        self._rebuild_run_pickers()
        self.redraw_plot()
        self.redraw_orientation()

    @property
    def shown_runs(self) -> list[Run]:
        return [r for r in self.runs if r.shown]

    def _add_run_picker(self, tab, row: int) -> None:
        frame = ttk.Frame(tab)
        frame.grid(row=row, column=0, sticky="ew", pady=(0, 6))
        self.run_pickers.append(frame)

    def _rebuild_run_pickers(self) -> None:
        """A checkbox per loaded run, in its colour, on both tabs that show
        runs. The two tabs share one variable per run, so they stay in step."""
        self.run_vars = []
        for r in self.runs:
            v = tk.BooleanVar(value=r.shown)
            v.trace_add("write", lambda *_a, r=r, v=v: self._show_run(r, v.get()))
            self.run_vars.append(v)
        bg = ttk.Style(self).lookup("TFrame", "background")
        per_row = 6
        for frame in self.run_pickers:
            for w in frame.winfo_children():
                w.destroy()
            if not self.runs:
                continue
            ttk.Label(frame, text="Runs:").grid(row=0, column=0, sticky="w", padx=(0, 6))
            for i, (r, v) in enumerate(zip(self.runs, self.run_vars)):
                item = ttk.Frame(frame)
                item.grid(row=i // per_row, column=1 + i % per_row, sticky="w", padx=(0, 10))
                tk.Label(item, text="■", fg=to_hex(r.color), bg=bg).pack(side="left")
                ttk.Checkbutton(item, text=r.name, variable=v).pack(side="left")
            if len(self.runs) > 1:
                buttons = ttk.Frame(frame)
                buttons.grid(row=0, column=2 + per_row, sticky="e", padx=(6, 0))
                frame.columnconfigure(1 + per_row, weight=1)
                ttk.Button(buttons, text="All", width=5, command=lambda: self._show_all(True)).pack(side="left")
                ttk.Button(buttons, text="None", width=5,
                           command=lambda: self._show_all(False)).pack(side="left", padx=(4, 0))

    def _show_run(self, run: Run, shown: bool) -> None:
        if run.shown != shown:
            run.shown = shown
            self.redraw_plot()
            self.redraw_orientation()

    def _show_all(self, shown: bool) -> None:
        for r in self.runs:
            r.shown = shown
        for v in self.run_vars:
            v.set(shown)  # its trace sees nothing changed, so no redraw per run
        self.redraw_plot()
        self.redraw_orientation()

    @staticmethod
    def _all_hidden_note(fig) -> None:
        fig.clear()
        ax = fig.add_subplot()
        ax.set_axis_off()
        ax.text(0.5, 0.5, "All runs are hidden. Tick one under Runs above.",
                ha="center", va="center", color="#888888")

    def redraw_plot(self) -> None:
        if not HAVE_MPL:
            return
        self.fig.clear()
        chosen = [k for k, v in self.series_vars.items() if v.get()]
        groups: dict[str, list[str]] = {}
        for k in chosen:
            groups.setdefault(SERIES[k][1], []).append(k)
        runs = self.shown_runs
        if not runs or not groups:
            if self.runs and not runs:
                self._all_hidden_note(self.fig)
            else:
                ax = self.fig.add_subplot()
                ax.set_axis_off()
                ax.text(0.5, 0.5, "Download a run, open a CSV, or turn on Demo Mode, to plot it."
                        if not self.runs else "Pick something to plot above.",
                        ha="center", va="center", color="#888888")
            self.stats_var.set("")
            self.canvas.draw_idle()
            return
        axes = self.fig.subplots(len(groups), 1, sharex=True, squeeze=False)[:, 0]
        # With several runs, colour says which run and line style which series.
        many = len(runs) > 1
        for ax, (group, keys) in zip(axes, groups.items()):
            for run in runs:
                for n, k in enumerate(keys):
                    if k == "inferred":
                        self._plot_inferred(ax, run, many)
                        continue
                    if k == "speed":
                        if run.speed_mph is None:
                            continue
                        x, y = run.t_pos, run.speed_mph
                    elif k in run.data:
                        x, y = run.data["t_s"], run.data[k]
                    else:
                        continue
                    label = SERIES[k][0]
                    width = 1.1 if k in ("fwd_g", "speed") else 0.7
                    if many:
                        ax.plot(x, y, lw=width, label=f"{run.name} · {label}", color=run.color,
                                ls=LINE_STYLES[n % len(LINE_STYLES)])
                    else:
                        ax.plot(x, y, lw=width, label=label)
            ax.axvline(0, color="#999999", ls="--", lw=0.7)
            ax.axhline(0, color="#bbbbbb", lw=0.5)
            ax.set_ylabel(GROUP_LABELS[group])
            ax.grid(alpha=0.25)
            if ax.lines:
                ax.legend(fontsize=8, loc="upper right")
            elif group == "inferred":
                why = "; ".join(f"{r.name}: {r.forward_error}" for r in runs if r.forward_error)
                ax.text(0.5, 0.5, f"Can't infer the forward axis ({why})." if why else "",
                        transform=ax.transAxes, ha="center", va="center", color="#888888", fontsize=9)
        axes[-1].set_xlabel("time from launch (s)")
        title = ", ".join(r.name for r in runs)
        axes[0].set_title(title, fontsize=10, loc="left")
        self.canvas.draw_idle()
        self.toolbar.update()
        self._set_stats_text()

    def _text_width(self, tab) -> int | None:
        """How many characters of the monospaced text fit across `tab`, or
        None before it has a size."""
        px = tab.winfo_width()
        if px <= 1:
            return None
        return max(40, (px - 24) // max(1, self.font_mono.measure("0")))

    def _set_stats_text(self) -> None:
        width = self._text_width(self.plot_tab)
        self.stats_var.set("\n".join(run_stats(r, width) for r in self.shown_runs))

    def _set_orient_text(self) -> None:
        self.orient_var.set(orientation_summary(self.shown_runs, self._text_width(self.orient_tab)))

    def _rewrap(self) -> None:
        """Fits the text under the charts to the window's width again."""
        if not HAVE_MPL:
            return
        for tab, hint in ((self.plot_tab, self.plot_hint), (self.orient_tab, self.orient_hint)):
            if tab.winfo_width() > 1:
                hint.configure(wraplength=max(200, tab.winfo_width() - 24))
        self._set_stats_text()
        self._set_orient_text()

    @staticmethod
    def _plot_inferred(ax, run: Run, many: bool) -> None:
        """Acceleration along the inferred forward axis: green where the car
        speeds up, red where it slows down."""
        f = run.forward
        if f is None:
            return
        t = run.data["t_s"]
        if many:
            ax.plot(t, f.smooth, lw=1.1, color=run.color or None, label=f"{run.name} · inferred forward")
            return
        ax.plot(t, f.accel, color="#9e9e9e", lw=0.5, alpha=0.6, label="raw")
        ax.fill_between(t, f.smooth, 0, where=f.smooth >= 0, interpolate=True,
                        color="#2e7d32", alpha=0.22, lw=0, label="accelerating")
        ax.fill_between(t, f.smooth, 0, where=f.smooth < 0, interpolate=True,
                        color="#c62828", alpha=0.22, lw=0, label="decelerating")
        ax.plot(t, f.smooth, color="#1565c0", lw=1.3, label=f"{SMOOTH_S:g} s average")
        after = np.flatnonzero(t >= 0)
        if len(after):
            seg = f.smooth[after]
            for idx, va, dy in ((after[np.argmax(seg)], "bottom", 6), (after[np.argmin(seg)], "top", -6)):
                ax.plot(t[idx], f.smooth[idx], "o", color="#1565c0", ms=4)
                ax.annotate(f"{f.smooth[idx]:+.2f} g at {t[idx]:.2f} s", (t[idx], f.smooth[idx]),
                            textcoords="offset points", xytext=(6, dy), va=va, fontsize=8)
        if not f.confident:
            ax.text(0.01, 0.04, f"Unreliable: {f.doubt}", transform=ax.transAxes,
                    fontsize=8, color="#b00020")

    # -- Orientation tab ------------------------------------------------------

    def _build_orientation(self) -> None:
        tab = ttk.Frame(self.nb, padding=8)
        self.nb.add(tab, text="Orientation")
        self.orient_tab = tab
        if not HAVE_MPL:
            ttk.Label(tab, text="This view needs matplotlib: pip install matplotlib").pack(pady=40)
            return
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(2, weight=1)
        self.orient_hint = ttk.Label(
            tab,
            text="Where each run's inferred forward axis points, in the sensor's own axes. Runs recorded "
            "with the board in the same place should point the same way; one that doesn't means the "
            "board moved, or that run's fit is off. A canted board's forward axis leaves the x-y plane, "
            "so the top view shortens it; the 3D view shows it whole. Drag the 3D view to turn it.",
            style="Hint.TLabel", wraplength=1100, justify="left",
        )
        self.orient_hint.grid(row=0, column=0, sticky="w")
        tab.bind("<Configure>", lambda _e: self._rewrap(), add="+")
        self._add_run_picker(tab, row=1)
        frame = ttk.Frame(tab)
        frame.grid(row=2, column=0, sticky="nsew", pady=(6, 0))
        self.orient_fig = Figure(figsize=(8, 5), dpi=100, layout="constrained")
        self.orient_canvas = FigureCanvasTkAgg(self.orient_fig, master=frame)
        self.orient_canvas.get_tk_widget().pack(fill="both", expand=True)
        self.orient_var = tk.StringVar(value="")
        ttk.Label(tab, textvariable=self.orient_var, font=self.font_mono, justify="left").grid(
            row=3, column=0, sticky="w", pady=(6, 0)
        )
        self.redraw_orientation()

    def redraw_orientation(self) -> None:
        if not HAVE_MPL:
            return
        self._set_orient_text()
        shown = self.shown_runs
        draw_orientation(self.orient_fig, shown)
        if self.runs and not shown:
            self._all_hidden_note(self.orient_fig)
        self.orient_canvas.draw_idle()

    # -- Flash tab ------------------------------------------------------------

    def _build_flash(self) -> None:
        tab = ttk.Frame(self.nb, padding=8)
        self.nb.add(tab, text="Flash")
        self.flash_tab = tab
        tab.columnconfigure(0, weight=1)
        tab.columnconfigure(1, weight=1)
        tab.rowconfigure(1, weight=1)

        fw = ttk.LabelFrame(tab, text="Firmware", padding=10)
        fw.grid(row=0, column=0, sticky="nsew", padx=(0, 6))
        fw.columnconfigure(1, weight=1)
        ttk.Label(fw, text="Firmware").grid(row=0, column=0, sticky="w")
        self.fw_options: list[tuple[str, str, updates.Release | None]] = []
        self.fw_choice_var = tk.StringVar()
        self.fw_box = ttk.Combobox(fw, textvariable=self.fw_choice_var, state="readonly")
        self.fw_box.grid(row=0, column=1, sticky="ew", padx=6)
        self.fw_box.bind("<<ComboboxSelected>>", lambda _e: self._fw_choice_changed())
        self.check_btn = ttk.Button(fw, text="Check for updates", command=lambda: self.check_releases(manual=True))
        self.check_btn.grid(row=0, column=2)

        self.file_label = ttk.Label(fw, text="File")
        self.file_label.grid(row=1, column=0, sticky="w", pady=(4, 0))
        self.elf_var = tk.StringVar(value=str(DEFAULT_ELF))
        self.file_entry = ttk.Entry(fw, textvariable=self.elf_var)
        self.file_entry.grid(row=1, column=1, sticky="ew", padx=6, pady=(4, 0))
        self.file_btn = ttk.Button(fw, text="Browse...", command=self._pick_elf)
        self.file_btn.grid(row=1, column=2, pady=(4, 0))
        self.fw_info_var = tk.StringVar()
        ttk.Label(fw, textvariable=self.fw_info_var, style="Hint.TLabel", wraplength=440, justify="left").grid(
            row=2, column=1, columnspan=2, sticky="w", pady=(4, 0))

        # Greyed out, with the reason, where the firmware can't be built.
        self.build_blocked = build_unavailable()
        self.build_var = tk.BooleanVar(value=not self.build_blocked)
        build_row = ttk.Frame(fw)
        build_row.grid(row=3, column=1, sticky="w", pady=(6, 0))
        self.build_check = ttk.Checkbutton(build_row, text="Build first (cargo build --release)",
                                           variable=self.build_var)
        self.build_check.pack(anchor="w")
        if self.build_blocked:
            self.build_check.state(["disabled"])
            ttk.Label(build_row, text=f"Off: {self.build_blocked}.", style="Hint.TLabel",
                      wraplength=380, justify="left").pack(anchor="w", padx=(22, 0))
        self.reconnect_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(fw, text="Connect to the board afterwards", variable=self.reconnect_var).grid(
            row=4, column=1, sticky="w"
        )
        self.flash_settings_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(fw, text="Also write the board settings (right)", variable=self.flash_settings_var).grid(
            row=5, column=1, sticky="w"
        )
        self.backup_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(fw, text="Download the board's runs first (to the Runs tab's folder)",
                        variable=self.backup_var).grid(row=6, column=1, sticky="w")
        flash_row = ttk.Frame(fw)
        flash_row.grid(row=7, column=1, columnspan=2, sticky="w", pady=8)
        self.flash_btn = ttk.Button(flash_row, text="Flash board", command=self.flash)
        self.flash_btn.pack(side="left")
        self.board_fw_var = tk.StringVar(value="On the board: connect to see its firmware.")
        ttk.Label(flash_row, textvariable=self.board_fw_var, style="Hint.TLabel").pack(side="left", padx=(10, 0))
        self.feed_var = tk.StringVar()
        ttk.Label(fw, textvariable=self.feed_var, style="Hint.TLabel", wraplength=440, justify="left").grid(
            row=8, column=0, columnspan=3, sticky="w")
        self.flash_hint = ttk.Label(
            fw,
            text=f"Flashes with {PARTITIONS.name} (or the release's), which keeps the partitions that store "
            "runs and settings. Runs and settings already on the board survive reflashing.",
            style="Hint.TLabel", wraplength=440, justify="left",
        )
        self.flash_hint.grid(row=9, column=0, columnspan=3, sticky="w", pady=(4, 0))

        box = ttk.LabelFrame(tab, text="Board settings", padding=10)
        box.grid(row=0, column=1, sticky="nsew")
        self._build_settings(box)

        self.flash_log = scrolledtext.ScrolledText(
            tab, font=self.font_mono, state="disabled", height=8, relief="flat",
            background="#fbfbfa", borderwidth=1,
        )
        self.flash_log.grid(row=1, column=0, columnspan=2, sticky="nsew", pady=(8, 0))
        self.flash_log.tag_configure("error", foreground="#b00020")
        self.flash_log.tag_configure("ok", foreground="#2e7d32")
        self.flash_log.tag_configure("cmd", foreground="#1565c0")
        self._refresh_fw_choices()
        self._show_feed_state()

    # (key, label, widget, options or (low, high, step), unit)
    SETTING_FIELDS = [
        ("sample_rate_hz", "Sample rate", "combo", [str(r) for r in SAMPLE_RATES], "Hz"),
        ("accel_range_g", "Accel range  ±", "combo", [str(g) for g in ACCEL_RANGES_G], "g"),
        ("run_samples", "Samples per run", "spin", (*RUN_SAMPLES_LIMITS, 500), ""),
        ("pre_trigger_samples", "Before launch", "spin", (0, RUN_SAMPLES_LIMITS[1] // 2, 50), "samples"),
        ("trigger_mode", "Trigger", "combo", list(TRIGGER_MODES), ""),
        ("trigger_threshold_g", "Trigger at", "spin", (*THRESHOLD_LIMITS_G, 0.05), "g"),
        ("trigger_hold_ms", "Held for", "spin", (*HOLD_LIMITS_MS, 10), "ms"),
        ("forward_axis", "Forward axis", "combo", list(FORWARD_AXES), ""),
        ("led_brightness", "LED brightness", "spin", (*LED_LIMITS, 5), "of 255"),
    ]

    def _build_settings(self, box) -> None:
        self.setting_vars = {k: tk.StringVar(value=str(v)) for k, v in DEFAULT_SETTINGS.items()}
        self.board_settings: dict | None = None
        self.want_board_settings = False
        form = ttk.Frame(box)
        form.grid(row=0, column=0, sticky="w")
        for i, (key, label, kind, opts, unit) in enumerate(self.SETTING_FIELDS):
            r, c = i // 2, (i % 2) * 3
            ttk.Label(form, text=label).grid(row=r, column=c, sticky="w", padx=(0 if c == 0 else 16, 6), pady=2)
            var = self.setting_vars[key]
            if kind == "combo":
                w = ttk.Combobox(form, textvariable=var, values=opts, state="readonly", width=10)
            else:
                lo, hi, step = opts
                w = ttk.Spinbox(form, textvariable=var, from_=lo, to=hi, increment=step, width=9,
                                format="%.2f" if isinstance(step, float) else "%.0f")
            w.grid(row=r, column=c + 1, sticky="w", pady=2)
            ttk.Label(form, text=unit, style="Hint.TLabel").grid(row=r, column=c + 2, sticky="w", padx=(4, 0))
            var.trace_add("write", lambda *_a: self._settings_changed())

        self.timing_var = tk.StringVar()
        ttk.Label(box, textvariable=self.timing_var).grid(row=1, column=0, sticky="w", pady=(6, 0))
        self.settings_hint_var = tk.StringVar()
        ttk.Label(box, textvariable=self.settings_hint_var, style="Hint.TLabel", wraplength=520,
                  justify="left").grid(row=2, column=0, sticky="w")
        self.settings_error_var = tk.StringVar()
        ttk.Label(box, textvariable=self.settings_error_var, foreground="#b00020", justify="left").grid(
            row=3, column=0, sticky="w")

        buttons = ttk.Frame(box)
        buttons.grid(row=4, column=0, sticky="w", pady=(8, 0))
        ttk.Button(buttons, text="Defaults", command=self._settings_defaults).pack(side="left")
        ttk.Button(buttons, text="Load file...", command=self._settings_load).pack(side="left", padx=(4, 0))
        ttk.Button(buttons, text="Save file...", command=self._settings_save).pack(side="left", padx=(4, 0))
        b = ttk.Button(buttons, text="Read from board", command=self._settings_read_board)
        b.pack(side="left", padx=(12, 0))
        self.link_widgets.append(b)
        self.write_settings_btn = ttk.Button(buttons, text="Write to board", command=self.write_settings)
        self.write_settings_btn.pack(side="left", padx=(4, 0))
        self.board_settings_var = tk.StringVar(value="On the board: connect to see its settings.")
        ttk.Label(box, textvariable=self.board_settings_var, style="Hint.TLabel", wraplength=520,
                  justify="left").grid(row=5, column=0, sticky="w", pady=(8, 0))

        if SETTINGS_FILE.is_file():
            self._apply_settings_text(SETTINGS_FILE.read_text(encoding="utf-8", errors="replace"), quiet=True)
        self._settings_changed()

    def settings_values(self) -> tuple[dict, dict[str, str]]:
        return check_settings({k: v.get() for k, v in self.setting_vars.items()})

    def _settings_changed(self) -> None:
        values, errors = self.settings_values()
        self.timing_var.set(run_timing(values))
        labels = {k: label.strip(" ±") for k, label, *_ in self.SETTING_FIELDS}
        self.settings_error_var.set("\n".join(f"{labels[k]}: {why}." for k, why in errors.items()))
        hints = []
        if values.get("trigger_mode") == "horizontal":
            hints.append("Trigger: a push in any horizontal direction, so the board can sit at any angle. "
                         "Braking, cornering and reversing count too: arm it at the line.")
        elif values.get("trigger_mode") == "forward":
            hints.append("Trigger: forward along the forward axis only. Keep that axis within about 45° "
                         "of the car's forward direction.")
        if values.get("accel_range_g") == 2:
            hints.append("±2 g can clip a hard launch or hard braking.")
        self.settings_hint_var.set(" ".join(hints))
        self.write_settings_btn.state(["disabled" if errors or self.busy() else "!disabled"])

    def _apply_settings_text(self, text: str, quiet: bool = False) -> None:
        """Fills the form from a settings file: its values over the defaults,
        as the firmware reads it."""
        found, notes = parse_settings_text(text)
        for k, v in {**{k: str(v) for k, v in DEFAULT_SETTINGS.items()}, **found}.items():
            self.setting_vars[k].set(v)
        if notes and not quiet:
            messagebox.showwarning("Settings file", "Some lines were not used:\n\n" + "\n".join(notes))

    def _settings_defaults(self) -> None:
        for k, v in DEFAULT_SETTINGS.items():
            self.setting_vars[k].set(str(v))

    def _settings_load(self) -> None:
        p = filedialog.askopenfilename(initialdir=existing_dir(FILES_DIR),
                                       filetypes=[("Settings", "*.config"), ("All files", "*")])
        if p:
            try:
                self._apply_settings_text(Path(p).read_text(encoding="utf-8", errors="replace"))
            except OSError as e:
                messagebox.showerror("Can't read settings", str(e))

    def _settings_save(self) -> None:
        values, errors = self.settings_values()
        if errors:
            messagebox.showerror("Settings not valid", self.settings_error_var.get())
            return
        p = filedialog.asksaveasfilename(initialdir=existing_dir(FILES_DIR), initialfile=SETTINGS_FILE.name,
                                         defaultextension=".config", filetypes=[("Settings", "*.config")])
        if p:
            try:
                Path(p).write_text(settings_text(values), encoding="utf-8")
                self.status(f"Saved settings to {p}.")
            except OSError as e:
                messagebox.showerror("Can't save settings", str(e))

    def _settings_read_board(self) -> None:
        self.want_board_settings = True
        self.send("settings")

    def on_board_settings(self, source: str, found: dict) -> None:
        self.board_settings = found
        g = found.get
        summary = (f"{g('sample_rate_hz')} Hz, ±{g('accel_range_g')} g, {g('run_samples')} samples "
                   f"({g('pre_trigger_samples')} before launch), trigger {g('trigger_threshold_g')} g "
                   f"{g('trigger_mode')} for {g('trigger_hold_ms')} ms, forward {g('forward_axis')}, "
                   f"LED {g('led_brightness')}")
        self.board_settings_var.set(f"On the board ({source}): {summary}.")
        if self.want_board_settings:
            self.want_board_settings = False
            for k, v in found.items():
                if k in self.setting_vars:
                    self.setting_vars[k].set(v)
            self.status("Loaded the board's settings into the form.")

    def _settings_step(self, espflash: str, port, partitions: Path | None = None) -> list[str] | None:
        """The command that writes the form's settings to the board, or None
        (after saying why) if they can't be written. `partitions`: the table
        being flashed, if not the app's."""
        values, errors = self.settings_values()
        if errors:
            messagebox.showerror("Settings not valid", self.settings_error_var.get())
            return None
        try:
            offset = partition_offset(partitions or PARTITIONS, SETTINGS_PARTITION)
        except (OSError, ValueError) as e:
            messagebox.showerror("No settings partition", str(e))
            return None
        text = settings_text(values)
        try:  # remembered for next time; the board gets a temporary copy
            SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
            SETTINGS_FILE.write_text(text, encoding="utf-8")
        except OSError:
            pass
        path = Path(tempfile.gettempdir()) / "acc3l3rator-settings.config"
        path.write_bytes(text.encode())  # the same bytes on every OS: no CRLF on Windows
        return [espflash, "write-bin", "--chip", "esp32c3", "--port", port.device, "--non-interactive",
                hex(offset), str(path)]

    def write_settings(self) -> None:
        """Writes only the settings: no build, no firmware flash."""
        if self.busy():
            self.status(f"Wait: {self.busy()}.")
            return
        tools = self._flash_tools()
        if tools is None:
            return
        port, espflash = tools
        step = self._settings_step(espflash, port)
        if step:
            self._start_board_job([step], port, "settings")

    def _pick_elf(self) -> None:
        p = filedialog.askopenfilename(initialdir=existing_dir(Path(self.elf_var.get()).parent))
        if p:
            self.elf_var.set(p)

    def flash_write(self, line: str, tag: str | None = None) -> None:
        log = self.flash_log
        log.configure(state="normal")
        log.insert("end", line + "\n", tag or ())
        log.configure(state="disabled")
        log.see("end")

    def _flash_tools(self):
        """The board's port and espflash, or None after saying what's missing."""
        p = self.selected_port()
        if p is None:
            messagebox.showwarning("No port", "No board found. Plug it in (with a data cable) and press Rescan.")
            return None
        espflash = find_espflash()
        if not espflash:
            how = ("This copy of the app is missing it: reinstall the app." if FROZEN
                   else "Install it with:\n\ncargo install espflash")
            messagebox.showerror("espflash not found", how)
            return None
        return p, espflash

    def flash(self) -> None:
        """Flashes the chosen firmware: a release is downloaded and checked
        first, then the board's runs are downloaded (if ticked), then espflash."""
        if self.busy():
            self.status(f"Wait: {self.busy()}.")
            return
        kind, rel = self.fw_choice()
        if kind == "release":
            blockers, warnings = updates.compatibility(rel.manifest, APP_VERSION, self.board_fw)
            if blockers:
                messagebox.showerror("Can't flash this release", "\n\n".join(blockers))
                return
            warnings = [w for w in warnings if not w.startswith("The board already runs")]
            if warnings and not messagebox.askokcancel(
                    f"Flash {rel.version}?", "\n\n".join(warnings) + "\n\nFlash it anyway?", icon="warning"):
                return
        tools = self._flash_tools()
        if tools is None:
            return
        port, espflash = tools
        plan = {"kind": kind, "release": rel, "port": port, "espflash": espflash,
                "build": kind == "local" and self.build_var.get() and not self.build_blocked,
                "elf": self.elf_var.get(), "partitions": PARTITIONS, "version": None}
        if kind == "bundled":
            plan["elf"], plan["version"] = str(DEFAULT_ELF), APP_VERSION or None
        if kind in ("local", "file", "bundled") and not plan["build"] and not Path(plan["elf"]).is_file():
            how = "Build it first." if kind == "local" and not self.build_blocked else "Pick the firmware file."
            messagebox.showerror("No firmware", f"{plan['elf']} doesn't exist. {how}")
            return
        if plan["build"] and not find_tool("cargo"):
            messagebox.showerror("cargo not found", "Install Rust (rustup.rs), or untick 'Build first'.")
            return
        if self.flash_settings_var.get() and self.settings_values()[1]:
            messagebox.showerror("Settings not valid", self.settings_error_var.get())
            return
        if kind == "release":
            self._fetch_firmware(plan)
        else:
            self._flash_after_backup(plan)

    def _fetch_firmware(self, plan: dict) -> None:
        """Downloads a release's firmware off the UI thread (or finds it in the cache)."""
        rel = plan["release"]
        self.fw_job = True
        self._lock_flash_buttons(True)
        self.status(f"Downloading firmware {rel.version}...")

        def work():
            try:
                elf, parts = updates.firmware_files(rel, user_cache_dir())
                self.events.put(("fw_files", plan, elf, parts, None))
            except updates.UpdateError as e:
                self.events.put(("fw_files", plan, None, None, str(e)))

        threading.Thread(target=work, daemon=True).start()

    def on_fw_files(self, plan: dict, elf: Path | None, parts: Path | None, error: str | None) -> None:
        self.fw_job = False
        self._lock_flash_buttons(False)
        if error:
            messagebox.showerror("Firmware download failed", error)
            self.status(f"Nothing flashed: {error}")
            return
        plan["elf"], plan["version"] = str(elf), plan["release"].version
        if parts:
            plan["partitions"] = parts
        self.flash_write(f"Firmware {plan['version']}: {elf} (SHA-256 checked)", "ok")
        self._flash_after_backup(plan)

    def _flash_after_backup(self, plan: dict) -> None:
        if self.backup_var.get():
            self.start_backup(then=lambda: self._flash_go(plan))
        else:
            self._flash_go(plan)

    def _flash_go(self, plan: dict) -> None:
        espflash, port = plan["espflash"], plan["port"]
        steps = []
        if plan["build"]:
            steps.append([find_tool("cargo") or "cargo", "build", "--release"])
        steps.append([espflash, "flash", "--chip", "esp32c3", "--partition-table", str(plan["partitions"]),
                      "--port", port.device, "--non-interactive", plan["elf"]])
        what = f"firmware {plan['version']}" if plan["version"] else "firmware"
        if self.flash_settings_var.get():
            step = self._settings_step(espflash, port, plan["partitions"])
            if step is None:
                return
            steps.append(step)
            what += " and settings"
        if plan["kind"] == "local":  # Cargo.toml's version now, which a rebuild may have changed
            plan["version"] = updates.app_version(ROOT, frozen=False) or None
        self.expect_fw = plan["version"]
        self._start_board_job(steps, port, what)

    def _start_board_job(self, steps: list[list[str]], p, what: str) -> None:
        """Runs espflash (and cargo) steps against the board, off the UI thread."""
        self.flash_what = what
        self.flashing = True
        self.reconnect_serial = p.serial_number if (self.reconnect_var.get() or self.link) else None
        self.board_fw = None
        if self.link:
            self.disconnect("Disconnected for flashing.")
        self._lock_flash_buttons(True)
        self.connect_btn.state(["disabled"])
        self.flash_log.configure(state="normal")
        self.flash_log.delete("1.0", "end")
        self.flash_log.configure(state="disabled")
        self.nb.select(self.flash_tab)
        self.status(f"Writing {what}... don't unplug the board.")
        self.set_state("flashing")
        threading.Thread(target=self._flash_worker, args=(steps,), daemon=True).start()

    def _flash_worker(self, steps: list[list[str]]) -> None:
        env = dict(os.environ, CARGO_TERM_COLOR="never", NO_COLOR="1")
        cargo_bin = str(Path.home() / ".cargo" / "bin")
        env["PATH"] = env.get("PATH", "") + os.pathsep + cargo_bin
        for cmd in steps:
            self.events.put(("flash_out", "$ " + " ".join(Path(cmd[0]).name if i == 0 else a
                                                          for i, a in enumerate(cmd)), "cmd"))
            try:
                proc = subprocess.Popen(cmd, cwd=ROOT, env=env, stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                        creationflags=NO_CONSOLE_WINDOW)
            except OSError as e:
                self.events.put(("flash_done", f"couldn't start {cmd[0]}: {e}"))
                return
            self.flash_proc = proc
            buf = b""
            while True:
                chunk = proc.stdout.read1(4096) if hasattr(proc.stdout, "read1") else proc.stdout.read(1)
                if not chunk:
                    break
                buf += chunk
                parts = re.split(rb"[\r\n]", buf)
                buf = parts.pop()
                for part in parts:
                    text = printable(part.decode(errors="replace")).rstrip()
                    if text:
                        self.events.put(("flash_out", text, None))
            if buf.strip():
                self.events.put(("flash_out", printable(buf.decode(errors="replace")), None))
            rc = proc.wait()
            self.flash_proc = None
            if rc != 0:
                self.events.put(("flash_done", f"{Path(cmd[0]).name} exited with code {rc}"))
                return
        self.events.put(("flash_done", None))

    def on_flash_done(self, error: str | None) -> None:
        self.flashing = False
        self._lock_flash_buttons(False)
        self.connect_btn.state(["!disabled"])
        what = getattr(self, "flash_what", "firmware")
        if error:
            self.expect_fw = None
            self.flash_write(f"Failed: {error}", "error")
            self.status(f"Writing {what} failed: {error}. See the Flash tab.")
            self.set_state("flash failed")
            return
        self.flash_write(f"Done. The board restarted with the new {what}.", "ok")
        self.status(f"Wrote the {what}. The board restarted.")
        self.set_state("not connected")
        serial_no = self.reconnect_serial
        if serial_no and self.reconnect_var.get():
            def reconnect():
                self.refresh_ports(prefer_serial=serial_no)
                if self.connect():
                    self.nb.select(0)
            self.after(1500, reconnect)

    # -- releases and updates -------------------------------------------------

    def busy(self) -> str:
        """What the app is in the middle of, or "" if nothing an update or a flash must wait for."""
        if self.flashing or self.flash_proc:
            return "the board is being flashed"
        if self.fw_job:
            return "a download is running"
        if self.backup:
            return "the board's runs are downloading"
        if self.pending_dump:
            return "a run is downloading"
        return ""

    def _lock_flash_buttons(self, locked: bool) -> None:
        for b in (self.flash_btn, self.check_btn, self.update_btn):
            b.state(["disabled"] if locked else ["!disabled"])
        if locked:
            self.write_settings_btn.state(["disabled"])
        else:
            self._settings_changed()  # re-enables Write to board if the settings are valid

    def _firmware_options(self) -> list[tuple[str, str, updates.Release | None]]:
        """(label, kind, release) for the Firmware box: the app's own firmware,
        each release with firmware, and any file."""
        opts: list[tuple[str, str, updates.Release | None]] = []
        if FROZEN:
            opts.append((f"{APP_VERSION or 'The firmware'}, which came with this app", "bundled", None))
        elif IN_REPO:
            opts.append(("Built here (target/.../release/acc3l3rator)", "local", None))
        for r in self.releases:
            if r.manifest:
                opts.append((f"Release {r.label}", "release", r))
        opts.append(("A file on this computer", "file", None))
        return opts

    def fw_choice(self) -> tuple[str, updates.Release | None]:
        for label, kind, rel in self.fw_options:
            if label == self.fw_choice_var.get():
                return kind, rel
        return self.fw_options[0][1], self.fw_options[0][2]

    def _refresh_fw_choices(self) -> None:
        """Refills the Firmware box, keeping the choice if it's still there."""
        kind, rel = self.fw_choice() if self.fw_options else ("", None)
        self.fw_options = self._firmware_options()
        self.fw_box["values"] = [o[0] for o in self.fw_options]
        same = [o[0] for o in self.fw_options
                if o[1] == kind and (rel is None or (o[2] is not None and o[2].version == rel.version))]
        self.fw_choice_var.set(same[0] if same else self.fw_options[0][0])
        self._fw_choice_changed()

    def _fw_choice_changed(self) -> None:
        kind, rel = self.fw_choice()
        for w in (self.file_label, self.file_entry, self.file_btn):
            if kind in ("local", "file"):
                w.grid()
            else:
                w.grid_remove()
        self.file_entry.state(["!disabled"] if kind == "file" else ["disabled"])
        if kind == "local":
            self.elf_var.set(str(DEFAULT_ELF))
        # Build first only means something for this repo's own build: unticked for anything else.
        if kind == "local":
            self.build_var.set(getattr(self, "build_wanted", not self.build_blocked) and not self.build_blocked)
        elif self.build_check.instate(["!disabled"]):
            self.build_wanted = self.build_var.get()
            self.build_var.set(False)
        self.build_check.state(["!disabled"] if kind == "local" and not self.build_blocked else ["disabled"])
        if kind == "release":
            blockers, warnings = updates.compatibility(rel.manifest, APP_VERSION, self.board_fw)
            notes = textwrap.shorten(" ".join(rel.notes.split()), 300, placeholder="...") if rel.notes else ""
            info = "\n".join(x for x in [notes, *blockers, *warnings] if x)
        elif kind == "bundled":
            info = f"The firmware this app came with ({APP_VERSION}): flashes without a network."
        elif kind == "local":
            info = "This repo's own build, built first if ticked below."
        else:
            info = "Any acc3l3rator firmware ELF file."
        self.fw_info_var.set(info)

    def _feed(self) -> tuple[str | None, str]:
        """The release feed's URL, or None and why."""
        try:
            url = updates.feed_url()
        except updates.UpdateError as e:
            return None, str(e)
        return url, "" if url else (f"No release feed is set up yet (set {updates.FEED_ENV}; see the README), "
                                    "so only the firmware above can be flashed.")

    def _show_feed_state(self, text: str | None = None) -> None:
        if text is None:
            url, why = self._feed()
            if not url:
                text = why
            elif self.releases_checked:
                fw = [r for r in self.releases if r.manifest]
                text = (f"{len(fw)} release{'s' if len(fw) != 1 else ''} with firmware, newest {fw[0].version}."
                        if fw
                        else "No releases with firmware yet.")
            else:
                text = "Releases not checked yet."
        self.feed_var.set(f"Releases: {text}")

    def check_releases(self, manual: bool = False) -> None:
        """Reads the release list off the UI thread; on_releases takes the answer."""
        url, why = self._feed()
        if not url:
            self._show_feed_state()
            if manual:
                self.status(why)
            return
        if self.checking_releases:
            return
        self.checking_releases = True
        self._show_feed_state("checking...")

        def work():
            try:
                self.events.put(("releases", updates.list_releases(url), None, manual))
            except updates.UpdateError as e:
                self.events.put(("releases", None, str(e), manual))

        threading.Thread(target=work, daemon=True).start()

    def on_releases(self, releases: list | None, error: str | None, manual: bool) -> None:
        self.checking_releases = False
        if error:
            self._show_feed_state(f"couldn't check: {error}")
            if manual:
                self.status(f"Couldn't check for updates: {error}")
            return
        self.releases = releases
        self.releases_checked = True
        updates.CheckSchedule(UPDATE_SCHEDULE).checked()
        self._refresh_fw_choices()
        self._show_feed_state()
        upd = updates.newest_app_update(releases, APP_VERSION) if APP_VERSION else None
        if upd:
            self.show_app_update(upd)
        elif manual:
            self.status(f"This app ({APP_VERSION or 'unknown version'}) is up to date.")
        if self.board_fw:
            self._note_firmware_update()

    def _startup_check(self) -> None:
        """At start, at most once a day, and never in the middle of something."""
        if not self._feed()[0] or not updates.CheckSchedule(UPDATE_SCHEDULE).due():
            return
        if self.busy():
            self.after(60_000, self._startup_check)
            return
        self.check_releases()

    def _tab_changed(self, _event=None) -> None:
        """The Flash tab lists releases: read them the first time it's opened."""
        if self.nb.select() == str(self.flash_tab) and not self.releases_checked and self._feed()[0]:
            self.check_releases()

    def _build_update_bar(self) -> None:
        """Shown when a newer app is out (packed by show_app_update)."""
        self.update_bar = ttk.Frame(self, padding=(10, 0, 10, 6))
        self.update_var = tk.StringVar()
        ttk.Label(self.update_bar, textvariable=self.update_var, foreground="#1565c0").pack(side="left")
        ttk.Button(self.update_bar, text="Later", command=self.update_bar.pack_forget).pack(side="right")
        self.notes_btn = ttk.Button(self.update_bar, text="What's new", command=self._open_release_page)
        self.notes_btn.pack(side="right", padx=4)
        self.update_btn = ttk.Button(self.update_bar, text="Update now", command=self.update_app)
        self.update_btn.pack(side="right")

    def show_app_update(self, rel: updates.Release) -> None:
        self.app_update = rel
        if updates.can_self_update(FROZEN) and rel.installer:
            self.update_var.set(f"acc3l3rator {rel.version} is out (this is {APP_VERSION}). "
                                "Update now: the app closes, updates and opens again.")
            self.update_btn.configure(text="Update now", command=self.update_app)
            self.notes_btn.pack(side="right", padx=4, before=self.update_btn)
        else:
            how = "git pull and rebuild" if IN_REPO else "get it from the release page"
            self.update_var.set(f"acc3l3rator {rel.version} is out (this is {APP_VERSION}): {how}.")
            self.update_btn.configure(text="Open release page", command=self._open_release_page)
            self.notes_btn.pack_forget()  # the same page
        self.update_bar.pack(fill="x", after=self.topbar)

    def _open_release_page(self) -> None:
        if self.app_update and self.app_update.page:
            webbrowser.open(self.app_update.page)

    def update_app(self) -> None:
        """Downloads the new installer, checks it, runs it silently and quits;
        the installer replaces the app and starts the new version."""
        rel = self.app_update
        if rel is None:
            return
        if self.busy():
            self.status(f"Update after this finishes: {self.busy()}.")
            return
        self.fw_job = True
        self._lock_flash_buttons(True)
        self.status(f"Downloading acc3l3rator {rel.version}...")

        def progress(done, total):
            if total:
                self.events.put(("update_progress", done, total))

        def work():
            try:
                self.events.put(("installer", updates.installer_file(rel, user_cache_dir(), progress), None))
            except updates.UpdateError as e:
                self.events.put(("installer", None, str(e)))

        threading.Thread(target=work, daemon=True).start()

    def on_installer(self, path: Path | None, error: str | None) -> None:
        self.fw_job = False
        self._lock_flash_buttons(False)
        rel = self.app_update
        if error:
            self.status(f"The update failed: {error}")
            if messagebox.askyesno("Update failed", f"{error}\n\nOpen the release page to download it yourself?"):
                self._open_release_page()
            return
        if not messagebox.askokcancel(
                "Update the app", f"acc3l3rator closes now, installs {rel.version} and opens again. "
                "Runs and settings are kept."):
            self.status("Update downloaded. Press Update now again to install it.")
            return
        try:
            updates.start_installer(path)
        except updates.UpdateError as e:
            messagebox.showerror("Update failed", f"{e}\n\nThe installer is at {path}.")
            return
        self._close()

    def on_board_firmware(self, fw: updates.BoardFirmware) -> None:
        self.board_fw = fw
        self.board_fw_var.set(f"On the board: firmware {fw.version} (storage format {fw.storage_format}).")
        problem = updates.protocol_problem(fw.protocol, f"The board's firmware ({fw.version})")
        if problem and getattr(self, "_warned_protocol", None) != fw:
            self._warned_protocol = fw
            self.console_write(f"WARNING: {problem} Until then, parts of this app may misread it.", "warn")
            self.status(problem)
        if self.expect_fw:
            if fw.version == self.expect_fw:
                self.flash_write(f"The board now runs firmware {fw.version}.", "ok")
            else:
                self.flash_write(f"The board runs {fw.version}, not {self.expect_fw}: the flash may not have "
                                 "taken. Try again.", "error")
                self.status(f"The board still runs {fw.version}, not {self.expect_fw}. See the Flash tab.")
            self.expect_fw = None
        self._note_firmware_update()
        self._fw_choice_changed()

    def _note_firmware_update(self) -> None:
        newest = next((r for r in self.releases if r.manifest and not r.prerelease), None)
        fw = self.board_fw
        if newest and fw and updates.newer(newest.version, fw.version) and getattr(self, "_noted", None) != fw.version:
            self._noted = fw.version
            self.console_note(f"Firmware {newest.version} is out (the board runs {fw.version}): see the Flash tab.")

    def _ask_firmware(self) -> None:
        """For a board that didn't restart when the port opened: ask what it runs."""
        if self.link and self.board_fw is None:
            self.send("status")

    # -- downloading every run ------------------------------------------------------

    def download_all(self) -> None:
        if self.busy():
            self.status(f"Wait: {self.busy()}.")
            return
        self.start_backup(then=None)

    def start_backup(self, then) -> None:
        """Downloads every run on the board not yet downloaded this session,
        one by one, then calls `then` (the flash). Connects if need be."""
        fresh = self.link is None
        if fresh and not self.connect():
            return
        self.backup = {"then": then, "queue": None, "saved": 0, "tries": 0}
        self._lock_flash_buttons(True)
        # A board that just restarted (opening the port restarts it) needs a moment to answer.
        self.after(2500 if fresh else 0, self._backup_list)

    def _backup_list(self) -> None:
        b = self.backup
        if not b or b["queue"] is not None:
            return
        b["tries"] += 1
        self.status("Asking the board for its runs...")
        self.send("list")
        self.after(6000, self._backup_list_timeout)

    def _backup_list_timeout(self) -> None:
        b = self.backup
        if b and b["queue"] is None:
            if b["tries"] < 2:
                self._backup_list()
            else:
                self._backup_failed("the board didn't list its runs")

    def _backup_next(self) -> None:
        b = self.backup
        if not b:
            return
        if not b["queue"]:
            self.backup = None
            self._lock_flash_buttons(False)
            folder = Path(self.runs_dir_var.get()).expanduser()
            msg = (f"Downloaded {b['saved']} runs to {folder}." if b["saved"]
                   else "No runs to download: all are downloaded already, or the board has none.")
            self.console_note(msg)
            self.status(msg)
            if b["then"]:
                b["then"]()
            return
        run_id = b["queue"].pop(0)
        b["current"] = run_id
        self.download(run_id, plot=False)

    def _backup_failed(self, why: str) -> None:
        b, self.backup = self.backup, None
        if not b:
            return
        self._lock_flash_buttons(False)
        if b["then"]:
            messagebox.showerror("Nothing flashed", f"Couldn't download the board's runs first: {why}.\n\n"
                                 "Untick 'Download the board's runs first' to flash anyway.")
        self.status(f"Downloading every run stopped: {why}.")

    # -- event pump -----------------------------------------------------------

    def _poll(self) -> None:
        try:
            for _ in range(2000):
                self._handle(self.events.get_nowait())
        except queue.Empty:
            pass
        if self.live_dirty and HAVE_MPL and self.nb.index("current") == 0:
            self.live_dirty = False
            self._draw_live()
        self.after(50, self._poll)

    def _handle(self, ev: tuple) -> None:
        kind = ev[0]
        if kind == "text":
            line = ev[1]
            self.track_state(line)
            tag = None
            if line.startswith(("ERROR", "PANIC")):
                tag = "error"
            elif line.startswith("WARNING"):
                tag = "warn"
            elif line.strip() == self.last_sent:
                tag = "cmd"
            self.console_write(line, tag)
        elif kind == "live":
            self.on_live(ev[1])
        elif kind == "runs":
            self.on_runs(*ev[1:])
        elif kind == "dump_begin":
            if self.pending_dump:
                self.pending_dump["begun"] = True
            self.console_note(f"Downloading run {ev[1]}...")
        elif kind == "dump_progress":
            n, total = ev[1], ev[2]
            if total:
                self.dl_progress.configure(value=n / total)
                self.status(f"Downloading... {n} of {total} samples")
        elif kind == "dump_done":
            self.on_dump_done(*ev[1:])
        elif kind == "dump_error":
            self.pending_dump = None
            self.status(f"Download failed: {ev[1]}")
            self.console_write(ev[1], "error")
            if self.backup:
                self._backup_failed(ev[1])
        elif kind == "lost":
            self.disconnect(f"Lost the board ({ev[1]}). Check the cable, then press Rescan and Connect.")
        elif kind == "flash_out":
            self.flash_write(ev[1], ev[2])
        elif kind == "flash_done":
            self.on_flash_done(ev[1])
        elif kind == "board_settings":
            self.on_board_settings(ev[1], ev[2])
        elif kind == "board_firmware":
            self.on_board_firmware(ev[1])
        elif kind == "releases":
            self.on_releases(*ev[1:])
        elif kind == "fw_files":
            self.on_fw_files(*ev[1:])
        elif kind == "installer":
            self.on_installer(*ev[1:])
        elif kind == "update_progress":
            self.status(f"Downloading the update... {ev[1] * 100 // ev[2]}%")

    def status(self, text: str) -> None:
        self.status_var.set(text)

    def _quit(self) -> None:
        if self.flash_proc and not messagebox.askyesno(
            "Flashing in progress",
            "Stopping now can leave the board without working firmware until you flash it again. Quit anyway?",
            icon="warning", default="no",
        ):
            return
        if self.flash_proc:
            self.flash_proc.terminate()
        self._close()

    def _close(self) -> None:
        if self.link:
            self.link.close()
        self.destroy()


def main() -> None:
    App().mainloop()


if __name__ == "__main__":
    main()
