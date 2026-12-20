"""Tests for forward-axis inference in gui.py, on synthetic runs where the
true mounting is known.

    uv run --with pytest --with pyserial --with matplotlib pytest tools/test_forward.py
"""

import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gui  # noqa: E402

RATE = 250


def rotation(yaw_deg: float, pitch_deg: float, roll_deg: float) -> np.ndarray:
    """Sensor axes expressed in car axes (car: x forward, y left, z up)."""
    y, p, r = np.radians([yaw_deg, pitch_deg, roll_deg])
    rz = np.array([[np.cos(y), -np.sin(y), 0], [np.sin(y), np.cos(y), 0], [0, 0, 1]])
    ry = np.array([[np.cos(p), 0, np.sin(p)], [0, 1, 0], [-np.sin(p), 0, np.cos(p)]])
    rx = np.array([[1, 0, 0], [0, np.cos(r), -np.sin(r)], [0, np.sin(r), np.cos(r)]])
    return rz @ ry @ rx


def drag_profile(t: np.ndarray) -> np.ndarray:
    """Forward acceleration (g): a launch that fades, a coast, then braking."""
    a = np.where(t >= 0, 0.9 * np.exp(-t / 3.0), 0.0)
    a = np.where(t > 9, 0.0, a)
    return np.where((t > 10) & (t < 13), -0.7, a)


def write_run(tmp_path: Path, rot: np.ndarray, *, lateral: float = 0.03, noise: float = 0.01,
              profile=drag_profile, seed: int = 1) -> tuple[Path, np.ndarray, np.ndarray]:
    """Writes a run CSV in the logger's format. Returns the path, the true
    forward direction in sensor axes, and the true forward acceleration."""
    rng = np.random.default_rng(seed)
    t = np.arange(-RATE, 39 * RATE) / RATE
    fwd = profile(t)
    side = lateral * np.sin(2 * np.pi * 0.3 * t) * (t >= 0)
    car = np.column_stack([fwd, side, np.ones_like(t)])  # specific force: +1 g up
    sensor = car @ rot + rng.normal(0, noise, (len(t), 3))  # rot.T @ v, row-wise
    path = tmp_path / "run_test.csv"
    lines = [
        f"# run_id=9 sample_rate_hz={RATE} samples={len(t)} trigger_index={RATE} forward_axis=+x "
        "bias_g=0,0,1 gaps=0",
        "t_s,ax_g,ay_g,az_g,gx_dps,gy_dps,gz_dps,fwd_g",
    ]
    for ti, (ax, ay, az) in zip(t, sensor):
        lines.append(f"{ti:.4f},{ax:.4f},{ay:.4f},{az:.4f},0,0,0,{ax:.4f}")
    path.write_text("\n".join(lines) + "\n")
    return path, rot.T @ np.array([1.0, 0, 0]), fwd


def angle_deg(a: np.ndarray, b: np.ndarray) -> float:
    return float(np.degrees(np.arccos(np.clip(a @ b / np.linalg.norm(a) / np.linalg.norm(b), -1, 1))))


@pytest.mark.parametrize("yaw, pitch, roll", [
    (0, 0, 0), (25, 0, 0), (-40, 6, -4), (90, 0, 0), (160, 3, 8),
    # Canted: forward leaves the sensor's x-y plane.
    (0, 45, 0), (30, 60, 20), (-120, 50, -70),
    # On its edge (forward along y, z horizontal), standing up (forward along z), upside down.
    (0, 0, 90), (0, 90, 0), (0, 0, 180),
])
def test_recovers_mounting(tmp_path, yaw, pitch, roll):
    path, truth, fwd = write_run(tmp_path, rotation(yaw, pitch, roll))
    run = gui.load_run_csv(path)
    f = run.forward
    assert f is not None, run.forward_error
    assert angle_deg(f.vector, truth) < 1.0
    assert f.confident and f.fit > 0.95
    assert f.off_deg == pytest.approx(angle_deg(truth, np.array([1.0, 0, 0])), abs=1.0)
    # The acceleration along the inferred axis matches the true forward acceleration.
    assert np.sqrt(np.mean((f.accel - fwd) ** 2)) < 0.02
    assert run.speed_source == "inferred axis"


def test_launch_sets_the_sign(tmp_path):
    """The board mounted backwards: forward is -x, and the launch still reads positive."""
    path, truth, _ = write_run(tmp_path, rotation(180, 0, 0))
    f = gui.load_run_csv(path).forward
    assert angle_deg(f.vector, truth) < 1.0
    assert f.vector[0] < -0.99
    assert f.smooth[(np.arange(len(f.smooth)) > RATE + 10)][:100].mean() > 0.5


