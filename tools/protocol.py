#!/usr/bin/env python3
"""Keeps PROTOCOL (src/config.rs) honest.

The serial protocol is everything the desktop app relies on in the firmware:

- every line it prints: the format strings of `println!`/`print!` in
  src/bin/main.rs (status, the run list, settings, the live readout, and a
  dump's header and CSV rows);
- the commands it accepts, from the console's `match`;
- the names `status` prints for its state and storage (src/status.rs);
- the keys and words of the settings file the app writes to the board
  (src/settings.rs).

tools/serial-protocol.txt records all of that for the current PROTOCOL.
`check` (run by the tests and before every release) fails when the firmware
no longer matches it. Then decide:

- Would an app that knows the recorded protocol misread or misdrive the new
  firmware? A command or settings key renamed or removed, a line the app
  parses reworded, a CSV column or header key changed or moved, a value that
  now means something else. Then bump PROTOCOL in src/config.rs, raise
  APP_PROTOCOLS in tools/updates.py to match (and its oldest, if this app
  drops the old one), and `record`.
- Or do old apps still work: the wording of a message the app doesn't
  parse, a new command, line or settings key that older apps can ignore?
  Then `record --compatible`, keeping the number.

    python3 tools/protocol.py check
    python3 tools/protocol.py record [--compatible]
"""

from __future__ import annotations

import argparse
import difflib
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RECORD = Path("tools") / "serial-protocol.txt"
HEADER = """\
# The firmware's serial protocol, as tools/protocol.py reads it from the
# source. Recorded for the PROTOCOL below: see tools/protocol.py before
# changing it. Don't edit by hand: `python3 tools/protocol.py record`.
"""


def rust_string(src: str, i: int) -> tuple[str, int]:
    """The Rust string literal starting at src[i] (a `"`), as written but
    with `\\`-newline continuations joined, and the index after it."""
    assert src[i] == '"'
    out, j = [], i + 1
    while src[j] != '"':
        if src[j] == "\\":
            if src[j + 1] == "\n":  # continuation: drop the newline and the next line's indent
                j += 2
                while src[j] in " \t":
                    j += 1
                continue
            out.append(src[j:j + 2])
            j += 2
        else:
            out.append(src[j])
            j += 1
    return "".join(out), j + 1


def strip_comments(src: str) -> str:
    return re.sub(r"//[^\n]*", "", src)


def surface(root: Path = ROOT) -> list[str]:
    """The protocol, one sorted line per item."""
    main = (root / "src" / "bin" / "main.rs").read_text(encoding="utf-8")
    items = set()
    for m in re.finditer(r"\bprint(?:ln)?!\s*\(\s*", main):
        if main[m.end()] == '"':
            items.add("print: " + rust_string(main, m.end())[0])
    for m in re.finditer(r'\(\s*"(\w+)"\s*,\s*(_|None|Some\(\s*(?:"(\w+)"|\w+)\s*\))\s*\)\s*=>', main):
        name, arg, word = m.groups()
        items.add("command: " + name + (f" {word}" if word else " <arg>" if arg.startswith("Some") else ""))
    status = strip_comments((root / "src" / "status.rs").read_text(encoding="utf-8"))
    for enum in ("Status", "StorageHealth"):
        body = re.search(rf"pub enum {enum} \{{(.*?)\n\}}", status, re.S).group(1)
        for name in re.findall(r"\b([A-Z]\w*)\s*(?:\{[^}]*\})?\s*,", body):
            items.add(f"state: {enum}::{name}")
    settings = strip_comments((root / "src" / "settings.rs").read_text(encoding="utf-8"))
    for word in re.findall(r'"(\w+)"\s*=>', settings):
        items.add(f"settings word: {word}")
    return sorted(items)


def protocol_number(root: Path = ROOT) -> int:
    m = re.search(r"pub const PROTOCOL: u16 = (\d+);", (root / "src" / "config.rs").read_text(encoding="utf-8"))
    if not m:
        raise SystemExit("src/config.rs has no `pub const PROTOCOL: u16`")
    return int(m.group(1))


def render(protocol: int, items: list[str]) -> str:
    return HEADER + f"protocol {protocol}\n" + "".join(i + "\n" for i in items)


def recorded(root: Path = ROOT) -> tuple[int | None, list[str]]:
    try:
        lines = (root / RECORD).read_text(encoding="utf-8").splitlines()
    except OSError:
        return None, []
    number = next((int(ln.split()[1]) for ln in lines if ln.startswith("protocol ")), None)
    return number, [ln for ln in lines if ln and not ln.startswith(("#", "protocol "))]


def diff(old: list[str], new: list[str]) -> str:
    return "\n".join(ln for ln in difflib.unified_diff(old, new, "recorded", "firmware", lineterm="", n=0)
                     if not ln.startswith("@@"))


def check(root: Path = ROOT) -> str:
    """"" if the record matches the firmware, else what to do."""
    number, items = recorded(root)
    now, current = protocol_number(root), surface(root)
    if number is None:
        return f"No {RECORD}: run `python3 tools/protocol.py record`."
    if items != current and number == now:
        return (f"The firmware's serial protocol changed, but PROTOCOL is still {now}:\n\n{diff(items, current)}\n\n"
                f"If an app that knows protocol {now} would misread or misdrive this firmware, bump PROTOCOL in "
                "src/config.rs and APP_PROTOCOLS in tools/updates.py, then `python3 tools/protocol.py record`. "
                "If old apps still work, `python3 tools/protocol.py record --compatible`. "
                "See tools/protocol.py for which is which.")
    if number != now:
        return f"PROTOCOL is {now} but {RECORD} records {number}: run `python3 tools/protocol.py record`."
    return ""


def record(root: Path = ROOT, compatible: bool = False) -> str:
    """Writes the record. Refuses a changed protocol under the same number
    unless it's declared compatible."""
    number, items = recorded(root)
    now, current = protocol_number(root), surface(root)
    if number == now and items and items != current and not compatible:
        raise SystemExit(check(root))
    (root / RECORD).write_text(render(now, current), encoding="utf-8")
    return f"Recorded protocol {now} ({len(current)} items) in {RECORD}."


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check", help="fail if the firmware's protocol doesn't match the record")
    r = sub.add_parser("record", help="record the firmware's protocol")
    r.add_argument("--compatible", action="store_true",
                   help="the protocol changed, but apps that know this PROTOCOL still work")
    args = ap.parse_args(argv)
    if args.cmd == "check":
        problem = check()
        if problem:
            sys.exit(problem)
        print(f"Protocol {protocol_number()} matches {RECORD}.")
    else:
        print(record(compatible=args.compatible))


if __name__ == "__main__":
    main()
