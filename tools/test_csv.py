"""Tests for reading run CSVs (format 2 with header sections, and format 1)
and for following a dump from the board, in gui.py.

    uv run --with pytest --with pyserial --with matplotlib pytest tools/
"""

import csv
import queue
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gui  # noqa: E402

RATE = 200
COLUMNS = "t_s,ax_g,ay_g,az_g,gx_dps,gy_dps,gz_dps,fwd_g"


def sample_rows(rate: int = RATE) -> list[str]:
    """1 s at rest, then a 0.8 g push along +x for 5 s."""
    rows = []
    for i in range(-rate, 5 * rate):
        a = 0.8 if i >= 0 else 0.0
        rows.append(f"{i / rate:.4f},{a:.4f},0.0000,1.0000,0.00,0.00,0.00,{a:.4f}")
    return rows


def format2(extra_config: list[str] = (), extra_sections: list[str] = ()) -> list[str]:
    """A dump as the firmware prints it now (between the === lines)."""
    return [
        "# acc3l3rator run format=2",
        "# [config]",
        f"# sample_rate_hz={RATE}",
        *extra_config,
        "# [run]",
        "# run_id=7",
        f"# samples={6 * RATE}",
        f"# trigger_index={RATE}",
        "# forward_axis=+x",
        "# bias_g=0.0000,0.0000,1.0000",
        "# gaps=0",
        *extra_sections,
        "# [data]",
        COLUMNS,
        *sample_rows(),
    ]


def write(tmp_path: Path, lines: list[str]) -> Path:
    path = tmp_path / "run.csv"
    path.write_text("\n".join(lines) + "\n")
    return path


def test_format2_sections(tmp_path):
    run = gui.load_run_csv(write(tmp_path, format2()))
    assert run.config == {"sample_rate_hz": "200"}
    assert run.meta["run_id"] == "7" and run.meta["format"] == "2"
    assert run.name == "run 7"
    assert len(run.data["t_s"]) == 6 * RATE
    assert run.forward is not None and run.forward.confident
    assert "recorded at 200 Hz" in gui.run_stats(run)


def test_format1_still_reads(tmp_path):
    lines = [
        "# run_id=1 sample_rate_hz=250 samples=1500 trigger_index=250 forward_axis=+x "
        "bias_g=0.0000,0.0000,1.0000 gaps=0",
        COLUMNS,
        *sample_rows(250),
    ]
    run = gui.load_run_csv(write(tmp_path, lines))
    assert run.config == {"sample_rate_hz": "250"}
    assert run.meta["trigger_index"] == "250"
    assert "recorded at 250 Hz" in gui.run_stats(run)


def test_unknown_settings_and_sections_are_kept_not_fatal(tmp_path):
    """Newer firmware may add settings (gyro on/off...) and sections."""
    lines = format2(extra_config=["# gyro=off", "# accel_range_g=8"],
                    extra_sections=["# [wheel]", "# pulses_per_rev=48"])
    run = gui.load_run_csv(write(tmp_path, lines))
    assert run.config == {"sample_rate_hz": "200", "gyro": "off", "accel_range_g": "8"}
    assert gui.describe_config(run.config) == ["recorded at 200 Hz", "gyro=off", "accel_range_g=8"]
    assert run.meta["pulses_per_rev"] == "48"
    assert run.forward is not None


def test_spreadsheet_style_reader_skips_the_header(tmp_path):
    """capture.py's plot (and any CSV tool told to skip # lines) sees plain columns."""
    path = write(tmp_path, format2())
    with open(path) as f:
        rows = list(csv.DictReader(line for line in f if not line.startswith("#")))
    assert len(rows) == 6 * RATE and rows[0]["t_s"] == "-1.0000"


def test_dump_progress_keeps_its_total():
    """With one key per line, the lines after `samples=` must not reset the total."""
    link = gui.Link.__new__(gui.Link)  # no serial port
    link.events, link.expect_dump, link._dump, link._runs = queue.Queue(), True, None, []
    for line in ["=== BEGIN RUN 7", *format2(), "=== END RUN 7 checksum=ok"]:
        link._line(line)
    events = []
    while not link.events.empty():
        events.append(link.events.get())
    progress = [e for e in events if e[0] == "dump_progress"]
    assert progress and all(total == 6 * RATE for _k, _n, total in progress)
    done = next(e for e in events if e[0] == "dump_done")
    assert done[1] == 7 and done[2][0] == "# acc3l3rator run format=2"


def test_demo_runs_match_the_firmware():
    run = gui.demo_runs()[0]
    assert run.config == {"sample_rate_hz": "200"}
    assert np.isclose(run.data["t_s"][-1], 59 - 1 / RATE)
