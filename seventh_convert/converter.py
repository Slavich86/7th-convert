from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from .command_builder import ConvertJob, build_ffmpeg_args
from .exr_metadata import exr_channel_plan, preserve_exr_metadata_for_job
from .ffprobe import duration_seconds, probe
from .media_support import unsupported_ffmpeg_video_reason
from .rates import parse_rate
from .sequence import first_sequence_frame, sequence_frames, sequence_pattern_has_frames, sequence_pattern_to_regex


def validate_job(job: ConvertJob) -> None:
    if not job.input.exists() and not sequence_pattern_has_frames(job.input):
        raise FileNotFoundError(f"Input does not exist: {job.input}")
    if job.audio_input is not None and not job.audio_input.exists():
        raise FileNotFoundError(f"Audio input does not exist: {job.audio_input}")
    ensure_sources_are_safe(job)
    if output_exists_for_job(job) and not job.overwrite:
        raise FileExistsError(f"Output already exists: {job.output}")
    if job.preset.output.get("requires_pattern") and "%" not in job.output.name:
        raise ValueError("Image sequence output must contain a frame pattern such as %04d")
    job.output.parent.mkdir(parents=True, exist_ok=True)


def ensure_sources_are_safe(job: ConvertJob) -> None:
    """Reject an output that can replace any source file, regardless of overwrite."""
    if same_input_and_output(job.input, job.output):
        raise ValueError("Output path must be different from input path")
    sources = sequence_frames(job.input) if "%" in job.input.name else [job.input]
    if job.audio_input is not None:
        sources.append(job.audio_input)
    folder, name = _path_compare_key(job.output)
    pattern = sequence_pattern_to_regex(name)
    folders: dict[Path, Path] = {}
    for source in sources:
        parent = folders.get(source.parent)
        if parent is None:
            parent = folders[source.parent] = _path_compare_key(source)[0]
        source_name = os.path.normcase(source.name)
        if parent == folder and (source_name == name or (pattern is not None and pattern.match(source_name))):
            raise ValueError(f"Output path must be different from input path: it would replace source file {source}")


def output_exists_for_job(job: ConvertJob) -> bool:
    if job.output.exists():
        return True
    if "%" in job.output.name:
        return bool(sequence_frames(job.output))
    return False


@dataclass(frozen=True)
class ConversionResult:
    code: int
    cancelled: bool = False
    error: str = ""


class Conversion:
    """One FFmpeg run shared by the UI queue and the CLI.

    FFmpeg writes next to the destination under a temporary name. Existing results
    are replaced only after a complete success, so failures and cancellation never
    leave a damaged or partial output behind.
    """

    def __init__(
        self,
        job: ConvertJob,
        log: Callable[[str], None] = lambda line: None,
        progress: Callable[[float, str], None] = lambda percent, status: None,
    ) -> None:
        self.job = job
        self.log = log
        self.progress = progress
        self.process: subprocess.Popen | None = None
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True
        process = self.process
        if process is not None and process.poll() is None:
            process.terminate()

    def run(self) -> ConversionResult:
        validate_job(self.job)
        probe_json = probe(self.job.input)
        reason = unsupported_ffmpeg_video_reason(probe_json, self.job.input)
        if reason:
            raise RuntimeError(reason)
        first = self.job.input if self.job.input.exists() else first_sequence_frame(self.job.input)
        layer, dropped = exr_channel_plan(first)
        if layer:
            self.log(f"EXR layer: {layer}")
        if dropped:
            self.log(f"WARNING: EXR channels not exported: {', '.join(dropped)}")

        folder = Path(tempfile.mkdtemp(prefix=".7th-convert-", dir=self.job.output.parent))
        try:
            job = replace(self.job, output=folder / self.job.output.name)
            code, tail = self._run_ffmpeg(job, duration_seconds(probe_json), _source_rate(probe_json))
            if self._cancelled:
                return ConversionResult(code or 1, cancelled=True)
            if code:
                return ConversionResult(code, error="\n".join(tail) or f"FFmpeg exited with code {code}")
            results = sorted(folder.iterdir())
            if not results:
                return ConversionResult(1, error="FFmpeg wrote no output. Check that In/Out lie inside the source.")
            metadata = preserve_exr_metadata_for_job(job)
            if metadata.enabled:
                skipped = f", skipped {metadata.skipped_frames} frame(s)" if metadata.skipped_frames else ""
                self.log(f"EXR metadata: {metadata.message}{skipped}")
            if self._cancelled:
                return ConversionResult(1, cancelled=True)
            for path in results:
                os.replace(path, self.job.output.with_name(path.name))
            self.progress(100.0, "Finished")
            return ConversionResult(0)
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    def _run_ffmpeg(self, job: ConvertJob, duration: float | None, rate: float | None) -> tuple[int, list[str]]:
        args = build_ffmpeg_args(job)
        args = args[:-1] + ["-progress", "pipe:1", "-nostats", args[-1]]
        self.log("Command:")
        self.log(format_command(args))
        self.log("")
        total_frames = _total_frames(job, duration, rate)
        seconds = _range_seconds(job, duration)
        started = time.monotonic()
        tail: deque[str] = deque(maxlen=12)
        process = subprocess.Popen(
            args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            encoding="utf-8", errors="replace", bufsize=1,
        )
        self.process = process
        try:
            if self._cancelled:
                process.terminate()
            assert process.stdout is not None
            for line in process.stdout:
                line = line.rstrip()
                self.log(line)
                key, _, value = line.partition("=")
                if not re.fullmatch(r"[a-z0-9_]+=\s*\S*", line):
                    if line:
                        tail.append(line)
                elif key == "frame" and total_frames:
                    self._report(value, 1, total_frames, lambda n: f"{n:.0f}/{total_frames} frames")
                elif key == "out_time_us" and not total_frames:
                    wall = time.monotonic() - started
                    self._report(value, 1_000_000, seconds, lambda n: f"{n:.2f}s elapsed, {wall:.1f}s wall")
            return process.wait(), list(tail)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
            if process.stdout is not None:
                process.stdout.close()

    def _report(self, value: str, unit: int, total: float | None, status: Callable[[float], str]) -> None:
        try:
            current = int(value) / unit
        except ValueError:
            return
        # 100% is reported only after the finished files are in place.
        self.progress(min(current / total * 100, 99.0) if total else 0.0, status(current))


