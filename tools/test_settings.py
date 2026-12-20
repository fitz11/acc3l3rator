"""Tests for the board settings in gui.py: checking, the settings file, the
board's settings line, and that the GUI's limits match the firmware's.

    uv run --with pytest --with pyserial --with matplotlib pytest tools/
"""

import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gui  # noqa: E402

FIRMWARE = (gui.ROOT / "src" / "settings.rs").read_text()


def test_defaults_are_valid_and_round_trip():
    values, errors = gui.check_settings(gui.DEFAULT_SETTINGS)
    assert errors == {} and values == gui.DEFAULT_SETTINGS
    found, notes = gui.parse_settings_text(gui.settings_text(values))
    assert notes == []
    again, errors = gui.check_settings(found)
    assert errors == {} and again == values


def test_text_values_from_the_form():
    raw = {k: str(v) for k, v in gui.DEFAULT_SETTINGS.items()} | {
        "sample_rate_hz": "100", "trigger_threshold_g": " 0.40 ", "run_samples": "6000"}
    values, errors = gui.check_settings(raw)
    assert errors == {}
    assert values["sample_rate_hz"] == 100 and values["trigger_threshold_g"] == 0.4
    assert "trigger_threshold_g=0.4\n" in gui.settings_text(values)


@pytest.mark.parametrize("key, value, why", [
    ("sample_rate_hz", "1000", "must be 100, 125, 200 or 250"),
    ("accel_range_g", "3", "must be 2, 4, 8 or 16"),
    ("run_samples", "50000", "must be 1000 to 12000"),
    ("run_samples", "lots", "not a whole number"),
    ("trigger_mode", "sideways", "must be horizontal or forward"),
    ("trigger_threshold_g", "0.01", "must be 0.05 to 2.0"),
    ("trigger_hold_ms", "5", "must be 10 to 1000"),
    ("forward_axis", "x", "must be like +x or -z"),
    ("led_brightness", "0", "must be 10 to 255"),
])
def test_out_of_range(key, value, why):
    _values, errors = gui.check_settings(gui.DEFAULT_SETTINGS | {key: value})
    assert errors == {key: why}


def test_values_that_depend_on_others():
    _v, errors = gui.check_settings(gui.DEFAULT_SETTINGS | {"run_samples": 1000, "pre_trigger_samples": 600})
    assert errors == {"pre_trigger_samples": "at most half the samples per run"}
    _v, errors = gui.check_settings(gui.DEFAULT_SETTINGS | {"accel_range_g": 2, "trigger_threshold_g": 1.5})
    assert errors == {"trigger_threshold_g": "at most half the accelerometer range"}


def test_run_timing():
    text = gui.run_timing(gui.DEFAULT_SETTINGS)
    assert text.startswith("A run is 60.0 s: 1.0 s before launch, 59.0 s after")
    slow = gui.DEFAULT_SETTINGS | {"sample_rate_hz": 100}
    assert gui.run_timing(slow).startswith("A run is 120.0 s: 2.0 s before launch")


def test_settings_file_notes():
    found, notes = gui.parse_settings_text("# hi\nsample_rate_hz = 125\ncolour=blue\nnonsense\n")
    assert found == {"sample_rate_hz": "125"}
    assert notes == ["ignored unknown setting `colour`", "ignored `nonsense` (not key=value)"]


def test_settings_partition_offset():
    assert gui.partition_offset(gui.PARTITIONS, "config") == 0xE000
    assert gui.partition_offset(gui.PARTITIONS, "runlog") == 0x110000
    with pytest.raises(ValueError):
        gui.partition_offset(gui.PARTITIONS, "nope")


def test_board_settings_line():
    line = ("Settings (config partition): sample_rate_hz=125 accel_range_g=4 run_samples=8000 "
            "pre_trigger_samples=125 trigger_mode=forward trigger_threshold_g=0.3 trigger_hold_ms=60 "
            "forward_axis=-y led_brightness=40")
    m = gui.SETTINGS_RE.match(line)
    assert m.group(1) == "config partition"
    found = gui.parse_meta(m.group(2))
    values, errors = gui.check_settings(found)
    assert errors == {} and values["forward_axis"] == "-y" and values["trigger_threshold_g"] == 0.3
    assert gui.SETTINGS_RE.match("Settings (defaults: no settings written): sample_rate_hz=200").group(1) \
        == "defaults: no settings written"


def firmware_const(name: str) -> str:
    m = re.search(rf"pub const {name}: [^=]+= (.+?);", FIRMWARE)
    assert m, name
    return m.group(1).replace("_", "")


