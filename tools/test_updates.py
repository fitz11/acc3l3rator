"""Tests for releases and updates (updates.py, release.py) and how the GUI
uses them, against a local release feed made the way `release.py feed` makes
one: no network, no board.

    uv run --with pytest --with pyserial --with matplotlib pytest tools/
"""

import json
import re
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gui  # noqa: E402
import release  # noqa: E402
import updates  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
NUMBERS = {"version": "0.1.0", "min_app": "0.1.0", "storage_format": 1, "protocol": 1}


@pytest.fixture
def feed(tmp_path):
    """A feed with 0.1.0, 0.2.0 (newer storage format), a 0.3.0-rc1
    pre-release, and 0.4.0 whose firmware was swapped after publishing."""
    feed = tmp_path / "feed"

    def add(version, elf_bytes, prerelease=False, installer=None, **numbers):
        assets = tmp_path / f"assets-{version}"
        elf = tmp_path / f"elf-{version}"
        elf.write_bytes(elf_bytes)
        release.write_assets(assets, elf, REPO / "partitions.csv", NUMBERS | {"version": version} | numbers,
                             notes=f"Notes for {version}")
        release.add_to_feed(feed, assets, installer=installer, prerelease=prerelease)
        return feed / f"v{version}"

    add("0.1.0", b"ELF one")
    setup = tmp_path / "acc3l3rator-setup-0.2.0.exe"
    setup.write_bytes(b"pretend installer")
    add("0.2.0", b"ELF two", installer=setup, storage_format=2)
    add("0.3.0-rc1", b"ELF three", prerelease=True)
    folder = add("0.4.0", b"ELF four")
    (folder / "acc3l3rator-0.4.0.elf").write_bytes(b"not what was published")
    return feed


# -- updates.py -----------------------------------------------------------------


def test_versions():
    assert updates.newer("0.10.0", "0.9.1") and updates.newer("v1.0.0", "0.99.99")
    assert updates.newer("0.3.0", "0.3.0-rc1") and not updates.newer("0.3.0-rc1", "0.3.0")
    assert not updates.newer("0.2.0", "0.2.0") and not updates.newer("junk", "0.1.0")
    assert not updates.newer("0.2.0", "")


def test_feed_url(tmp_path, monkeypatch):
    monkeypatch.delenv(updates.FEED_ENV, raising=False)
    monkeypatch.setattr(updates, "GITHUB_REPO", "")
    assert updates.feed_url() is None
    assert updates.feed_url("someone/acc3l3rator") == \
        f"https://api.github.com/repos/someone/acc3l3rator/releases?per_page={updates.MAX_RELEASES}"
    assert updates.feed_url(str(tmp_path)) == (tmp_path / "releases.json").as_uri()
    monkeypatch.setenv(updates.FEED_ENV, str(tmp_path))
    assert updates.feed_url() == (tmp_path / "releases.json").as_uri()
    with pytest.raises(updates.UpdateError):
        updates.feed_url("not a feed")
    with pytest.raises(updates.UpdateError, match="only https"):
        updates.fetch("http://example.com/releases")


def test_list_releases(feed):
    rels = updates.list_releases(updates.feed_url(str(feed)))
    assert [r.version for r in rels] == ["0.4.0", "0.3.0-rc1", "0.2.0", "0.1.0"]
    assert all(r.manifest for r in rels) and rels[1].prerelease
    assert rels[2].installer == "acc3l3rator-setup-0.2.0.exe" and rels[3].installer is None
    assert rels[3].notes == "Notes for 0.1.0" and rels[3].label.startswith("0.1.0 (released ")


def test_broken_manifests_are_not_offered(feed):
    index = feed / "releases.json"
    data = json.loads(index.read_text())
    (feed / "v0.1.0" / "manifest.json").write_text(json.dumps({"version": "0.1.0"}))
    data[1]["assets"] = [a for a in data[1]["assets"] if a["name"] != "manifest.json"]
    data[2]["draft"] = True
    index.write_text(json.dumps(data))
    rels = {r.version: r for r in updates.list_releases(updates.feed_url(str(feed)))}
    assert "0.3.0-rc1" not in rels  # a draft
    assert rels["0.1.0"].manifest is None and "no valid `elf`" in rels["0.1.0"].problem
    assert rels["0.2.0"].manifest is None and rels["0.2.0"].problem == "it has no firmware manifest"


