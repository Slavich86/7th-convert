from __future__ import annotations

import argparse
from dataclasses import replace
import json
from pathlib import Path

from .command_builder import ConvertJob, build_ffmpeg_args
from .converter import format_command, run_convert, timecode_seconds
from .exr_metadata import exr_channel_plan
from .ffprobe import probe, source_is_rgb, usable_audio_tracks
from .presets import get_preset, load_presets
from .rates import parse_rate, rate_text
from .sequence import contiguous_sequence_frames, sequence_frames, split_sequence_name


def main(argv: list[str] | None = None) -> int:
    from .runtime_tools import configure_media_tools

    configure_media_tools()
    parser = argparse.ArgumentParser(prog="7th-convert")
    subparsers = parser.add_subparsers(dest="command", required=True)

    probe_parser = subparsers.add_parser("probe", help="Show ffprobe JSON for an input file.")
    probe_parser.add_argument("input", type=Path)

    subparsers.add_parser("presets", help="List available presets.")

    build_parser = subparsers.add_parser("build", help="Print the ffmpeg command for a job.")
    _add_job_args(build_parser)

    convert_parser = subparsers.add_parser("convert", help="Run a conversion job.")
    _add_job_args(convert_parser)
    convert_parser.add_argument("--log", type=Path, help="Write command output to a log file.")

    args = parser.parse_args(argv)

    try:
        if args.command == "probe":
            print(json.dumps(probe(args.input), indent=2, ensure_ascii=False))
            return 0

        if args.command == "presets":
            for preset in load_presets().values():
                print(f"{preset.id:18} {preset.name}")
            return 0

        if args.command in {"build", "convert"}:
            job = _job_from_args(args)
            command = build_ffmpeg_args(job)
            if args.command == "build":
                print(format_command(command))
                return 0
            return run_convert(job, args.log)

    except Exception as exc:  # noqa: BLE001 - CLI should report concise user-facing errors.
        parser.exit(1, f"error: {exc}\n")

    return 0


def _add_job_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("input", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--preset", required=True, help="Preset id. Use `presets` to list ids.")
    parser.add_argument("--in", dest="in_point", help="Start time, for example 00:00:10.000")
    parser.add_argument("--out", dest="out_point", help="End time, for example 00:00:20.000")
    parser.add_argument("--fps", default="24", help="Input image sequence rate, for example 24 or 24000/1001. Default: 24.")
    parser.add_argument("--overwrite", action="store_true", help="Overwrite existing output.")


def _job_from_args(args: argparse.Namespace) -> ConvertJob:
    preset = get_preset(args.preset)
    is_sequence = "%" in args.input.name
    frames = contiguous_sequence_frames(args.input) if is_sequence else []
    in_seconds, out_seconds = timecode_seconds(args.in_point), timecode_seconds(args.out_point)
    for name, text, value in (("--in", args.in_point, in_seconds), ("--out", args.out_point, out_seconds)):
        if text and value is None:
            raise ValueError(f"{name} must look like 00:00:10.000")
    if out_seconds is not None and out_seconds <= (in_seconds or 0):
        raise ValueError("--out must be greater than --in")
    layer, _dropped = exr_channel_plan(frames[0] if frames else args.input)
    if frames or args.input.exists():
        source = probe(frames[0] if frames else args.input)
        preset = replace(preset, filters={**preset.filters, "source_is_rgb": source_is_rgb(source)},
                         audio={**preset.audio, "tracks": usable_audio_tracks(source)})
    fields = {}
    if frames:
        rate = parse_rate(args.fps)
        if rate is None:
            raise ValueError("--fps must be a positive number such as 24 or 24000/1001")
        if len(frames) != len(sequence_frames(args.input)):
            print(f"WARNING: the sequence has gaps; only {frames[0].name} - {frames[-1].name} will be converted")
        first = round((in_seconds or 0) * rate)
        last = len(frames) if out_seconds is None else min(len(frames), round(out_seconds * rate))
        if last <= first:
            raise ValueError("--in/--out lie outside the sequence")
        start = int(split_sequence_name(frames[0].name)[1]) + first  # type: ignore[index]
        fields = {
            "input_start_number": start,
            "output_start_number": start if preset.output.get("requires_pattern") else None,
            "input_frame_rate": rate_text(rate),
            "input_frame_count": last - first,
        }
    return ConvertJob(
        input=args.input,
        output=args.output,
        preset=preset,
        in_point=args.in_point,
        out_point=args.out_point,
        exr_layer=layer,
        overwrite=args.overwrite,
        **fields,
    )
