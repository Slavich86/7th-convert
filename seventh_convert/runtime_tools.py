from __future__ import annotations

import os
from pathlib import Path
import sys


def configure_media_tools() -> None:
    """Expose a Linux user FFmpeg pair to Python and inherited player processes."""
    if not sys.platform.startswith("linux"):
        return
    directory = Path.home() / ".local" / "bin"
    if not all((directory / name).is_file() and os.access(directory / name, os.X_OK)
               for name in ("ffmpeg", "ffprobe")):
        return
    entries = os.environ.get("PATH", os.defpath).split(os.pathsep)
    local = str(directory)
    os.environ["PATH"] = os.pathsep.join([local, *(entry for entry in entries if entry != local)])