def test_firmware_is_checked_and_cached(feed, tmp_path):
    rels = {r.version: r for r in updates.list_releases(updates.feed_url(str(feed)))}
    elf, parts = updates.firmware_files(rels["0.2.0"], tmp_path / "cache")
    assert elf == tmp_path / "cache" / "firmware" / "0.2.0" / "acc3l3rator-0.2.0.elf"
    assert elf.read_bytes() == b"ELF two" and parts.read_text() == (REPO / "partitions.csv").read_text()
    (feed / "v0.2.0" / "acc3l3rator-0.2.0.elf").unlink()
    assert updates.firmware_files(rels["0.2.0"], tmp_path / "cache")[0] == elf  # from the cache

    with pytest.raises(updates.UpdateError, match="doesn't match the SHA-256"):
        updates.firmware_files(rels["0.4.0"], tmp_path / "cache")
    assert list((tmp_path / "cache" / "firmware" / "0.4.0").iterdir()) == []  # nothing left behind


def test_installer_is_checked(feed, tmp_path):
    rel = next(r for r in updates.list_releases(updates.feed_url(str(feed))) if r.version == "0.2.0")
    path = updates.installer_file(rel, tmp_path / "cache")
    assert path.read_bytes() == b"pretend installer"
    path.unlink()
    (feed / "v0.2.0" / "acc3l3rator-setup-0.2.0.exe").write_bytes(b"tampered")
    with pytest.raises(updates.UpdateError, match="doesn't match"):
        updates.installer_file(rel, tmp_path / "cache")


def test_compatibility():
    m = {"version": "0.2.0", "storage_format": 2, "protocol": 1, "min_app": "0.1.0"}
    board = updates.BoardFirmware("0.1.0", 1, 1)
    blockers, warnings = updates.compatibility(m, "0.1.0", board)
    assert blockers == [] and len(warnings) == 1 and "may not read back" in warnings[0]
    assert updates.compatibility(m | {"storage_format": 1}, "0.1.0", board) == ([], [])
    blockers, _ = updates.compatibility(m | {"protocol": 2}, "0.9.0", board)
    assert blockers == ["Firmware 0.2.0 speaks a newer serial protocol (2) than this app knows (1): update the app."]
    blockers, _ = updates.compatibility(m | {"min_app": "0.2.0"}, "0.1.0", board)
    assert blockers and "needs app 0.2.0" in blockers[0]
    _, warnings = updates.compatibility(m | {"storage_format": 1, "version": "0.0.9"}, "0.1.0", board)
    assert warnings == ["0.0.9 is older than the board's 0.1.0: this rolls it back."]
    _, warnings = updates.compatibility(m, "0.1.0", None)
    assert "isn't known" in warnings[0]


def test_newest_app_update_skips_pre_releases(feed):
    rels = updates.list_releases(updates.feed_url(str(feed)))
    assert updates.newest_app_update(rels, "0.2.0").version == "0.4.0"
    assert updates.newest_app_update(rels, "0.4.0") is None
    rels = [r for r in rels if r.version != "0.4.0"]
    assert updates.newest_app_update(rels, "0.2.0") is None  # only 0.3.0-rc1 is newer


def test_check_schedule(tmp_path):
    sched = updates.CheckSchedule(tmp_path / "new" / "updates.json")
    assert sched.due(now=1_000_000)
    sched.checked(now=1_000_000)
    assert not sched.due(now=1_000_000 + 3600)
    assert sched.due(now=1_000_000 + 25 * 3600)
    assert sched.due(now=1_000_000 - 3600)  # the clock went back: check
    (tmp_path / "new" / "updates.json").write_text("garbage")
    assert sched.due()


def test_firmware_line():
    fw = updates.parse_firmware_line("acc3l3rator 0.2.0 (storage format 3, protocol 2)")
    assert fw == updates.BoardFirmware("0.2.0", 3, 2)
    assert updates.parse_firmware_line("acc3l3rator 0.1.0") == updates.BoardFirmware("0.1.0", 1, 1)
    assert updates.parse_firmware_line("acc3l3rator: armed") is None
    assert updates.parse_firmware_line("Status: Armed") is None


def test_numbers_match_the_firmware():
    """The app speaks the firmware's protocol, and the firmware prints the line the app reads."""
    numbers = release.project_numbers()
    assert numbers["protocol"] == updates.APP_PROTOCOLS[1]
    assert numbers["version"] == updates.app_version(REPO, frozen=False) == gui.APP_VERSION
    main_rs = (REPO / "src" / "bin" / "main.rs").read_text()
    assert '"acc3l3rator {} (storage format {}, protocol {})"' in main_rs


def test_release_assets_cli(tmp_path):
    elf = tmp_path / "fw"
    elf.write_bytes(b"ELF")
    with pytest.raises(SystemExit, match="doesn't match"):
        release.main(["assets", "--elf", str(elf), "--out", str(tmp_path / "out"), "--tag", "v9.9.9"])
    v = release.project_numbers()["version"]
    release.main(["assets", "--elf", str(elf), "--out", str(tmp_path / "out"), "--tag", f"v{v}"])
    m = json.loads((tmp_path / "out" / "manifest.json").read_text())
    assert m["elf"] == f"acc3l3rator-{v}.elf" and re.fullmatch(r"[0-9a-f]{64}", m["sha256"])
    assert updates.check_manifest(m, v, {m["elf"]: "", "partitions.csv": ""}) == ""


