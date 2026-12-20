# acc3l3rator: Windows app with firmware updates

Design doc · 2026-12-20 · Status: built, not yet released (no GitHub repo yet). The app, `tools/updates.py`, `tools/release.py`, `installer/acc3l3rator.iss` and `.github/workflows/release.yml` implement it; the README says how to use them. Until the repo exists, `ACC3L3RATOR_RELEASES` points the app at a local feed.

## Summary

Ship the acc3l3rator desktop tool as a normal Windows installer that carries its own flasher, so someone with no Rust or Python setup can install it, flash the logger, and pull runs. Firmware is built in CI and published as GitHub Releases; the app lists those releases and can flash any of them, newer or older. Releasing stays one command: `git tag vX.Y.Z && git push --tags`.

**Goals**

- One `acc3l3rator-setup.exe`: Start menu entry, desktop icon, uninstaller, no other installs.
- Flash any published firmware version from the app, including rolling back.
- Never lose runs stored on the board when flashing.
- The app tells the user when a newer app or firmware exists, and updates itself in one click.

**Non-goals**

- Building firmware on the user's machine. Only prebuilt firmware is flashed.
- Over-the-air (Wi-Fi) firmware updates. Flashing stays over USB.
- macOS and Linux installers. The same design extends to them later; Linux users can run `tools/gui.py` today.

## Background

Today everything assumes a developer machine with the repo checked out.

| Piece | Today | What it needs |
| --- | --- | --- |
| Firmware | Rust (esp-hal), built with `cargo build --release` for `riscv32imc-unknown-none-elf` | Rust toolchain |
| Flashing | `espflash flash --partition-table partitions.csv`; the `runlog` partition at `0x110000` (1.5 MiB) holds up to 8 runs | espflash, cargo |
| Desktop tool | `tools/gui.py`: Tkinter + pyserial + matplotlib, run with `uv run` | Python, the repo |
| Paths | ELF from `target/`, CSVs to `runs/` in the repo | The repo layout |

