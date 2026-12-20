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
import threading
import time
import tkinter as tk
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from tkinter import filedialog, font as tkfont, messagebox, scrolledtext, ttk


def _point_tk_at_its_library() -> None:
    """Python builds that bundle Tcl/Tk (python-build-standalone, which uv and
    mise install) can't find it from inside a virtualenv, such as the one
    `uv run` makes. Point Tk at the base install's copy."""
    if "TCL_LIBRARY" in os.environ:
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
    from matplotlib.figure import Figure

    HAVE_MPL = True
except ImportError:
    HAVE_MPL = False

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ELF = ROOT / "target" / "riscv32imc-unknown-none-elf" / "release" / "acc3l3rator"
PARTITIONS = ROOT / "partitions.csv"
RUNS_DIR = ROOT / "runs"

ESPRESSIF_VID = 0x303A
BAUD = 115200
G = 9.80665
MPH_PER_MPS = 2.236936
FT_PER_M = 3.28084
LIVE_SECONDS = 20

NUM = r"([-+]?\d+(?:\.\d+)?)"
LIVE_RE = re.compile(
    rf"fwd\s*{NUM} g \| accel x\s*{NUM} y\s*{NUM} z\s*{NUM} g \| gyro x\s*{NUM} y\s*{NUM} z\s*{NUM} dps"
)
RUN_RE = re.compile(r"run\s+(\d+): ([\d.]+) s after launch, (\d+) Hz, (\d+) gaps \(slot (\d+)\)")
SLOTS_RE = re.compile(r"(\d+) of (\d+) run slots used")
STATUS_RE = re.compile(r"Status: (\w+)")
TRIGGER_RE = re.compile(r"trigger ([\d.]+) g")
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
                    dump["total"] = int(meta.get("samples", 0) or 0)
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
            put(("live", tuple(float(v) for v in m.groups())))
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
        put(("text", line))


def parse_meta(line: str) -> dict:
    return dict(kv.split("=", 1) for kv in line.lstrip("#").split() if "=" in kv)