def test_app_version_of_a_packaged_app(tmp_path):
    (tmp_path / "version.txt").write_text("0.7.0\n")
    assert updates.app_version(tmp_path, frozen=True) == "0.7.0"
    assert updates.app_version(tmp_path / "nowhere", frozen=True) == ""


# -- the GUI ----------------------------------------------------------------------


class Port:
    device = "/dev/ttyTEST"
    serial_number = "TEST"


class FakeLink:
    """Stands in for the serial link: records what's sent."""

    def __init__(self):
        self.sent, self.expect_dump = [], False

    def send(self, text):
        self.sent.append(text)

    def close(self):
        pass


def pump(app, until, timeout=10.0):
    end = time.monotonic() + timeout
    while not until():
        assert time.monotonic() < end, "timed out"
        app.update()
        time.sleep(0.01)


@pytest.fixture
def app(feed, tmp_path, monkeypatch):
    monkeypatch.setenv(updates.FEED_ENV, str(feed))
    monkeypatch.setattr(gui, "SETTINGS_FILE", tmp_path / "acc3l3rator.config")
    monkeypatch.setattr(gui, "UPDATE_SCHEDULE", tmp_path / "updates.json")
    monkeypatch.setattr(gui, "user_cache_dir", lambda: tmp_path / "cache")
    monkeypatch.setattr(gui, "APP_VERSION", "0.1.0")
    app = gui.App()
    app.withdraw()
    app.runs_dir_var.set(str(tmp_path / "runs"))
    yield app
    app.destroy()


def test_releases_in_the_firmware_box_and_the_update_bar(app):
    app.check_releases(manual=True)
    pump(app, lambda: app.releases_checked)
    labels = [o[0] for o in app.fw_options]
    assert labels[0].startswith("Built here") and labels[-1] == "A file on this computer"
    assert [o[2].version for o in app.fw_options if o[1] == "release"] == ["0.4.0", "0.3.0-rc1", "0.2.0", "0.1.0"]
    assert app.feed_var.get() == "Releases: 4 releases with firmware, newest 0.4.0."
    # From the repo the app can't replace itself: the bar points at the release page.
    assert app.app_update.version == "0.4.0" and app.update_bar.winfo_manager() == "pack"
    assert app.update_btn.cget("text") == "Open release page"

    app.fw_choice_var.set(next(o[0] for o in app.fw_options if o[2] and o[2].version == "0.2.0"))
    app._fw_choice_changed()
    assert "Notes for 0.2.0" in app.fw_info_var.get()
    assert app.build_check.instate(["disabled"]) and not app.file_entry.winfo_ismapped()
    app.on_board_firmware(updates.BoardFirmware("0.1.0", 1, 1))
    assert "may not read back" in app.fw_info_var.get()


def test_no_feed_set_up(app, monkeypatch):
    monkeypatch.delenv(updates.FEED_ENV)
    monkeypatch.setattr(updates, "GITHUB_REPO", "")
    app.check_releases(manual=True)
    assert "No release feed is set up yet" in app.feed_var.get()
    assert [o[1] for o in app.fw_options] == ["local", "file"]