The board is a XIAO ESP32-C3 using its built-in USB serial (VID `0x303A`). The firmware prints `acc3l3rator <version> (storage format N, protocol N)` at boot and on `status`, so a host can see the installed version (firmware before 0.1.0's release printed only `acc3l3rator <version>`, read as format 1, protocol 1).

## Packaging the app for Windows

Use PyInstaller to freeze the app into a folder, then Inno Setup to wrap that folder in one installer.

1. **PyInstaller, folder mode.** Produces `acc3l3rator\acc3l3rator.exe` with Python, Tk, pyserial, matplotlib, the bundled `espflash.exe` and one firmware ELF inside. Folder mode, not `--onefile`: onefile unpacks to a temp folder on every launch, starts slower, and trips antivirus false positives more often.
2. **Inno Setup.** Wraps the folder into `acc3l3rator-setup.exe`: installs per user under `%LOCALAPPDATA%\Programs` (no admin prompt), adds Start menu and desktop shortcuts, registers an uninstaller, and supports `/VERYSILENT` for self-updates.
3. **Build on Windows.** PyInstaller cannot cross-compile, so the installer is built on a GitHub Actions `windows-latest` runner.

**No driver install.** The ESP32-C3's USB serial is standard CDC-ACM; Windows 10 and 11 load their built-in driver and the board appears as a COM port. The app's port detection matches VID `0x303A`, which works unchanged on Windows.

**SmartScreen.** An unsigned installer shows "Windows protected your PC" on first run; the user clicks More info, then Run anyway. Acceptable for friends. Signing removes it: Azure Trusted Signing is the cheapest current option, and needs an identity check.

## Flashing without Rust

The app bundles `espflash.exe` and flashes a prebuilt ELF with `partitions.csv`, exactly as developers do today.

| Option | For | Against | Choice |
| --- | --- | --- | --- |
| Bundle `espflash.exe` | Same tool and bootloader as development; prebuilt Windows binary on its GitHub releases; MIT/Apache licence | A second executable to ship and pin | **Chosen** |
| `esptool` as a Python library | Pure Python, freezes into the app | GPL-2.0: redistributing it in the bundle brings GPL obligations; different bootloader path from development | Rejected |
| Merged full-flash `.bin` | One file to write | Padded to full flash size by default, so it erases every stored run | Rejected |

**Stored runs must survive.** espflash writes the bootloader, partition table and app (`0x0` to `0x10FFFF`) and never touches `runlog` at `0x110000`. Any change to the flashing path must keep that property; a test flash with a run on the board is part of the release checklist.

**Offline use.** The installer carries the firmware it was built with, so a fresh install can flash without a network.

## Firmware updates and rollback

Every GitHub Release carries the firmware ELF, `partitions.csv` and a `manifest.json`; the app lists releases and flashes whichever one the user picks.

```json
{
  "version": "0.3.0",
  "elf": "acc3l3rator-0.3.0.elf",
  "sha256": "<hex>",
  "partitions": "partitions.csv",
  "partitions_sha256": "<hex>",
  "storage_format": 1,
  "protocol": 1,
  "min_app": "0.2.0",
  "notes": "Trigger hold configurable; faster dump"
}
```

The app's flow:

1. Read `https://api.github.com/repos/<owner>/<repo>/releases`, keep those with a manifest, and show them newest first beside the installed version (from the boot banner).
2. Download the chosen ELF to `%LOCALAPPDATA%\acc3l3rator\firmware\<version>\` and check its SHA-256 against the manifest. A mismatch stops here.
3. If `storage_format` differs from the installed firmware's, warn that stored runs may become unreadable and offer to download all runs first. Offer that download before any flash regardless.
4. Flash with the bundled espflash, reconnect, and confirm the boot banner shows the new version.

**Rollback** is the same flow with an older release. It is safe as long as `storage_format` and `protocol` match; step 3 covers the case where they do not.

**Compatibility rules**

- `storage_format` increments whenever the on-flash run layout changes. New firmware should read the previous format or migrate it.
- `protocol` increments whenever serial commands or the CSV format change in a way the app must know about. `tools/protocol.py` records the protocol as read from the firmware source in `tools/serial-protocol.txt`, and its check (in the tests and the release workflow) fails until any change is either given a new number or declared compatible. The app speaks a range, `APP_PROTOCOLS`, so it keeps driving older firmware across a bump until the oldest is raised on purpose.
- `min_app` is the oldest app that can drive this firmware; an older app says "update the app first" instead of flashing.

## Updating the app itself

The app downloads the new installer, starts it silently, and exits; the installer replaces the files and relaunches the app. Windows will not let a running `.exe` overwrite itself, so a separate process must do the swap, and the installer already is one.

| Approach | Effort | User experience | Choice |
| --- | --- | --- | --- |
| Notify only: "Version X is available" with a link | Lowest | Manual download and install | Fallback if the silent install fails |
| Download `setup.exe`, run with `/VERYSILENT /SUPPRESSMSGBOXES`, exit, relaunch | Low | One click | **Chosen** |
| Update framework (`tufup` for PyInstaller) | High | Delta updates, signed metadata | Overkill for a few users |

The check runs at startup and at most once a day, never while flashing or downloading a run. The app verifies the installer's SHA-256 against the `<installer>.sha256` published with the release before running it (the manifest is written before the installer exists, so it can't carry it).

## Release pipeline

One GitHub Actions workflow, triggered by a `v*` tag, builds both artifacts and publishes them as one release.

```mermaid
flowchart TD
    tag["<b>Tag pushed</b><br/>git tag v0.3.0<br/>git push --tags"]
    fw["<b>Firmware job (Ubuntu)</b><br/>cargo build --release<br/>writes manifest.json"]
    inst["<b>Installer job (Windows)</b><br/>PyInstaller + Inno Setup<br/>bundles ELF + espflash"]
    rel["<b>GitHub Release v0.3.0</b><br/>firmware ELF · manifest.json · partitions.csv · setup.exe"]
    app["<b>App on a friend's PC</b><br/>lists releases, checks SHA-256<br/>updates itself via setup.exe"]
    board["<b>XIAO ESP32-C3</b><br/>new firmware at 0x0<br/>runs kept at 0x110000"]

    tag --> fw
    fw -- ELF --> inst
    fw -- uploads assets --> rel
    inst --> rel
    rel -- checks daily --> app
    app -- flash over USB --> board
```

The Windows job waits for the firmware job, so the installer bundles the same ELF the release publishes. Every app reads that release to flash firmware and to update itself.

## Changes to the code

Most of the work is in `tools/gui.py`; the firmware needs one small addition.

**`tools/gui.py`**

- Detect packaged mode with `getattr(sys, "frozen", False)` and locate bundled files through `sys._MEIPASS`.
- In packaged mode, hide "Build first", use the bundled `espflash.exe`, and take firmware from the release list instead of `target/`.
- Save runs to `Documents\acc3l3rator\runs` and cache firmware under `%LOCALAPPDATA%\acc3l3rator`, not inside the repo.
- Add an Updates panel: installed firmware version, a release dropdown with notes, "download all runs before flashing" (on by default), and "check for app updates".
- Add a "download all runs" action that loops `dump` over every run in `list`.
- Keep the developer path working: run from the repo, it behaves as it does today.

**Firmware**

- Print the firmware version, `storage_format` and `protocol` in `status`, so the app can read them without restarting the board.
- Keep these numbers in one place (`src/config.rs` or `Cargo.toml` metadata) so CI can write them into the manifest.

## Risks and open questions

| Risk | Impact | Mitigation |
| --- | --- | --- |
| A flash erases stored runs | Lost track data | Never flash a padded merged image; offer "download all runs" before every flash; release checklist flashes over a stored run |
| Downgrade across a `storage_format` change | Old firmware misreads or overwrites runs | Manifest carries `storage_format`; app warns and offers a backup first |
| A tampered or corrupted download | Bad firmware, or a bad installer run with user rights | HTTPS from GitHub only, SHA-256 from the manifest checked before flashing or running |
| Antivirus flags the frozen app | Friend cannot launch it | PyInstaller folder mode; sign the installer if it keeps happening |
| espflash's CLI changes between versions | Flashing breaks after a bump | Pin the bundled espflash version; bump it deliberately with a test flash |
| The board is in a bad state and won't connect | Cannot flash | Document the BOOT + RESET sequence in the app's error message |

**Open questions**

- [ ] Is the repo public? If it stays private, releases need a separate public repo, because the app cannot hold a token.
- [x] Do the app and the firmware share one version number, or release separately? **One version**, Cargo.toml's: one tag releases both.
- [ ] Sign the installer, or accept the SmartScreen prompt for now?

## Rollout

Four phases, each useful on its own; stop after any of them.

1. **Firmware releases.** CI builds the ELF and manifest on a tag; the GUI gains the release picker and "download all runs". Useful on Linux right away.
   - Done when: flashing an older release from the GUI keeps a stored run readable.
2. **Windows build.** PyInstaller + Inno Setup in CI, with bundled espflash and firmware.
   - Done when: a clean Windows 11 machine installs, flashes and downloads a run with nothing else installed.
3. **Update notices.** The app checks releases and shows "Version X is available".
4. **One-click app updates.** Silent installer run and relaunch.
   - Done when: an installed old version updates itself and keeps its settings.