def find_tool(name: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    exe = name + (".exe" if os.name == "nt" else "")
    candidate = Path.home() / ".cargo" / "bin" / exe
    return str(candidate) if candidate.exists() else None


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
    forward: ForwardFit | None = None
    forward_error: str = ""
    speed_source: str = ""  # which acceleration the speed estimate integrates
    t_pos: object = None  # t >= 0
    speed_mph: object = None
    dist_ft: object = None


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
    axis = run.meta.get("forward_axis", "")
    if len(axis) == 2 and axis[1] in "xyz":
        configured = np.zeros(3)
        configured["xyz".index(axis[1])] = -1.0 if axis[0] == "-" else 1.0
        off_deg = float(np.degrees(np.arccos(np.clip(forward @ configured, -1, 1))))
    tilt_deg = float(np.degrees(np.arccos(min(1.0, abs(up[2])))))
    rotation_dps = 0.0
    if all(c in d for c in ("gx_dps", "gy_dps", "gz_dps")):
        gyro = np.column_stack([d["gx_dps"], d["gy_dps"], d["gz_dps"]])
        still = gyro[rest].mean(axis=0) if rest.sum() >= 25 else 0.0  # gyro offset
        rotation_dps = float(np.sqrt(np.mean(np.sum((gyro[in_fit] - still) ** 2, axis=1))))
    return ForwardFit(forward, gravity, fit, along, smooth, off_deg, tilt_deg, rotation_dps)


def load_run_csv(path: Path) -> Run:
    meta: dict = {}
    cols: list[str] | None = None
    rows: list[list[float]] = []
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("==="):
                continue
            if line.startswith("#"):
                meta.update(parse_meta(line))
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
    arr = np.array(rows)
    data = {c: arr[:, i] for i, c in enumerate(cols)}
    name = f"run {meta['run_id']}" if "run_id" in meta else path.stem
    run = Run(name, path, meta, data)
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


def run_stats(run: Run) -> str:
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
    gaps = run.meta.get("gaps")
    if gaps and gaps != "0":
        parts.append(f"WARNING: {gaps} missed-sample gaps")
    lines = [f"{run.name}:  " + "   ·   ".join(parts)]
    f = run.forward
    if f is not None:
        note = "" if f.confident else f"\n    not relied on: {f.doubt} Speed uses the configured axis."
        lines.append(f"    {f.describe()}, sensor tilted {f.tilt_deg:.0f}° from level{note}")
    elif run.forward_error:
        lines.append(f"    forward axis not inferred: {run.forward_error}")
    return "\n".join(lines)


def unique_path(folder: Path, stem: str, content: str) -> Path:
    """`stem.csv` in folder, or the same file if it already holds this
    content, or `stem_2.csv`, `stem_3.csv`... so nothing is overwritten."""
    n = 1
    while True:
        path = folder / (f"{stem}.csv" if n == 1 else f"{stem}_{n}.csv")
        if not path.exists():
            return path
        try:
            if path.read_text() == content:
                return path
        except OSError:
            pass
        n += 1


# ---------------------------------------------------------------------------
# The window


class App(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("acc3l3rator")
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
        self.pending_dump: dict | None = None
        self.downloaded: dict[int, Path] = {}
        self.runs: list[Run] = []
        self.flash_proc: subprocess.Popen | None = None
        self.last_sent = ""
        self.link_widgets: list[ttk.Widget] = []

        self._style()
        self._build_topbar()
        self.nb = ttk.Notebook(self)
        self.nb.pack(fill="both", expand=True, padx=10, pady=(0, 6))
        self._build_monitor()
        self._build_runs()
        self._build_plot()
        self._build_flash()
        self.status_var = tk.StringVar(value="Pick the board's port and press Connect.")
        ttk.Label(self, textvariable=self.status_var, style="Hint.TLabel").pack(
            fill="x", padx=12, pady=(0, 8)
        )

        self.refresh_ports(auto=True)
        self._set_connected(False)
        self.protocol("WM_DELETE_WINDOW", self._quit)
        self.after(50, self._poll)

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

    # -- top bar --------------------------------------------------------------

    def _build_topbar(self) -> None:
        bar = ttk.Frame(self, padding=(10, 10, 10, 8))
        bar.pack(fill="x")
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
        ttk.Label(right, text="forward").grid(row=0, column=0, sticky="w")
        ttk.Label(right, textvariable=self.fwd_var, font=self.font_big).grid(row=1, column=0, sticky="w")
        self.axes_var = tk.StringVar(value="accel  x -   y -   z -  g\ngyro   x -   y -   z -  °/s")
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
        # Forward only: it is what triggers a run, and the other axes (z sits
        # at 1 g) would stretch the scale until it looks flat.
        limit = max(0.5, self.trigger_g * 2)
        if self.live:
            t0 = self.live[-1][0]
            t = [s[0] - t0 for s in self.live]
            fwd = [s[1] for s in self.live]
            ax.plot(t, fwd, color="#1565c0", lw=1.4, label="forward")
            limit = max(limit, max(abs(v) for v in fwd) * 1.15)
        ax.axhline(self.trigger_g, color="#2e7d32", ls="--", lw=0.8, label="launch trigger")
        ax.axhline(0, color="#999999", lw=0.5)
        ax.set_xlim(-LIVE_SECONDS, 0)
        ax.set_ylim(-limit, limit)
        ax.set_xlabel("seconds ago", fontsize=8)
        ax.set_ylabel("forward (g)", fontsize=8)
        ax.tick_params(labelsize=8)
        ax.grid(alpha=0.25)
        if self.live:
            ax.legend(fontsize=7, loc="upper left")
        else:
            ax.text(-LIVE_SECONDS / 2, limit / 2, "Start live readout to see the sensor",
                    ha="center", va="center", color="#888888", fontsize=9)
        self.live_canvas.draw_idle()

    def on_live(self, v: tuple) -> None:
        fwd, ax_, ay, az, gx, gy, gz = v
        self.fwd_var.set(f"{fwd:+.3f} g")
        self.axes_var.set(
            f"accel  x {ax_:+.3f}  y {ay:+.3f}  z {az:+.3f}  g\n"
            f"gyro   x {gx:+6.1f}  y {gy:+6.1f}  z {gz:+6.1f}  °/s"
        )
        self.live.append((time.monotonic(), fwd, ax_, ay, az))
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
        d = filedialog.askdirectory(initialdir=self.runs_dir_var.get() or str(ROOT))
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

    def on_dump_done(self, run_id: int, lines: list[str], end_line: str) -> None:
        p = self.pending_dump or {"plot": False}
        self.pending_dump = None
        self.dl_progress.configure(value=1)
        content = "\n".join(lines) + "\n"
        folder = Path(self.runs_dir_var.get()).expanduser()
        try:
            folder.mkdir(parents=True, exist_ok=True)
            path = unique_path(folder, f"run_{run_id}", content)
            path.write_text(content)
        except OSError as e:
            messagebox.showerror("Couldn't save the run", str(e))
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
        if not HAVE_MPL:
            ttk.Label(tab, text="Plotting needs matplotlib: pip install matplotlib").pack(pady=40)
            return
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(2, weight=1)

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

        frame = ttk.Frame(tab)
        frame.grid(row=2, column=0, sticky="nsew")
        self.fig = Figure(figsize=(8, 5), dpi=100, layout="constrained")
        self.canvas = FigureCanvasTkAgg(self.fig, master=frame)
        self.toolbar = NavigationToolbar2Tk(self.canvas, frame, pack_toolbar=False)
        self.canvas.get_tk_widget().pack(side="top", fill="both", expand=True)

        self.stats_var = tk.StringVar(value="")
        ttk.Label(tab, textvariable=self.stats_var, font=self.font_mono, justify="left").grid(
            row=3, column=0, sticky="w", pady=(6, 0)
        )
        ttk.Label(
            tab,
            text="Speed, 60 ft and 1/8 mile are estimates from integrating forward acceleration; "
            "small errors add up over a run.",
            style="Hint.TLabel",
        ).grid(row=4, column=0, sticky="w")
        self.redraw_plot()

    def _view_mode(self, mode: str) -> None:
        """Toggles pan or zoom, like matplotlib's own toolbar buttons."""
        getattr(self.toolbar, mode)()
        hint = {"pan/zoom": "Pan: drag the plot. Right-drag to stretch.",
                "zoom rect": "Zoom: drag a box around what to see."}
        self.view_mode_var.set(hint.get(str(self.toolbar.mode), ""))

    def _open_dialog(self) -> None:
        initial = self.runs_dir_var.get() if Path(self.runs_dir_var.get()).is_dir() else str(ROOT)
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
        if overlay is None:
            overlay = self.overlay_var.get()
        if not overlay:
            self.runs.clear()
        self.runs = [r for r in self.runs if r.path != run.path] + [run]
        names = [r.name for r in self.runs]
        if names.count(run.name) > 1:
            run.name = path.stem
        self.redraw_plot()
        if switch:
            self.nb.select(2)

    def _clear_plot(self) -> None:
        self.runs.clear()
        self.redraw_plot()

    def redraw_plot(self) -> None:
        if not HAVE_MPL:
            return
        self.fig.clear()
        chosen = [k for k, v in self.series_vars.items() if v.get()]
        groups: dict[str, list[str]] = {}
        for k in chosen:
            groups.setdefault(SERIES[k][1], []).append(k)
        if not self.runs or not groups:
            ax = self.fig.add_subplot()
            ax.set_axis_off()
            ax.text(0.5, 0.5, "Download a run, or open a CSV, to plot it." if not self.runs
                    else "Pick something to plot above.", ha="center", va="center", color="#888888")
            self.stats_var.set("")
            self.canvas.draw_idle()
            return
        axes = self.fig.subplots(len(groups), 1, sharex=True, squeeze=False)[:, 0]
        many = len(self.runs) > 1
        for ax, (group, keys) in zip(axes, groups.items()):
            for run in self.runs:
                for k in keys:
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
                    if many:
                        label = f"{run.name} · {label}"
                    width = 1.1 if k in ("fwd_g", "speed") else 0.7
                    ax.plot(x, y, lw=width, label=label)
            ax.axvline(0, color="#999999", ls="--", lw=0.7)
            ax.axhline(0, color="#bbbbbb", lw=0.5)
            ax.set_ylabel(GROUP_LABELS[group])
            ax.grid(alpha=0.25)
            if ax.lines:
                ax.legend(fontsize=8, loc="upper right")
            elif group == "inferred":
                why = "; ".join(f"{r.name}: {r.forward_error}" for r in self.runs if r.forward_error)
                ax.text(0.5, 0.5, f"Can't infer the forward axis ({why})." if why else "",
                        transform=ax.transAxes, ha="center", va="center", color="#888888", fontsize=9)
        axes[-1].set_xlabel("time from launch (s)")
        title = ", ".join(r.name for r in self.runs)
        axes[0].set_title(title, fontsize=10, loc="left")
        self.canvas.draw_idle()
        self.toolbar.update()
        self.stats_var.set("\n".join(run_stats(r) for r in self.runs))

    @staticmethod
    def _plot_inferred(ax, run: Run, many: bool) -> None:
        """Acceleration along the inferred forward axis: green where the car
        speeds up, red where it slows down."""
        f = run.forward
        if f is None:
            return
        t = run.data["t_s"]
        if many:
            ax.plot(t, f.smooth, lw=1.1, label=f"{run.name} · inferred forward")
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

    # -- Flash tab ------------------------------------------------------------

    def _build_flash(self) -> None:
        tab = ttk.Frame(self.nb, padding=8)
        self.nb.add(tab, text="Flash")
        tab.columnconfigure(1, weight=1)
        tab.rowconfigure(5, weight=1)

        ttk.Label(tab, text="Firmware (ELF)").grid(row=0, column=0, sticky="w")
        self.elf_var = tk.StringVar(value=str(DEFAULT_ELF))
        ttk.Entry(tab, textvariable=self.elf_var).grid(row=0, column=1, sticky="ew", padx=6)
        ttk.Button(tab, text="Browse...", command=self._pick_elf).grid(row=0, column=2)

        self.build_var = tk.BooleanVar(value=(ROOT / "Cargo.toml").exists())
        ttk.Checkbutton(tab, text="Build first (cargo build --release)", variable=self.build_var).grid(
            row=1, column=1, sticky="w", pady=(6, 0)
        )
        self.reconnect_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(tab, text="Connect to the board afterwards", variable=self.reconnect_var).grid(
            row=2, column=1, sticky="w"
        )
        self.flash_btn = ttk.Button(tab, text="Flash board", command=self.flash)
        self.flash_btn.grid(row=3, column=1, sticky="w", pady=8)
        ttk.Label(
            tab,
            text=f"Flashes with {PARTITIONS.name}, which keeps the partition that stores runs. "
            "Runs already on the board survive reflashing.",
            style="Hint.TLabel",
        ).grid(row=4, column=0, columnspan=3, sticky="w")

        self.flash_log = scrolledtext.ScrolledText(
            tab, font=self.font_mono, state="disabled", height=10, relief="flat",
            background="#fbfbfa", borderwidth=1,
        )
        self.flash_log.grid(row=5, column=0, columnspan=3, sticky="nsew", pady=(8, 0))
        self.flash_log.tag_configure("error", foreground="#b00020")
        self.flash_log.tag_configure("ok", foreground="#2e7d32")
        self.flash_log.tag_configure("cmd", foreground="#1565c0")

    def _pick_elf(self) -> None:
        p = filedialog.askopenfilename(initialdir=str(Path(self.elf_var.get()).parent))
        if p:
            self.elf_var.set(p)

    def flash_write(self, line: str, tag: str | None = None) -> None:
        log = self.flash_log
        log.configure(state="normal")
        log.insert("end", line + "\n", tag or ())
        log.configure(state="disabled")
        log.see("end")

    def flash(self) -> None:
        if self.flash_proc:
            return
        p = self.selected_port()
        if p is None:
            messagebox.showwarning("No port", "No board found. Plug it in (with a data cable) and press Rescan.")
            return
        espflash = find_tool("espflash")
        if not espflash:
            messagebox.showerror("espflash not found", "Install it with:\n\ncargo install espflash")
            return
        steps = []
        if self.build_var.get():
            cargo = find_tool("cargo")
            if not cargo:
                messagebox.showerror("cargo not found", "Install Rust (rustup.rs), or untick 'Build first'.")
                return
            steps.append([cargo, "build", "--release"])
        elf = self.elf_var.get()
        if not self.build_var.get() and not Path(elf).is_file():
            messagebox.showerror("No firmware", f"{elf} doesn't exist. Build it first.")
            return
        steps.append([espflash, "flash", "--chip", "esp32c3", "--partition-table", str(PARTITIONS),
                      "--port", p.device, "--non-interactive", elf])

        self.reconnect_serial = p.serial_number if (self.reconnect_var.get() or self.link) else None
        if self.link:
            self.disconnect("Disconnected for flashing.")
        self.flash_btn.state(["disabled"])
        self.connect_btn.state(["disabled"])
        self.flash_log.configure(state="normal")
        self.flash_log.delete("1.0", "end")
        self.flash_log.configure(state="disabled")
        self.status("Flashing... don't unplug the board.")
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
                                        stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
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
        self.flash_btn.state(["!disabled"])
        self.connect_btn.state(["!disabled"])
        if error:
            self.flash_write(f"Failed: {error}", "error")
            self.status(f"Flashing failed: {error}. See the Flash tab.")
            self.set_state("flash failed")
            return
        self.flash_write("Done. The board restarted with the new firmware.", "ok")
        self.status("Flashed. The board restarted with the new firmware.")
        self.set_state("not connected")
        serial_no = self.reconnect_serial
        if serial_no and self.reconnect_var.get():
            def reconnect():
                self.refresh_ports(prefer_serial=serial_no)
                if self.connect():
                    self.nb.select(0)
            self.after(1500, reconnect)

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
        elif kind == "lost":
            self.disconnect(f"Lost the board ({ev[1]}). Check the cable, then press Rescan and Connect.")
        elif kind == "flash_out":
            self.flash_write(ev[1], ev[2])
        elif kind == "flash_done":
            self.on_flash_done(ev[1])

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
        if self.link:
            self.link.close()
        self.destroy()


def main() -> None:
    App().mainloop()


if __name__ == "__main__":
    main()
