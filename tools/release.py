#!/usr/bin/env python3
"""Makes the files of a release, and a local release feed to try updates with.

    # The firmware files of a release, from the last `cargo build --release`:
    python3 tools/release.py assets --out dist/release [--notes "What changed"]

    # Add those (and optionally an installer) to a local feed, which the app
    # reads like GitHub releases: ACC3L3RATOR_RELEASES=dist/feed uv run tools/gui.py
    python3 tools/release.py feed dist/feed dist/release [--installer setup.exe] [--prerelease]

    # The `<file>.sha256` the app checks an installer against:
    python3 tools/release.py sha256 dist/acc3l3rator-setup-0.2.0.exe

The version is Cargo.toml's (the app and the firmware share it). The storage
format and protocol come from src/config.rs, and `min-app` from
[package.metadata.acc3l3rator] in Cargo.toml.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ELF = ROOT / "target" / "riscv32imc-unknown-none-elf" / "release" / "acc3l3rator"


def sha256_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def project_numbers(root: Path = ROOT) -> dict:
    """version, min_app, storage_format and protocol, from where they're kept."""
    cargo = (root / "Cargo.toml").read_text(encoding="utf-8")
    config = (root / "src" / "config.rs").read_text(encoding="utf-8")
    version = re.search(r'^version\s*=\s*"([^"]+)"', cargo, re.M).group(1)
    meta = re.search(r"^\[package\.metadata\.acc3l3rator\]\s*\n((?:[^\[\n].*\n?)*)", cargo, re.M)
    min_app = re.search(r'^min-app\s*=\s*"([^"]+)"', meta.group(1), re.M).group(1) if meta else version

    def const(name):
        m = re.search(rf"pub const {name}: u16 = (\d+);", config)
        if not m:
            raise SystemExit(f"src/config.rs has no `pub const {name}: u16`")
        return int(m.group(1))

    return {"version": version, "min_app": min_app, "storage_format": const("STORAGE_FORMAT"),
            "protocol": const("PROTOCOL")}


def write_assets(out: Path, elf: Path, partitions: Path, numbers: dict, notes: str = "") -> dict:
    """The firmware files of one release, and its manifest.json, in `out`."""
    out.mkdir(parents=True, exist_ok=True)
    v = numbers["version"]
    elf_name = f"acc3l3rator-{v}.elf"
    shutil.copyfile(elf, out / elf_name)
    shutil.copyfile(partitions, out / "partitions.csv")
    manifest = {
        "version": v,
        "elf": elf_name,
        "sha256": sha256_of(out / elf_name),
        "partitions": "partitions.csv",
        "partitions_sha256": sha256_of(out / "partitions.csv"),
        "storage_format": numbers["storage_format"],
        "protocol": numbers["protocol"],
        "min_app": numbers["min_app"],
        "notes": notes,
    }
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def write_sha256(path: Path) -> Path:
    side = path.with_name(path.name + ".sha256")
    side.write_text(f"{sha256_of(path)}  {path.name}\n", encoding="utf-8")
    return side


def add_to_feed(feed: Path, assets: Path, installer: Path | None = None, prerelease: bool = False,
                notes: str | None = None) -> dict:
    """Copies a release's files into `feed/v<version>/` and lists it in
    `feed/releases.json`, shaped like GitHub's releases API, with file: URLs."""
    manifest = json.loads((assets / "manifest.json").read_text(encoding="utf-8"))
    tag = "v" + manifest["version"]
    folder = feed / tag
    if folder.exists():
        shutil.rmtree(folder)
    shutil.copytree(assets, folder)
    if installer:
        shutil.copyfile(installer, folder / installer.name)
        write_sha256(folder / installer.name)
    entry = {
        "tag_name": tag,
        "name": tag,
        "body": manifest.get("notes", "") if notes is None else notes,
        "draft": False,
        "prerelease": prerelease,
        "published_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "html_url": folder.resolve().as_uri(),
        "assets": [{"name": f.name, "browser_download_url": f.resolve().as_uri()}
                   for f in sorted(folder.iterdir()) if f.is_file()],
    }
    index = feed / "releases.json"
    releases = json.loads(index.read_text(encoding="utf-8")) if index.is_file() else []
    releases = [r for r in releases if r.get("tag_name") != tag] + [entry]
    index.write_text(json.dumps(releases, indent=2) + "\n", encoding="utf-8")
    return entry


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("assets", help="the firmware files and manifest of a release")
    a.add_argument("--out", type=Path, default=ROOT / "dist" / "release")
    a.add_argument("--elf", type=Path, default=ELF)
    a.add_argument("--notes", default="")
    a.add_argument("--notes-file", type=Path)
    a.add_argument("--tag", help="fail unless this tag (vX.Y.Z) matches Cargo.toml's version")
    f = sub.add_parser("feed", help="add a release to a local feed")
    f.add_argument("feed", type=Path)
    f.add_argument("assets", type=Path)
    f.add_argument("--installer", type=Path)
    f.add_argument("--prerelease", action="store_true")
    s = sub.add_parser("sha256", help="write <file>.sha256")
    s.add_argument("file", type=Path)
    args = ap.parse_args(argv)

    if args.cmd == "assets":
        numbers = project_numbers()
        if args.tag and args.tag != "v" + numbers["version"]:
            sys.exit(f"Tag {args.tag} doesn't match Cargo.toml's version {numbers['version']}: "
                     "bump the version, commit, then tag.")
        if not args.elf.is_file():
            sys.exit(f"No firmware at {args.elf}: run `cargo build --release` first.")
        notes = args.notes_file.read_text(encoding="utf-8").strip() if args.notes_file else args.notes
        m = write_assets(args.out, args.elf, ROOT / "partitions.csv", numbers, notes)
        print(f"Release {m['version']} in {args.out}: {m['elf']}, partitions.csv, manifest.json")
    elif args.cmd == "feed":
        entry = add_to_feed(args.feed, args.assets, args.installer, args.prerelease)
        print(f"Added {entry['tag_name']} to {args.feed / 'releases.json'}")
    else:
        print(write_sha256(args.file))


if __name__ == "__main__":
    main()