def test_speed_uses_inferred_axis(tmp_path):
    """Askew by 35°, the configured axis sees cos(35°) of the push; the inferred one sees all of it."""
    rot = rotation(35, 0, 0)
    path, _, fwd = write_run(tmp_path, rot, noise=0.0, lateral=0.0)
    run = gui.load_run_csv(path)
    t = run.data["t_s"]
    keep = t >= 0
    true_v = np.cumsum(fwd[keep]) / RATE * gui.G * gui.MPH_PER_MPS
    assert run.speed_mph.max() == pytest.approx(true_v.max(), rel=0.02)


def test_turn_after_the_pass_is_ignored(tmp_path):
    """A 0.6 g turn-off for 12 s after the pass outweighs launch and braking, but must not win."""
    rot = rotation(30, 0, 0)
    path, truth, _ = write_run(tmp_path, rot)
    text = path.read_text().splitlines()
    out = text[:2]
    for line in text[2:]:
        v = line.split(",")
        ti = float(v[0])
        if 14 <= ti < 26:
            push = rot.T @ np.array([0, 0.6, 0])  # leftward, in sensor axes
            for i in range(3):
                v[1 + i] = f"{float(v[1 + i]) + push[i]:.4f}"
        out.append(",".join(v))
    path.write_text("\n".join(out) + "\n")
    f = gui.load_run_csv(path).forward
    assert angle_deg(f.vector, truth) < 1.0 and f.confident


def test_sideways_motion_is_flagged(tmp_path):
    """As much sideways as forward motion during the launch: ambiguous, not relied on."""
    path, _, _ = write_run(tmp_path, rotation(0, 0, 0), lateral=0.9)
    run = gui.load_run_csv(path)
    assert run.forward is not None and not run.forward.confident
    assert run.speed_source == "configured axis"


def test_no_motion_is_an_error(tmp_path):
    path, _, _ = write_run(tmp_path, rotation(20, 0, 0), profile=lambda t: np.zeros_like(t), lateral=0.0)
    run = gui.load_run_csv(path)
    assert run.forward is None
    assert "too little motion" in run.forward_error
    assert run.speed_source == "configured axis"


def test_rotating_sensor_is_flagged(tmp_path):
    """A loose or hand-held sensor turning at ~40°/s: gravity leaks in, so the axis is not relied on."""
    path, _, _ = write_run(tmp_path, rotation(10, 0, 0))
    text = path.read_text().splitlines()
    out = text[:2]
    for line in text[2:]:
        v = line.split(",")
        ti = float(v[0])
        if 0 <= ti < 4:
            v[4] = f"{40 * np.sin(2 * np.pi * ti) * np.sqrt(2):.2f}"
        out.append(",".join(v))
    path.write_text("\n".join(out) + "\n")
    run = gui.load_run_csv(path)
    assert run.forward is not None and not run.forward.confident
    assert "rotated" in run.forward.doubt
    assert run.speed_source == "configured axis"


def test_steady_mount_is_trusted(tmp_path):
    """Small gyro noise and a constant gyro offset are not rotation."""
    path, _, _ = write_run(tmp_path, rotation(10, 0, 0))
    rng = np.random.default_rng(3)
    text = path.read_text().splitlines()
    out = text[:2]
    for line in text[2:]:
        v = line.split(",")
        v[4], v[5], v[6] = (f"{-1.2 + rng.normal(0, 1.5):.2f}", f"{0.4 + rng.normal(0, 1.5):.2f}",
                            f"{rng.normal(0, 1.5):.2f}")
        out.append(",".join(v))
    path.write_text("\n".join(out) + "\n")
    f = gui.load_run_csv(path).forward
    assert f.confident, f.doubt
    assert f.rotation_dps < 5


def test_stats_report_the_inferred_peaks(tmp_path):
    """Askew by 35°, the reported peaks are the car's, not cos(35°) of them."""
    path, _, _ = write_run(tmp_path, rotation(35, 0, 0), noise=0.0, lateral=0.0)
    stats = gui.run_stats(gui.load_run_csv(path))
    peak = float(stats.split("peak ")[1].split(" g")[0])
    braking = float(stats.split("peak braking ")[1].split(" g")[0])
    assert peak == pytest.approx(0.9, abs=0.03)
    assert braking == pytest.approx(-0.7, abs=0.01)
