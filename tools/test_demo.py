"""Tests for the demo runs and the orientation view in gui.py.

    uv run --with pytest --with pyserial --with matplotlib pytest tools/
"""

import sys
from pathlib import Path

import numpy as np
import pytest
from matplotlib.figure import Figure

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gui  # noqa: E402
from test_forward import angle_deg, rotation, write_run  # noqa: E402


@pytest.fixture(scope="module")
def demos():
    return gui.demo_runs()


def test_demo_mountings_are_recovered(demos):
    """Each demo run's inferred forward axis is the car's forward axis for the mounting it was made with."""
    for run, (name, angles, _g, loose) in zip(demos, gui.DEMO_RUNS):
        assert run.name == name
        truth = rotation(*angles).T @ np.array([1.0, 0, 0])
        assert run.forward is not None, run.forward_error
        assert angle_deg(run.forward.vector, truth) < 2.0, name
        assert run.forward.confident != loose, name
        assert run.speed_source == ("configured axis" if loose else "inferred axis")


def test_demo_fwd_g_is_zeroed_like_the_firmware(demos):
    """The firmware writes fwd_g with the at-rest reading removed, so it reads ~0 before launch."""
    for run in demos:
        before = run.data["t_s"] < 0
        assert abs(run.data["fwd_g"][before].mean()) < 0.005


def test_demo_passes_stop(demos):
    for run in demos:
        if run.forward.confident:
            assert run.speed_mph.max() > 100
            assert abs(run.speed_mph[-1]) < 3, run.name


def test_heading():
    assert gui.heading_deg(np.array([1.0, 0, 0])) == pytest.approx(0)
    assert gui.heading_deg(np.array([0, 1.0, 0])) == pytest.approx(90)
    assert gui.heading_deg(np.array([-1.0, -0.01, 0])) == pytest.approx(-179.4, abs=0.1)


def test_configured_forward():
    assert list(gui.configured_forward({"forward_axis": "-y"})) == [0, -1, 0]
    assert gui.configured_forward({"forward_axis": "y"}) is None
    assert gui.configured_forward({}) is None


def test_summary_flags_disagreement(tmp_path):
    """Two runs from the same mounting agree; the summary reports how closely."""
    a = gui.load_run_csv(write_run(tmp_path, rotation(20, 0, 0), seed=1)[0])
    (tmp_path / "b").mkdir()
    b = gui.load_run_csv(write_run(tmp_path / "b", rotation(21, 0, 0), seed=2)[0])
    a.name, b.name = "first", "second"
    text = gui.orientation_summary([a, b])
    assert "heading  -20° from +x" in text
    assert "agree within 1°" in text


def test_summary_lists_failures(tmp_path):
    path, _, _ = write_run(tmp_path, rotation(0, 0, 0), profile=lambda t: np.zeros_like(t), lateral=0.0)
    text = gui.orientation_summary([gui.load_run_csv(path)])
    assert "not inferred: too little motion" in text
    assert "agree" not in text


@pytest.mark.parametrize("which", ["none", "demos", "one"])
def test_draw_orientation(demos, which):
    runs = {"none": [], "demos": demos, "one": demos[:1]}[which]
    fig = Figure(layout="constrained")
    gui.draw_orientation(fig, runs)
    fig.canvas.draw()
    assert len(fig.axes) == (1 if not runs else 2)
    if runs:
        labels = fig.axes[1].get_legend_handles_labels()[1]
        assert labels[0].startswith(runs[0].name)
        assert labels[-1] == "configured forward (+x)"


@pytest.mark.parametrize("width", [60, 80, 120])
def test_text_fits_the_width(demos, width):
    """The flagged demo run has the longest lines: nothing passes the width, and no field is split."""
    for text in (gui.orientation_summary(demos, width), *(gui.run_stats(r, width) for r in demos)):
        for line in text.splitlines():
            assert len(line) <= width, line
    loose = gui.orientation_summary(demos, width)
    assert "UNRELIABLE: the sensor rotated during the launch" in " ".join(loose.split())
    assert "fit 100%" in loose  # a short field stays whole


def test_unwrapped_by_default(demos):
    assert len(gui.orientation_summary(demos).splitlines()) == len(demos) + 1


def test_pack_fields():
    assert gui.pack_fields(["aaa", "bbb", "ccc"], 9, first="> ", sep=" ") == "> aaa bbb\n    ccc"
    assert gui.pack_fields(["aaa", "bbb"], None, first="> ", sep=", ") == "> aaa, bbb"
    long = gui.pack_fields(["one two three four five six"], 12, first="  ")
    assert all(len(line) <= 12 for line in long.splitlines())
    assert long.split() == "one two three four five six".split()


def test_elevation(demos):
    """The canted demo board's forward axis leaves the sensor's x-y plane by as much as its mounting says."""
    i = next(i for i, (name, *_rest) in enumerate(gui.DEMO_RUNS) if "canted" in name)
    canted, angles = demos[i], gui.DEMO_RUNS[i][1]
    truth = rotation(*angles).T @ np.array([1.0, 0, 0])
    expected = np.degrees(np.arcsin(truth[2]))  # 46°: pitch 50° after a 20° yaw
    assert expected > 40
    assert gui.elevation_deg(canted.forward.vector) == pytest.approx(expected, abs=1)
    assert f"elevation {round(expected):+3d}°" in gui.orientation_summary([canted])
    fig = Figure(layout="constrained")
    gui.draw_orientation(fig, [canted])
    assert "out of plane" in fig.axes[1].get_legend_handles_labels()[1][0]
