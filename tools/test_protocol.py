"""Tests for tools/protocol.py: the recorded serial protocol matches the
firmware, and a change to it can't be recorded without a decision.

    uv run --with pytest --with pyserial --with matplotlib pytest tools/
"""

import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import protocol  # noqa: E402

REPO = Path(__file__).resolve().parent.parent


def test_the_record_matches_the_firmware():
    """Fails when the firmware's protocol changed without a decision about PROTOCOL: see tools/protocol.py."""
    assert protocol.check() == ""


def test_what_the_app_parses_is_in_the_protocol():
    items = protocol.surface()
    for item in (
        "command: dump <arg>", "command: erase yes", "command: list", "command: settings", "command: status",
        "print: acc3l3rator {} (storage format {}, protocol {})",
        "print: === BEGIN RUN {}", "print: # samples={}", "print: t_s,ax_g,ay_g,az_g,gx_dps,gy_dps,gz_dps,fwd_g",
        "print: Status: {:?}, storage: {:?}", "print: {used} of {} run slots used.",
        "state: Status::Armed", "settings word: trigger_mode", "settings word: horizontal",
    ):
        assert item in items


@pytest.fixture
def tree(tmp_path):
    """A copy of the files the protocol is read from, to change."""
    for rel in ("src/bin/main.rs", "src/status.rs", "src/settings.rs", "src/config.rs", protocol.RECORD):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO / rel, tmp_path / rel)
    return tmp_path


def edit(path: Path, old: str, new: str) -> None:
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new, 1))


def test_a_changed_line_needs_a_decision(tree):
    edit(tree / "src/bin/main.rs", "run slots used.", "slots in use.")
    problem = protocol.check(tree)
    assert "PROTOCOL is still 1" in problem
    assert "-print: {used} of {} run slots used." in problem and "+print: {used} of {} slots in use." in problem
    with pytest.raises(SystemExit):
        protocol.record(tree)  # not without saying which

    # Old apps would miss the run list: bump.
    edit(tree / "src/config.rs", "pub const PROTOCOL: u16 = 1;", "pub const PROTOCOL: u16 = 2;")
    assert "PROTOCOL is still" not in protocol.check(tree)
    protocol.record(tree)
    assert protocol.check(tree) == "" and protocol.recorded(tree)[0] == 2


def test_a_compatible_change_keeps_the_number(tree):
    edit(tree / "src/bin/main.rs", '("live", _) =>', '("version", _) => {}\n            ("live", _) =>')
    assert "+command: version" in protocol.check(tree)
    protocol.record(tree, compatible=True)
    assert protocol.check(tree) == "" and protocol.recorded(tree)[0] == 1


def test_renamed_settings_key_and_state_are_seen(tree):
    edit(tree / "src/settings.rs", '"led_brightness" =>', '"led_level" =>')
    edit(tree / "src/status.rs", "    Armed,", "    Ready,")
    problem = protocol.check(tree)
    assert "-settings word: led_brightness" in problem and "+state: Status::Ready" in problem


def test_rust_string_continuations():
    src = 'println!("one \\\n        two {}\\n", x)'
    assert protocol.rust_string(src, src.index('"'))[0] == "one two {}\\n"
