"""Releases, firmware downloads and app updates for the acc3l3rator app.

A release feed is GitHub's releases API for the repo releases go to, or, for
trying it out before there is one, a folder holding a `releases.json` in the
same shape (`tools/release.py feed` makes one). Every release that carries a
`manifest.json` offers its firmware; a release with a Windows installer
(and its `.sha256`) can update the app too.

Nothing here touches Tk, so it can be tested on its own.
See docs/windows-app-design.md for the design.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

# The GitHub repository releases are published to, as "owner/repo". It must
# be public: the app has no token. ACC3L3RATOR_RELEASES overrides it (see feed_url).
GITHUB_REPO = "fitz11/acc3l3rator"
FEED_ENV = "ACC3L3RATOR_RELEASES"

# The serial protocols this app speaks, oldest and newest. The newest is
# PROTOCOL in src/config.rs (a test checks); raise the oldest only when the
# app drops what an old firmware needs. tools/protocol.py says when to bump.
APP_PROTOCOLS = (1, 1)
# Before this, firmware printed only `acc3l3rator <version>` at boot.
OLD_FIRMWARE_FORMATS = (1, 1)  # (storage format, protocol)

MANIFEST = "manifest.json"
INSTALLER_RE = re.compile(r"acc3l3rator-setup-.*\.exe$")
CHECK_EVERY_S = 24 * 3600
MAX_RELEASES = 20
TIMEOUT_S = 20
USER_AGENT = "acc3l3rator-app"


class UpdateError(Exception):
    """Something the user should be told, in words they can act on."""


# -- versions -----------------------------------------------------------------

VERSION_RE = re.compile(r"v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?$")


def version_key(text: str) -> tuple | None:
    """Sort key for `1.2.3` or `v1.2.3-rc1`, or None if it isn't a version.
    A pre-release sorts before its release."""
    m = VERSION_RE.match((text or "").strip())
    if not m:
        return None
    major, minor, patch, pre = m.groups()
    return int(major), int(minor), int(patch), pre is None, pre or ""


def newer(a: str, b: str) -> bool:
    """Whether version `a` is newer than `b`. Unparsable versions are never newer."""
    ka, kb = version_key(a), version_key(b)
    return ka is not None and kb is not None and ka > kb


# -- the feed -------------------------------------------------------------------


def feed_url(setting: str | None = None) -> str | None:
    """Where the release list comes from: ACC3L3RATOR_RELEASES (or `setting`),
    else GITHUB_REPO. Takes "owner/repo", an https:// URL of a releases list,
    or a local folder (or file) holding releases.json. None: no feed set up."""
    s = (setting if setting is not None else os.environ.get(FEED_ENV) or GITHUB_REPO).strip()
    if not s:
        return None
    path = Path(s).expanduser()
    if path.exists():
        return (path / "releases.json" if path.is_dir() else path).resolve().as_uri()
    if s.startswith(("https://", "file:")):
        return s
    if re.fullmatch(r"[\w.-]+/[\w.-]+", s):
        return f"https://api.github.com/repos/{s}/releases?per_page={MAX_RELEASES}"
    raise UpdateError(f"Release feed `{s}` isn't owner/repo, an https:// URL or a folder that exists.")


def fetch(url: str, timeout: float = TIMEOUT_S) -> bytes:
    """The bytes at an https:// or file: URL."""
    if urllib.parse.urlsplit(url).scheme not in ("https", "file"):
        raise UpdateError(f"Refusing to download from {url}: only https:// is allowed.")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except urllib.error.HTTPError as e:
        if e.code == 403 and "api.github.com" in url:
            raise UpdateError("GitHub refused the request (too many checks from this network?). "
                              "Try again in an hour.") from e
        raise UpdateError(f"{url}: HTTP {e.code}") from e
    except (urllib.error.URLError, OSError) as e:
        reason = getattr(e, "reason", e)
        raise UpdateError(f"Couldn't reach {urllib.parse.urlsplit(url).netloc or url}: {reason}") from e


@dataclass
class Release:
    version: str
    tag: str
    name: str
    notes: str
    published: str  # YYYY-MM-DD
    prerelease: bool
    page: str  # the release's web page
    assets: dict[str, str] = field(default_factory=dict)  # file name -> download URL
    manifest: dict | None = None
    problem: str = ""  # why its firmware can't be offered, if it can't

    @property
    def installer(self) -> str | None:
        return next((n for n in self.assets if INSTALLER_RE.match(n)), None)

    @property
    def label(self) -> str:
        pre = ", pre-release" if self.prerelease else ""
        return f"{self.version} (released {self.published}{pre})" if self.published else self.version


MANIFEST_FIELDS = {"version": str, "elf": str, "sha256": str, "storage_format": int, "protocol": int,
                   "min_app": str}


