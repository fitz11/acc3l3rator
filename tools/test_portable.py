"""Tests for where gui.py looks for its files and puts its own: in the repo,
packaged with PyInstaller, and as a lone script away from the repo.

    uv run --with pytest --with pyserial --with matplotlib pytest tools/

The paths are fixed when gui.py is imported, so each case imports it afresh
in a subprocess, with a home folder of its own.
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
REPO = HERE.parent

PROBE = """
import json, sys
{setup}
sys.path.insert(0, {tools!r})
import gui
print(json.dumps({{k: str(getattr(gui, k)) for k in
    ("ROOT", "IN_REPO", "PARTITIONS", "DEFAULT_ELF", "SETTINGS_FILE", "RUNS_DIR", "FILES_DIR")}}
    | {{"espflash": str(gui.find_espflash()), "build": gui.build_unavailable()}}))
"""


def probe(home: Path, tools: Path, setup: str = "", **env) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in ("XDG_CONFIG_HOME", "LOCALAPPDATA")} | {
        "HOME": str(home), "USERPROFILE": str(home), **env}
    out = subprocess.run([sys.executable, "-c", PROBE.format(setup=setup, tools=str(tools))],
                         env=env, capture_output=True, text=True, check=True).stdout
    return json.loads(out.splitlines()[-1])


@pytest.fixture
def home(tmp_path):
    (tmp_path / "home").mkdir()
    return tmp_path / "home"


def test_in_the_repo_everything_stays_in_the_repo(home):
    p = probe(home, HERE)
    assert p["IN_REPO"] == "True"
    assert p["ROOT"] == str(REPO)
    assert p["SETTINGS_FILE"] == str(REPO / "acc3l3rator.config")
    assert p["RUNS_DIR"] == str(REPO / "runs")
    assert p["DEFAULT_ELF"] == str(REPO / "target" / "riscv32imc-unknown-none-elf" / "release" / "acc3l3rator")
    assert p["PARTITIONS"] == str(REPO / "partitions.csv")


@pytest.mark.skipif(os.name == "nt" or sys.platform == "darwin", reason="Linux folders")
def test_packaged_uses_the_bundle_and_the_users_folders(home, tmp_path):
    bundle = tmp_path / "bundle"
    (bundle / "firmware").mkdir(parents=True)
    shutil.copy(REPO / "partitions.csv", bundle)
    (bundle / "espflash").write_text("")
    setup = f"sys.frozen = True; sys._MEIPASS = {str(bundle)!r}"
    p = probe(home, HERE, setup)
    assert p["IN_REPO"] == "False"
    assert p["ROOT"] == str(bundle)
    assert p["PARTITIONS"] == str(bundle / "partitions.csv")
    assert p["DEFAULT_ELF"] == str(bundle / "firmware" / "acc3l3rator.elf")
    assert p["espflash"] == str(bundle / "espflash")
    assert p["build"] == "this copy of the app flashes the firmware it came with"
    assert p["SETTINGS_FILE"] == str(home / ".config" / "acc3l3rator" / "acc3l3rator.config")
    assert p["RUNS_DIR"] == str(home / "Documents" / "acc3l3rator" / "runs")


@pytest.mark.skipif(os.name == "nt" or sys.platform == "darwin", reason="Linux folders")
def test_lone_script_follows_the_desktops_documents_folder(home, tmp_path):
    """Away from the repo, runs go to the Documents folder the desktop names
    (user-dirs.dirs), and settings to XDG_CONFIG_HOME."""
    tools = tmp_path / "copy"
    tools.mkdir()
    for name in ("gui.py", "updates.py"):
        shutil.copy(HERE / name, tools)
    config = tmp_path / "xdg"
    config.mkdir()
    (config / "user-dirs.dirs").write_text('XDG_DOCUMENTS_DIR="$HOME/Dokumente"\n')
    p = probe(home, tools, XDG_CONFIG_HOME=str(config))
    assert p["IN_REPO"] == "False"
    assert p["SETTINGS_FILE"] == str(config / "acc3l3rator" / "acc3l3rator.config")
    assert p["RUNS_DIR"] == str(home / "Dokumente" / "acc3l3rator" / "runs")
    assert p["build"] == "the firmware source isn't on this computer"


def test_existing_dir_falls_back_to_a_folder_that_exists(tmp_path):
    sys.path.insert(0, str(HERE))
    import gui

    assert gui.existing_dir(tmp_path / "not" / "yet") == str(tmp_path)
    assert gui.existing_dir(tmp_path) == str(tmp_path)


def test_settings_reach_the_board_without_crlf(tmp_path, monkeypatch):
    """The settings file written for the board, and the remembered copy, in a
    settings folder that doesn't exist yet (first run of an installed app)."""
    sys.path.insert(0, str(HERE))
    import gui

    monkeypatch.setattr(gui, "SETTINGS_FILE", tmp_path / "new" / "acc3l3rator.config")
    app = gui.App()
    app.withdraw()
    try:
        class Port:
            device = "COM3"
        step = app._settings_step("espflash", Port())
        assert b"\r" not in Path(step[-1]).read_bytes()
        assert gui.SETTINGS_FILE.is_file()
    finally:
        app.destroy()
