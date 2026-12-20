# PyInstaller spec: freezes tools/gui.py into dist/acc3l3rator/, a folder that
# runs on a machine with no Python, Rust or espflash. Inside it go
# partitions.csv, the release firmware (as firmware/acc3l3rator.elf) and
# espflash. Build it on the OS it is for (PyInstaller can't cross-compile),
# from the repo root, after `cargo build --release`:
#
#   uv run --with pyinstaller --with pyserial --with matplotlib \
#       pyinstaller --noconfirm tools/acc3l3rator.spec
#
# ESPFLASH and FIRMWARE override where espflash and the ELF come from.
# Wrap the folder in an installer with installer/acc3l3rator.iss (Windows).
# Folder mode, not one file: one file unpacks itself on every launch, starts
# slower and trips antivirus more often (docs/windows-app-design.md).

import os
import re
import shutil
import sys
from pathlib import Path

ROOT = Path(SPECPATH).resolve().parent

# Pythons that bundle Tcl/Tk (python-build-standalone: uv, mise) can't find it
# from a virtualenv, and PyInstaller then leaves tkinter out ("tkinter
# installation is broken"). gui.py works around the same thing at run time.
if "TCL_LIBRARY" not in os.environ:
    for tcl in sorted((Path(sys.base_prefix) / "lib").glob("tcl[89].*"), reverse=True):
        if (tcl / "init.tcl").is_file():
            os.environ["TCL_LIBRARY"] = str(tcl)
            tk_dir = tcl.parent / tcl.name.replace("tcl", "tk", 1)
            if tk_dir.is_dir():
                os.environ.setdefault("TK_LIBRARY", str(tk_dir))
            break
SUFFIX = ".exe" if os.name == "nt" else ""

firmware = Path(os.environ.get("FIRMWARE") or
                ROOT / "target" / "riscv32imc-unknown-none-elf" / "release" / "acc3l3rator")
if not firmware.is_file():
    raise SystemExit(f"No firmware at {firmware}: run `cargo build --release` first, or set FIRMWARE.")
espflash = os.environ.get("ESPFLASH") or shutil.which("espflash") or str(Path.home() / ".cargo" / "bin" / f"espflash{SUFFIX}")
if not Path(espflash).is_file():
    raise SystemExit("espflash not found: install it (cargo install espflash), or set ESPFLASH.")
# PyInstaller reads relative paths from this file's folder, not the working one.
espflash = str(Path(espflash).resolve())

# PyInstaller copies files under their own names, so the ELF gets its
# `.elf` name in a staging folder first.
stage = Path(workpath) / "stage"
(stage / "firmware").mkdir(parents=True, exist_ok=True)
shutil.copy2(firmware, stage / "firmware" / "acc3l3rator.elf")
# The app's version (shared with the firmware), for update checks.
version = re.search(r'^version\s*=\s*"([^"]+)"', (ROOT / "Cargo.toml").read_text(), re.M).group(1)
(stage / "version.txt").write_text(version + "\n")

a = Analysis(
    [str(ROOT / "tools" / "gui.py")],
    binaries=[(espflash, ".")],
    datas=[
        (str(ROOT / "partitions.csv"), "."),
        (str(stage / "firmware" / "acc3l3rator.elf"), "firmware"),
        (str(stage / "version.txt"), "."),
    ],
    # PIL._tkinter_finder: matplotlib's toolbar icons go through PIL.ImageTk.
    hiddenimports=["mpl_toolkits.mplot3d", "PIL._tkinter_finder"],
    excludes=["PyQt5", "PyQt6", "PySide2", "PySide6", "IPython", "pytest"],
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="acc3l3rator",
    console=False,
    upx=False,
)
coll = COLLECT(exe, a.binaries, a.datas, name="acc3l3rator", upx=False)