def test_limits_match_the_firmware():
    assert firmware_const("SAMPLE_RATES") == "[" + ", ".join(map(str, gui.SAMPLE_RATES)) + "]"
    assert firmware_const("ACCEL_RANGES_G") == "[" + ", ".join(map(str, gui.ACCEL_RANGES_G)) + "]"
    assert (int(firmware_const("RUN_SAMPLES_MIN")), int(firmware_const("RUN_SAMPLES_MAX"))) \
        == gui.RUN_SAMPLES_LIMITS
    assert (float(firmware_const("TRIGGER_THRESHOLD_MIN_G")), float(firmware_const("TRIGGER_THRESHOLD_MAX_G"))) \
        == gui.THRESHOLD_LIMITS_G
    assert (int(firmware_const("TRIGGER_HOLD_MS_MIN")), int(firmware_const("TRIGGER_HOLD_MS_MAX"))) \
        == gui.HOLD_LIMITS_MS
    assert int(firmware_const("LED_BRIGHTNESS_MIN")) == gui.LED_LIMITS[0]
    assert firmware_const("PARTITION_LABEL") == f'"{gui.SETTINGS_PARTITION}"'
    # Every setting the GUI writes is one the firmware reads.
    for key in gui.DEFAULT_SETTINGS:
        assert f'"{key}" =>' in FIRMWARE, key


def test_defaults_match_the_firmware():
    block = FIRMWARE.split("pub const DEFAULT: Settings = Settings {", 1)[1].split("};", 1)[0]
    fw = dict(re.findall(r"(\w+): ([^,]+),", block))
    d = gui.DEFAULT_SETTINGS
    assert int(fw["sample_rate_hz"]) == d["sample_rate_hz"]
    assert fw["accel_range"] == f"AccelRange::G{d['accel_range_g']}"
    assert fw["run_samples"] == "RUN_SAMPLES_MAX" and d["run_samples"] == gui.RUN_SAMPLES_LIMITS[1]
    assert int(fw["pre_trigger_samples"]) == d["pre_trigger_samples"]
    assert fw["trigger_mode"] == "TriggerMode::Horizontal" and d["trigger_mode"] == "horizontal"
    assert float(fw["trigger_threshold_g"]) == d["trigger_threshold_g"]
    assert int(fw["trigger_hold_ms"]) == d["trigger_hold_ms"]
    assert (fw["forward_axis"], fw["forward_sign"]) == ("Axis::X", "1") and d["forward_axis"] == "+x"
    assert int(fw["led_brightness"]) == d["led_brightness"]


def test_settings_form(tmp_path, monkeypatch):
    """The Flash tab's form: checking as you type, timing, and the write command."""
    monkeypatch.setattr(gui, "SETTINGS_FILE", tmp_path / "acc3l3rator.config")
    app = gui.App()
    app.withdraw()
    try:
        assert app.timing_var.get().startswith("A run is 60.0 s")
        app.setting_vars["sample_rate_hz"].set("100")
        assert app.timing_var.get().startswith("A run is 120.0 s")
        app.setting_vars["led_brightness"].set("3")
        assert "LED brightness: must be 10 to 255." in app.settings_error_var.get()
        assert app.write_settings_btn.instate(["disabled"])
        app.setting_vars["led_brightness"].set("60")
        assert app.settings_error_var.get() == "" and not app.write_settings_btn.instate(["disabled"])

        class Port:
            device = "/dev/ttyTEST"
        step = app._settings_step("espflash", Port())
        assert step[:2] == ["espflash", "write-bin"] and "0xe000" in step and "/dev/ttyTEST" in step
        written = Path(step[-1]).read_text()
        assert "sample_rate_hz=100\n" in written and "led_brightness=60\n" in written
        assert gui.SETTINGS_FILE.read_text() == written  # remembered for next time

        # The board's line fills the summary, and the form only when asked.
        app.on_board_settings("config partition", {"sample_rate_hz": "250", "led_brightness": "200"})
        assert "250 Hz" in app.board_settings_var.get()
        assert app.setting_vars["sample_rate_hz"].get() == "100"
        app.want_board_settings = True
        app.on_board_settings("config partition", {"sample_rate_hz": "250", "led_brightness": "200"})
        assert app.setting_vars["sample_rate_hz"].get() == "250"
    finally:
        app.destroy()

    # Next start: the saved settings come back.
    app = gui.App()
    app.withdraw()
    try:
        assert app.setting_vars["sample_rate_hz"].get() == "100"
        assert app.setting_vars["led_brightness"].get() == "60"
    finally:
        app.destroy()