def run_convert(job: ConvertJob, log_path: Path | None = None) -> int:
    log_file = None
    if log_path:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_file = log_path.open("w", encoding="utf-8")

    def log(line: str) -> None:
        if log_file:
            log_file.write(line + "\n")
        if line.startswith(("WARNING:", "EXR ")):
            print(line)

    def progress(percent: float, status: str) -> None:
        sys.stdout.write(f"\rProgress: {percent:6.2f}% | {status}")
        sys.stdout.flush()

    conversion = Conversion(job, log, progress)
    try:
        result = conversion.run()
    finally:
        if log_file:
            log_file.close()
    print()
    if result.error:
        print(result.error, file=sys.stderr)
    return result.code


def _source_rate(probe_json: dict) -> float | None:
    for stream in probe_json.get("streams", []):
        if stream.get("codec_type") == "video":
            rate = parse_rate(stream.get("avg_frame_rate"))
            return float(rate) if rate else None
    return None


def _total_frames(job: ConvertJob, duration: float | None, rate: float | None) -> int | None:
    if job.input_frame_count is not None:
        return job.input_frame_count
    if job.frame_step is None:
        return None
    end = round(duration * rate) if duration and rate else None
    if job.source_frame_end is not None:
        end = min(end, job.source_frame_end) if end is not None else job.source_frame_end
    if end is None or end <= job.source_frame_start:
        return None
    first = job.source_frame_start + 1
    multiples = end // job.frame_step - (first - 1) // job.frame_step
    return multiples + (first % job.frame_step != 0)


def _range_seconds(job: ConvertJob, duration: float | None) -> float | None:
    start = timecode_seconds(job.in_point) or 0.0
    end = timecode_seconds(job.out_point)
    if duration is not None:
        end = min(end, duration) if end is not None else duration
    return end - start if end is not None and end > start else None


def timecode_seconds(value: str | None) -> float | None:
    """Parse the HH:MM:SS.mmm, MM:SS or seconds notation accepted by FFmpeg."""
    if not value:
        return None
    try:
        parts = [float(part) for part in value.split(":")]
    except ValueError:
        return None
    if len(parts) > 3 or any(part < 0 for part in parts):
        return None
    return sum(part * 60 ** power for power, part in enumerate(reversed(parts)))


def format_command(args: list[str]) -> str:
    return " ".join(_quote_arg(arg) for arg in args)


def same_input_and_output(input_path: Path, output_path: Path) -> bool:
    return _path_compare_key(input_path) == _path_compare_key(output_path)


def _path_compare_key(path: Path) -> tuple[Path, str]:
    expanded = path.expanduser()
    if "%" not in expanded.name:
        expanded = expanded.resolve(strict=False)  # Follow links to the real source file.
    parent = expanded.parent.resolve(strict=False)
    return Path(os.path.normcase(parent)), os.path.normcase(expanded.name)


def _quote_arg(arg: str) -> str:
    if not arg or re.search(r"[^\w@%+=:,./-]", arg):
        return "'" + arg.replace("'", "'\\''") + "'"
    return arg
