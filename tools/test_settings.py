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
    ("pre_trigger_samples", "200000", "must be 0 to 6000"),
    ("run_samples", "12000.5", "not a whole number"),
    ("run_samples", "1e5", "not a whole number"),
    ("trigger_threshold_g", "nan", "must be 0.05 to 2.0"),
    ("trigger_threshold_g", "inf", "must be 0.05 to 2.0"),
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


def test_no_setting_needs_more_than_the_board_has(tmp_path, monkeypatch):
    """250 Hz with 200,000 samples per run (3.2 MB) must never reach the board: the run
    buffer and a flash slot hold 12,000 samples (192,000 bytes), whatever the rate."""
    values, errors = gui.check_settings(gui.DEFAULT_SETTINGS | {"sample_rate_hz": 250, "run_samples": 200_000})
    assert errors == {"run_samples": "must be 1000 to 12000"} and "run_samples" not in values
    assert gui.RUN_SAMPLES_LIMITS[1] * 16 <= 0x3_0000 - 0x1000  # one run fits a flash slot

    monkeypatch.setattr(gui, "SETTINGS_FILE", tmp_path / "acc3l3rator.config")
    shown = []
    monkeypatch.setattr(gui.messagebox, "showerror", lambda _title, msg: shown.append(msg))
    app = gui.App()
    app.withdraw()
    try:
        app.setting_vars["sample_rate_hz"].set("250")
        app.setting_vars["run_samples"].set("200000")
        assert app.write_settings_btn.instate(["disabled"])
        assert app.timing_var.get() == ""

        class Port:
            device = "/dev/ttyTEST"
        assert app._settings_step("espflash", Port()) is None  # what Flash and Write both use
        assert shown == ["Samples per run: must be 1000 to 12000."]
        assert not gui.SETTINGS_FILE.exists()
    finally:
        app.destroy()


def test_build_available_here():
    """This machine has the source and Rust, so building is offered."""
    assert gui.build_unavailable() == ""


@pytest.mark.parametrize("case, why", [
    ("packaged", "this copy of the app flashes the firmware it came with"),
    ("no source", "the firmware source isn't on this computer"),
    ("no rust", "Rust isn't installed (cargo and rustup not found; see rustup.rs)"),
    ("no rustup", "Rust isn't installed (rustup not found; see rustup.rs)"),
])
def test_build_unavailable(tmp_path, monkeypatch, case, why):
    (tmp_path / "src").mkdir()
    (tmp_path / "Cargo.toml").write_text("[package]\n")
    monkeypatch.setattr(gui, "ROOT", tmp_path)
    if case == "packaged":
        monkeypatch.setattr(gui.sys, "frozen", True, raising=False)
    elif case == "no source":
        (tmp_path / "Cargo.toml").unlink()
    elif case == "no rust":
        monkeypatch.setattr(gui, "find_tool", lambda name: None)
    elif case == "no rustup":
        monkeypatch.setattr(gui, "find_tool", lambda name: None if name == "rustup" else f"/bin/{name}")
    assert gui.build_unavailable() == why


def test_build_option_greyed_out(tmp_path, monkeypatch):
    """Without the source (an app with only the build artifacts), Build first is off and greyed out."""
    monkeypatch.setattr(gui, "SETTINGS_FILE", tmp_path / "acc3l3rator.config")
    monkeypatch.setattr(gui, "ROOT", tmp_path)  # no Cargo.toml here
    app = gui.App()
    app.withdraw()
    try:
        assert app.build_blocked == "the firmware source isn't on this computer"
        assert app.build_var.get() is False
        assert app.build_check.instate(["disabled"])
        hint = [w.cget("text") for w in app.build_check.master.winfo_children() if w is not app.build_check]
        assert hint == ["Off: the firmware source isn't on this computer."]
    finally:
        app.destroy()

    monkeypatch.undo()  # back to this repo, where building works
    monkeypatch.setattr(gui, "SETTINGS_FILE", tmp_path / "acc3l3rator.config")
    app = gui.App()
    app.withdraw()
    try:
        assert app.build_var.get() is True and not app.build_check.instate(["disabled"])
    finally:
        app.destroy()
