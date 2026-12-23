from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from .sequence import first_sequence_frame


def probe(input_path: Path) -> dict[str, Any]:
    probe_path = input_path if input_path.exists() else first_sequence_frame(input_path)
    if probe_path is None:
        raise FileNotFoundError(f"Input does not exist: {input_path}")

    args = [
        "ffprobe",
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        "-show_chapters",
        str(probe_path),
    ]
    completed = subprocess.run(args, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL,
                               capture_output=True, check=False)
    if completed.returncode != 0:
        raise RuntimeError(completed.stderr.strip() or "ffprobe failed")
    return json.loads(completed.stdout)


def duration_seconds(probe_json: dict[str, Any]) -> float | None:
    duration = probe_json.get("format", {}).get("duration")
    if duration is None:
        return None
    try:
        return float(duration)
    except (TypeError, ValueError):
        return None


def video_stream(probe_json: dict[str, Any] | None) -> dict[str, Any]:
    return next((stream for stream in (probe_json or {}).get("streams", [])
                 if stream.get("codec_type") == "video"), {})


def audio_codecs(probe_json: dict[str, Any] | None) -> list[str]:
    """Codec of every audio stream; empty text marks one FFmpeg does not recognise."""
    names = [str(stream.get("codec_name") or "") for stream in (probe_json or {}).get("streams", [])
             if stream.get("codec_type") == "audio"]
    return ["" if name in {"none", "unknown"} else name for name in names]


def usable_audio_tracks(probe_json: dict[str, Any] | None) -> list[int]:
    return [index for index, codec in enumerate(audio_codecs(probe_json)) if codec]


def source_is_rgb(probe_json: dict[str, Any] | None) -> bool:
    return str(video_stream(probe_json).get("pix_fmt") or "").startswith(
        ("rgb", "bgr", "gbr", "argb", "abgr", "0rgb", "0bgr", "x2rgb", "x2bgr", "pal8"))


def sample_aspect_ratio(probe_json: dict[str, Any] | None) -> float:
    try:
        width, height = str(video_stream(probe_json).get("sample_aspect_ratio") or "1:1").split(":")
        ratio = int(width) / int(height)
    except (ValueError, ZeroDivisionError):
        return 1.0
    return ratio if ratio > 0 else 1.0


def source_timecode(probe_json: dict[str, Any] | None) -> str | None:
    holders = [video_stream(probe_json), *(probe_json or {}).get("streams", []), (probe_json or {}).get("format", {})]
    for holder in holders:
        value = (holder.get("tags") or {}).get("timecode")
        if value:
            return str(value)
    return None
