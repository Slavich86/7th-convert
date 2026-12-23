# 7th VFX convertor: instructions for coding agents

Desktop media converter: Python 3.11+ / PySide6 interface, FFmpeg conversion and a
Rust preview player (`rust/player`). This file explains how to run, build and update it.

## Requirements

- Python 3.11 or newer; `ffmpeg` and `ffprobe` on `PATH` (or both in `~/.local/bin` on Linux).
- Optional: `uv` (faster installation), Rust/Cargo (only to build the player).
- A compatible Linux player binary is included in `seventh_convert/bin/`.
- Ask the user before installing system packages. Do not run commands with `sudo` on your own.

## Run

Run from the folder that contains this file:

```bash
./7th-vfx-convertor.sh        # Linux and macOS
```

```powershell
.\7th-vfx-convertor.bat       # Windows
```

The launcher creates `.venv`, installs `requirements.txt`, builds the player if it is
missing or outdated and Cargo is available, then opens the window. The window needs a
graphical session. Once `.venv` exists, the program can also be started directly:

```bash
.venv/bin/python -m seventh_convert.ui
```

## Build the player

```bash
.venv/bin/python -m seventh_convert.build_player
```

The command builds `rust/player` in release mode and installs the result as
`seventh_convert/bin/seventh-player` (`.exe` on Windows). It does nothing when the binary
is already current. Install Rust with <https://rustup.rs>; the toolchain version is pinned
in `rust/player/rust-toolchain.toml`. Without a player binary the program uses Qt preview.

## Command line

```bash
.venv/bin/python -m seventh_convert presets
.venv/bin/python -m seventh_convert probe input.mov
.venv/bin/python -m seventh_convert convert input.mov output.mp4 --preset h264_mp4 --in 00:00:01 --out 00:00:03
.venv/bin/python -m seventh_convert convert "shot.%04d.exr" output.mov --preset prores_hq_mov --fps 24
```

In is included, Out is excluded. Never write over source media; `--overwrite` only
replaces previous results.

## Check without a window

```bash
QT_QPA_PLATFORM=offscreen .venv/bin/python -c "import seventh_convert.ui; print('ok')"
cargo test --manifest-path rust/player/Cargo.toml --locked
```

After changing conversion code, convert a short file and inspect the result with
`ffprobe`: frame count, duration, size and pixel format.

## Update

- In the program (Linux): `Help → Update`. It works for Git clones and for folders
  unpacked from a ZIP. Do not edit files while it runs.
- Git clone by hand: `git pull --ff-only`, then start the launcher.
- Settings and presets are stored outside this folder and survive updates.

## Code map

- `seventh_convert/ui.py`: window, queue and settings.
- `seventh_convert/command_builder.py`, `converter.py`: FFmpeg arguments and execution.
- `seventh_convert/color_transform.py`: OCIO transforms shared by preview and export.
- `seventh_convert/player.py`, `preview_controller.py`: connection to the Rust player.
- `seventh_convert/self_update.py`: updater.
- `rust/player/src/`: playback engine.