def check_manifest(m: object, release_version: str, assets: dict[str, str]) -> str:
    """Why a release's manifest can't be used, or ""."""
    if not isinstance(m, dict):
        return "its manifest isn't a JSON object"
    for key, kind in MANIFEST_FIELDS.items():
        if not isinstance(m.get(key), kind) or isinstance(m.get(key), bool):
            return f"its manifest has no valid `{key}`"
    if m["version"] != release_version:
        return f"its manifest says version {m['version']}, not {release_version}"
    if not re.fullmatch(r"[0-9a-f]{64}", m["sha256"]):
        return "its manifest's sha256 isn't a SHA-256"
    if m["elf"] not in assets:
        return f"the release has no {m['elf']}"
    parts = m.get("partitions")
    if parts is not None and (parts not in assets or not re.fullmatch(r"[0-9a-f]{64}", str(m.get("partitions_sha256")))):
        return f"the release's {parts} is missing or has no SHA-256"
    return ""


def list_releases(feed: str) -> list[Release]:
    """The feed's releases, newest first: one request for the list, then one
    for each release's manifest."""
    try:
        data = json.loads(fetch(feed))
    except json.JSONDecodeError as e:
        raise UpdateError(f"The release list isn't valid JSON: {e}") from e
    if not isinstance(data, list):
        raise UpdateError("The release list isn't a list of releases.")
    releases = []
    for r in data:
        if not isinstance(r, dict) or r.get("draft"):
            continue
        tag = str(r.get("tag_name", ""))
        if version_key(tag) is None:
            continue
        version = tag.lstrip("v")
        assets = {a["name"]: a["browser_download_url"] for a in r.get("assets") or []
                  if isinstance(a, dict) and "name" in a and "browser_download_url" in a}
        rel = Release(version=version, tag=tag, name=str(r.get("name") or tag), notes=str(r.get("body") or ""),
                      published=str(r.get("published_at") or "")[:10], prerelease=bool(r.get("prerelease")),
                      page=str(r.get("html_url") or ""), assets=assets)
        releases.append(rel)
    releases.sort(key=lambda r: version_key(r.version), reverse=True)
    releases = releases[:MAX_RELEASES]
    for rel in releases:
        if MANIFEST not in rel.assets:
            rel.problem = "it has no firmware manifest"
            continue
        try:
            manifest = json.loads(fetch(rel.assets[MANIFEST]))
        except (UpdateError, json.JSONDecodeError) as e:
            rel.problem = f"its manifest couldn't be read ({e})"
            continue
        rel.problem = check_manifest(manifest, rel.version, rel.assets)
        if not rel.problem:
            rel.manifest = manifest
            if manifest.get("notes") and not rel.notes:
                rel.notes = manifest["notes"]
    return releases


# -- downloads ------------------------------------------------------------------


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def download(url: str, dest: Path, sha256: str, progress=None) -> Path:
    """Downloads `url` to `dest` unless a copy with this SHA-256 is already
    there, and checks it. A mismatch deletes the download and raises."""
    sha256 = sha256.lower()
    if dest.is_file() and sha256_of(dest) == sha256:
        return dest
    if urllib.parse.urlsplit(url).scheme not in ("https", "file"):
        raise UpdateError(f"Refusing to download from {url}: only https:// is allowed.")
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    h = hashlib.sha256()
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp, open(part, "wb") as out:
            total = int(resp.headers.get("Content-Length") or 0)
            done = 0
            for chunk in iter(lambda: resp.read(1 << 16), b""):
                out.write(chunk)
                h.update(chunk)
                done += len(chunk)
                if progress:
                    progress(done, total)
    except (urllib.error.URLError, OSError) as e:
        part.unlink(missing_ok=True)
        raise UpdateError(f"Downloading {dest.name} failed: {getattr(e, 'reason', e)}") from e
    if h.hexdigest() != sha256:
        part.unlink(missing_ok=True)
        raise UpdateError(f"{dest.name} doesn't match the SHA-256 the release lists: the download is damaged "
                          "or not what was published. Nothing was flashed or run.")
    os.replace(part, dest)
    return dest


def firmware_files(release: Release, cache: Path, progress=None) -> tuple[Path, Path | None]:
    """Downloads (or finds in the cache) a release's firmware ELF, and its
    partitions.csv when the manifest lists one, both checked."""
    m = release.manifest
    if not m:
        raise UpdateError(f"Release {release.version} has no firmware: {release.problem}.")
    folder = cache / "firmware" / release.version
    elf = download(release.assets[m["elf"]], folder / m["elf"], m["sha256"], progress)
    parts = None
    if m.get("partitions"):
        parts = download(release.assets[m["partitions"]], folder / m["partitions"], m["partitions_sha256"])
    return elf, parts


def installer_file(release: Release, cache: Path, progress=None) -> Path:
    """Downloads a release's Windows installer, checked against the
    `<installer>.sha256` published beside it."""
    name = release.installer
    if not name:
        raise UpdateError(f"Release {release.version} has no Windows installer.")
    sums = release.assets.get(name + ".sha256")
    if not sums:
        raise UpdateError(f"Release {release.version} has no {name}.sha256 to check the installer against.")
    sha = fetch(sums).decode(errors="replace").split()
    if not sha or not re.fullmatch(r"[0-9a-fA-F]{64}", sha[0]):
        raise UpdateError(f"{name}.sha256 doesn't hold a SHA-256.")
    return download(release.assets[name], cache / "installers" / name, sha[0], progress)