def test_flashing_a_release(app, tmp_path, monkeypatch):
    """Download and check the release, back up the board's runs, then flash
    the release's ELF with the release's partition table."""
    app.check_releases()
    pump(app, lambda: app.releases_checked)
    app.fw_choice_var.set(next(o[0] for o in app.fw_options if o[2] and o[2].version == "0.2.0"))
    asked = []
    monkeypatch.setattr(gui.messagebox, "askokcancel", lambda title, msg, **kw: asked.append(msg) or True)
    monkeypatch.setattr(app, "_flash_tools", lambda: (Port(), "espflash"))
    jobs = []
    monkeypatch.setattr(app, "_start_board_job", lambda steps, port, what: jobs.append((steps, what)))
    app.link = FakeLink()
    app.board_fw = updates.BoardFirmware("0.1.0", 1, 1)

    app.flash()
    assert "may not read back" in asked[0]  # storage format 1 -> 2
    pump(app, lambda: app.backup is not None and app.link.sent == ["list"])
    assert app.busy() == "the board's runs are downloading" and app.flash_btn.instate(["disabled"])
    app.on_runs([{"id": 5, "secs": 4.0, "hz": 200, "gaps": 0, "slot": 0},
                 {"id": 6, "secs": 4.0, "hz": 200, "gaps": 0, "slot": 1}], 2, 8)
    assert app.link.sent[-1] == "dump 5"
    app.events.put(("dump_begin", 5))
    app.events.put(("dump_done", 5, ["# run_id=5", "t_ms,ax", "0,1"], "=== END RUN 5 checksum=ok"))
    pump(app, lambda: app.link.sent[-1] == "dump 6")
    app.events.put(("dump_begin", 6))
    app.events.put(("dump_done", 6, ["# run_id=6", "t_ms,ax", "0,2"], "=== END RUN 6 checksum=ok"))
    pump(app, lambda: jobs)

    assert sorted(p.name for p in (tmp_path / "runs").iterdir()) == ["run_5.csv", "run_6.csv"]
    steps, what = jobs[0]
    cached = tmp_path / "cache" / "firmware" / "0.2.0"
    assert steps[0][:2] == ["espflash", "flash"] and steps[0][-1] == str(cached / "acc3l3rator-0.2.0.elf")
    assert steps[0][steps[0].index("--partition-table") + 1] == str(cached / "partitions.csv")
    assert steps[1][:2] == ["espflash", "write-bin"] and "0xe000" in steps[1]
    assert what == "firmware 0.2.0 and settings" and app.expect_fw == "0.2.0"
    assert app.backup is None and not app.flash_btn.instate(["disabled"])

    # After the flash, the board's banner confirms the version.
    app.on_board_firmware(updates.BoardFirmware("0.2.0", 2, 1))
    assert "The board now runs firmware 0.2.0." in app.flash_log.get("1.0", "end")


def test_a_damaged_release_is_not_flashed(app, monkeypatch):
    app.check_releases()
    pump(app, lambda: app.releases_checked)
    app.fw_choice_var.set(next(o[0] for o in app.fw_options if o[2] and o[2].version == "0.4.0"))
    errors = []
    monkeypatch.setattr(gui.messagebox, "askokcancel", lambda *a, **kw: True)
    monkeypatch.setattr(gui.messagebox, "showerror", lambda title, msg: errors.append(msg))
    monkeypatch.setattr(app, "_flash_tools", lambda: (Port(), "espflash"))
    monkeypatch.setattr(app, "_start_board_job", lambda *a: pytest.fail("flashed a damaged release"))
    app.flash()
    pump(app, lambda: errors)
    assert "doesn't match the SHA-256" in errors[0] and not app.busy()


def test_backup_failure_stops_the_flash(app, monkeypatch):
    errors = []
    monkeypatch.setattr(gui.messagebox, "showerror", lambda title, msg: errors.append((title, msg)))
    flashed = []
    app.link = FakeLink()
    app.start_backup(then=lambda: flashed.append(True))
    pump(app, lambda: app.link.sent == ["list"])
    app.on_runs([{"id": 7, "secs": 4.0, "hz": 200, "gaps": 0, "slot": 0}], 1, 8)
    app.events.put(("dump_error", "ERROR: no run 7"))
    pump(app, lambda: errors)
    assert errors[0][0] == "Nothing flashed" and not flashed and app.backup is None


def test_self_update_runs_the_checked_installer(app, monkeypatch):
    monkeypatch.setattr(gui, "FROZEN", True)
    monkeypatch.setattr(updates, "can_self_update", lambda frozen: frozen)
    started = []
    monkeypatch.setattr(updates, "start_installer", lambda path: started.append(path))
    monkeypatch.setattr(gui.messagebox, "askokcancel", lambda *a, **kw: True)
    closed = []
    monkeypatch.setattr(app, "_close", lambda: closed.append(True))
    rel = next(r for r in updates.list_releases(updates.feed_url()) if r.version == "0.2.0")
    app.show_app_update(rel)
    assert app.update_btn.cget("text") == "Update now"
    app.update_app()
    pump(app, lambda: closed)
    assert started[0].name == "acc3l3rator-setup-0.2.0.exe" and started[0].read_bytes() == b"pretend installer"


def test_protocol_range(monkeypatch):
    monkeypatch.setattr(updates, "APP_PROTOCOLS", (2, 3))
    assert updates.protocol_problem(2, "X") == updates.protocol_problem(3, "X") == ""
    assert "newer serial protocol (4)" in updates.protocol_problem(4, "X")
    assert "no longer supports" in updates.protocol_problem(1, "X")
    m = {"version": "0.1.0", "storage_format": 1, "protocol": 1, "min_app": "0.1.0"}
    blockers, _ = updates.compatibility(m, "0.5.0", None)
    assert "flash newer firmware" in blockers[0]


def test_board_with_a_newer_protocol_is_flagged(app):
    app.on_board_firmware(updates.BoardFirmware("9.0.0", 1, 99))
    assert "newer serial protocol (99)" in app.status_var.get()
    assert "WARNING: The board's firmware (9.0.0) speaks" in app.console.get("1.0", "end")
