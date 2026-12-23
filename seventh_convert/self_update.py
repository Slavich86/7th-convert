"""Detached Linux updater; copied outside the checkout before it is changed."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request

ARCHIVE_URL = "https://github.com/Slavich86/7th-convert/archive/refs/tags/{tag}.tar.gz"
PLAYER_DIR = "seventh_convert/bin"
PREVIOUS = ".previous-version"


def git(repo: Path, *arguments: str) -> str:
    result = subprocess.run(["git", *arguments], cwd=repo, capture_output=True,
                            text=True, check=True, timeout=120)
    return result.stdout.strip()


def is_checkout(repo: Path) -> bool:
    return (repo / ".git").exists()


def check_checkout(repo: Path) -> None:
    # A locally rebuilt player is a build result, not a user's change.
    if is_checkout(repo) and git(repo, "status", "--porcelain", "--untracked-files=normal",
                                 "--", ".", f":(exclude){PLAYER_DIR}"):
        raise RuntimeError("Local changes detected. Commit or stash them before updating.")
    if not (repo / ".venv/bin/python").exists():
        raise RuntimeError("The project's .venv/bin/python is missing.")


def terminal_command(command: list[str]) -> list[str]:
    for name, separator in (
        ("x-terminal-emulator", "-e"), ("gnome-terminal", "--"),
        ("konsole", "-e"), ("xfce4-terminal", "-x"),
        ("kitty", "--"), ("alacritty", "-e"), ("foot", "--"), ("xterm", "-e"),
    ):
        executable = shutil.which(name)
        if executable:
            return [executable, separator, *command]
    raise RuntimeError("No supported terminal found. Install xterm or another Linux terminal.")


def launch_update(repo: Path, tag: str, log_dir: Path) -> Path:
    if not sys.platform.startswith("linux"):
        raise RuntimeError("Automatic updates are available only on Linux.")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]*", tag):
        raise ValueError("Invalid release tag")
    check_checkout(repo)
    # Check terminal availability before creating the detached updater's files.
    terminal_command([])
    directory = Path(tempfile.mkdtemp(prefix="7th-convert-update-"))
    script = directory / "updater.py"
    shutil.copy2(__file__, script)
    log_dir.mkdir(parents=True, exist_ok=True)
    config = {
        "repo": str(repo), "tag": tag, "parent_pid": os.getpid(),
        "log": str(log_dir / f"update-{directory.name}.log"),
    }
    config_path = directory / "config.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    subprocess.Popen(terminal_command([sys.executable, str(script), "--config", str(config_path)]),
                     cwd=directory, start_new_session=True)
    return directory


def update_checkout(repo: Path, tag: str, run) -> None:
    check_checkout(repo)
    run(["git", "fetch", "origin", f"refs/tags/{tag}:refs/tags/{tag}"])
    target = git(repo, "rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}")
    # Reject divergent or ahead checkouts: never discard local commits.
    git(repo, "merge-base", "--is-ancestor", "HEAD", target)
    check_checkout(repo)
    if git(repo, "status", "--porcelain", "--untracked-files=no", "--", PLAYER_DIR):
        run(["git", "checkout", "HEAD", "--", PLAYER_DIR])
    run(["git", "merge", "--ff-only", target])
    install_dependencies(repo, run)


def download_release(tag: str, directory: Path) -> Path:
    """Download and unpack a release; return the folder with its files."""
    archive = directory / "release.tar.gz"
    with urllib.request.urlopen(ARCHIVE_URL.format(tag=tag), timeout=60) as response, archive.open("wb") as handle:
        shutil.copyfileobj(response, handle)
    return unpack_release(archive, directory / "release")


def unpack_release(archive: Path, destination: Path) -> Path:
    with tarfile.open(archive) as package:
        for member in package.getmembers():
            path = Path(member.name)
            if not (member.isfile() or member.isdir()) or path.is_absolute() or ".." in path.parts:
                raise RuntimeError(f"Unexpected item in the release archive: {member.name}")
        options = {"filter": "data"} if hasattr(tarfile, "data_filter") else {}
        package.extractall(destination, **options)
    folders = list(destination.iterdir())
    if len(folders) != 1 or not folders[0].is_dir():
        raise RuntimeError("Unexpected release archive layout")
    return folders[0]


def update_download(repo: Path, tag: str, run, fetch=download_release) -> None:
    """Update a folder unpacked from a ZIP. Any failure restores the previous files."""
    check_checkout(repo)
    with tempfile.TemporaryDirectory(prefix=".7th-update-", dir=repo) as temporary:
        release = fetch(tag, Path(temporary))
        version = re.search(r'__version__ = "([^"]+)"', (release / "seventh_convert/__init__.py").read_text(encoding="utf-8"))
        if version is None or version[1] != tag.removeprefix("v"):
            raise RuntimeError(f"The downloaded release does not match {tag}")
        items = sorted(release.iterdir())
        if any(item.name in {".git", ".venv", "logs", PREVIOUS} for item in items):
            raise RuntimeError("The release archive contains local working files")
        backup = Path(temporary) / "previous"
        backup.mkdir()
        installed: list[Path] = []
        try:
            for item in items:
                target = repo / item.name
                if target.exists() or target.is_symlink():
                    target.rename(backup / item.name)
                item.rename(target)
                installed.append(target)
            install_dependencies(repo, run)
        except BaseException:
            for target in installed:
                shutil.rmtree(target) if target.is_dir() else target.unlink()
            for item in list(backup.iterdir()):
                item.rename(repo / item.name)
            raise
        # Keep one previous version: files edited inside the folder are not lost.
        shutil.rmtree(repo / PREVIOUS, ignore_errors=True)
        backup.rename(repo / PREVIOUS)


def install_dependencies(repo: Path, run) -> None:
    python = str(repo / ".venv/bin/python")
    uv = shutil.which("uv")
    if uv:
        run([uv, "pip", "install", "--python", python, "--link-mode=copy", "-r", "requirements.txt"])
    else:
        run([python, "-m", "pip", "install", "-r", "requirements.txt"])
    run([python, "-m", "seventh_convert.build_player", "--if-available"])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args()
    directory = args.config.parent
    config = json.loads(args.config.read_text(encoding="utf-8"))
    repo = Path(config["repo"])
    with Path(config["log"]).open("a", encoding="utf-8", buffering=1) as log:
        def report(message):
            print(message, flush=True)
            log.write(message + "\n")

        def run(command):
            report("$ " + repr(command))
            process = subprocess.Popen(command, cwd=repo, stdout=subprocess.PIPE,
                                       stderr=subprocess.STDOUT, text=True)
            try:
                assert process.stdout is not None
                for line in process.stdout:
                    print(line, end="", flush=True)
                    log.write(line)
                code = process.wait()
            finally:
                if process.stdout:
                    process.stdout.close()
            if code:
                raise RuntimeError(f"Command failed (exit {code}): {command!r}")

        try:
            report(f"Updating 7th VFX convertor to {config['tag']}\nLog: {config['log']}")
            (directory / "ready").touch()
            deadline = time.monotonic() + 60
            while True:
                if (directory / "cancel").exists():
                    raise RuntimeError("Update cancelled; the converter was not closed.")
                try:
                    os.kill(config["parent_pid"], 0)
                except ProcessLookupError:
                    break
                if time.monotonic() >= deadline:
                    raise RuntimeError("The converter did not exit within 60 seconds. No files were changed.")
                time.sleep(0.1)  # Poll process termination, bounded by the deadline.
            update = update_checkout if is_checkout(repo) else update_download
            update(repo, config["tag"], run)
            report("Update complete. Restarting converter...")
            subprocess.Popen([str(repo / ".venv/bin/python"), "-m", "seventh_convert.ui"],
                             cwd=repo, start_new_session=True, stdout=log, stderr=log)
            return 0
        except Exception as exc:
            report(f"Update failed: {exc}")
            if isinstance(exc, subprocess.CalledProcessError):
                report(exc.stderr or exc.stdout or "Git command failed.")
            report("The converter was not restarted. See the log above; correct the error and launch it again.")
            try:
                input("Press Enter to close this terminal...")
            except EOFError:
                pass
            return 1


if __name__ == "__main__":
    raise SystemExit(main())