# -- what can be flashed --------------------------------------------------------


@dataclass
class BoardFirmware:
    """What the board said it runs: `acc3l3rator 0.2.0 (storage format 1, protocol 1)`."""
    version: str
    storage_format: int
    protocol: int


FIRMWARE_RE = re.compile(r"^acc3l3rator (\S+)(?: \(storage format (\d+), protocol (\d+)\))?\s*$")


def parse_firmware_line(line: str) -> BoardFirmware | None:
    m = FIRMWARE_RE.match(line)
    if not m or version_key(m.group(1)) is None:
        return None
    storage, protocol = (int(m.group(2)), int(m.group(3))) if m.group(2) else OLD_FIRMWARE_FORMATS
    return BoardFirmware(m.group(1), storage, protocol)


def protocol_problem(protocol: int, what: str) -> str:
    """Why this app can't drive firmware speaking `protocol`, or ""."""
    oldest, newest = APP_PROTOCOLS
    if protocol > newest:
        return (f"{what} speaks a newer serial protocol ({protocol}) than this app knows ({newest}): "
                "update the app.")
    if protocol < oldest:
        return (f"{what} speaks an old serial protocol ({protocol}) that this app no longer supports "
                f"(it needs {oldest} or newer): flash newer firmware.")
    return ""


def compatibility(manifest: dict, app_version: str, board: BoardFirmware | None) -> tuple[list[str], list[str]]:
    """(reasons not to flash, things to say first) for flashing a release."""
    blockers, warnings = [], []
    v = manifest["version"]
    problem = protocol_problem(manifest["protocol"], f"Firmware {v}")
    if problem:
        blockers.append(problem)
    elif app_version and newer(manifest["min_app"], app_version):
        blockers.append(f"Firmware {v} needs app {manifest['min_app']} or newer; this is {app_version}. "
                        "Update the app first.")
    if board is None:
        warnings.append("The board's firmware isn't known (connect to it first to check): if this release "
                        "stores runs differently, runs on the board may not read back.")
    else:
        if board.storage_format != manifest["storage_format"]:
            warnings.append(f"Firmware {v} stores runs differently from the board's {board.version} (storage "
                            f"format {manifest['storage_format']}, not {board.storage_format}): the runs on "
                            "the board may not read back after flashing. Download them first.")
        if board.version == v:
            warnings.append(f"The board already runs {v}.")
        elif newer(board.version, v):
            warnings.append(f"{v} is older than the board's {board.version}: this rolls it back.")
    return blockers, warnings


def newest_app_update(releases: list[Release], app_version: str) -> Release | None:
    """The newest full release newer than this app, if any."""
    return next((r for r in releases if not r.prerelease and newer(r.version, app_version)), None)


# -- checking once a day ------------------------------------------------------------


class CheckSchedule:
    """Remembers when releases were last checked, so the app checks at most once a day."""

    def __init__(self, path: Path):
        self.path = path

    def _read(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def due(self, now: float | None = None) -> bool:
        last = self._read().get("last_check", 0)
        now = time.time() if now is None else now
        return not isinstance(last, (int, float)) or not 0 <= now - last < CHECK_EVERY_S

    def checked(self, now: float | None = None) -> None:
        data = self._read() | {"last_check": time.time() if now is None else now}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(data), encoding="utf-8")
        except OSError:
            pass


# -- updating the app -----------------------------------------------------------------

INSTALLER_ARGS = ["/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"]


def can_self_update(frozen: bool) -> bool:
    """Only an installed Windows app can replace itself (with its installer)."""
    return frozen and os.name == "nt"


def start_installer(path: Path) -> None:
    """Starts the installer on its own, to replace this app once it exits;
    the installer starts the new version when it's done. The caller quits."""
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    try:
        subprocess.Popen([str(path), *INSTALLER_ARGS], creationflags=flags, close_fds=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as e:
        raise UpdateError(f"Couldn't start the installer: {e}") from e


def app_version(root: Path, frozen: bool) -> str:
    """This app's version: written into a packaged app, else Cargo.toml's
    (one version for the app and the firmware). "" if neither is there."""
    try:
        if frozen:
            return (root / "version.txt").read_text(encoding="utf-8").strip()
        m = re.search(r'^version\s*=\s*"([^"]+)"', (root / "Cargo.toml").read_text(encoding="utf-8"), re.M)
        return m.group(1) if m else ""
    except OSError:
        return ""


if __name__ == "__main__":  # a quick look at a feed: python3 tools/updates.py [feed]
    url = feed_url(sys.argv[1] if len(sys.argv) > 1 else None)
    if not url:
        sys.exit(f"No feed: set {FEED_ENV}, or pass owner/repo or a folder.")
    for rel in list_releases(url):
        print(rel.label, "firmware" if rel.manifest else f"no firmware: {rel.problem}",
              "+ installer" if rel.installer else "")
