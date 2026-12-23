"""Exact frame rates and timecode arithmetic."""
from __future__ import annotations

from fractions import Fraction
import re


def parse_rate(value: object) -> Fraction | None:
    """Parse "24", "23.976" or "30000/1001"; rounded NTSC rates become exact."""
    try:
        rate = Fraction(str(value).strip())
    except (ValueError, ZeroDivisionError):
        return None
    if rate <= 0:
        return None
    whole = round(rate)
    if whole > 0:
        for exact in (Fraction(whole), Fraction(whole * 1000, 1001)):
            if abs(rate - exact) < Fraction(1, 200):
                return exact
    return rate.limit_denominator(100_000)


def rate_text(rate: Fraction) -> str:
    return str(rate.numerator) if rate.denominator == 1 else f"{rate.numerator}/{rate.denominator}"


def offset_timecode(timecode: str, frames: int, source: Fraction, output: Fraction | None = None) -> str | None:
    """Advance HH:MM:SS:FF by source frames and express it at the output rate."""
    match = re.fullmatch(r"(\d+):(\d+):(\d+)([:;.])(\d+)", timecode.strip())
    if not match:
        return None
    hours, minutes, seconds, frame = (int(match[index]) for index in (1, 2, 3, 5))
    drop = match[4] != ":"
    base = round(source)
    if base < 1:
        return None
    count = ((hours * 60 + minutes) * 60 + seconds) * base + frame
    skipped = 2 * (base // 30) if drop else 0
    if skipped:
        total_minutes = hours * 60 + minutes
        count -= skipped * (total_minutes - total_minutes // 10)
    count += frames
    output = output or source
    out_base = round(output)
    if out_base < 1:
        return None
    if output != source:
        count = int(count / source * output) if drop else count * out_base // base
    out_drop = drop and out_base % 30 == 0 and output.denominator != 1
    if out_drop:
        skipped = 2 * (out_base // 30)
        per_ten = out_base * 600 - skipped * 9
        per_minute = out_base * 60 - skipped
        tens, rest = divmod(count, per_ten)
        count += skipped * 9 * tens
        if rest >= skipped:
            count += skipped * ((rest - skipped) // per_minute)
    count %= 24 * 3600 * out_base
    rest, frame = divmod(count, out_base)
    return f"{rest // 3600:02d}:{rest // 60 % 60:02d}:{rest % 60:02d}{';' if out_drop else ':'}{frame:02d}"
