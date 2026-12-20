"""Tests for reading the board's live readout and trigger settings in gui.py.

    uv run --with pytest --with pyserial --with matplotlib pytest tools/
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gui  # noqa: E402

OLD = "fwd +0.012 g | accel x +0.012 y -0.020 z +1.003 g | gyro x +0.4 y -1.2 z +0.0 dps"
NEW = OLD + " | horiz 0.023 g"


def test_live_line_from_new_firmware():
    v = [float(x) for x in gui.LIVE_RE.search(NEW).groups()]
    assert v == [0.012, 0.012, -0.020, 1.003, 0.4, -1.2, 0.0, 0.023]


def test_live_line_from_older_firmware():
    assert gui.LIVE_RE.search(OLD).groups()[-1] is None


def test_trigger_mode():
    new = gui.TRIGGER_RE.search("Sample rate 250 Hz, forward axis +x, trigger 0.25 g horizontal for 80 ms.")
    assert new.groups() == ("0.25", "horizontal")
    old = gui.TRIGGER_RE.search("Sample rate 250 Hz, forward axis +x, trigger 0.25 g for 80 ms.")
    assert old.groups() == ("0.25", None)
