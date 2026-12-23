"""Turn an OCIO transform into precise FFmpeg filter steps shared by player and export.

A bare 3D LUT samples scene-linear shadows far too coarsely and clips values above
1.0. Per-channel curves therefore become dense 1D LUTs, matrices stay matrices, and
only transforms with real channel crosstalk use a 3D LUT behind a shaper curve.
"""
from __future__ import annotations

import hashlib
from functools import lru_cache
from pathlib import Path
import tempfile

try:
    import numpy as np
    import PyOpenColorIO as ocio
except ImportError:
    np = ocio = None

VERSION = "steps-v1"
CURVE_SIZE = 65536  # FFmpeg's maximum 1D LUT size.
CUBE_SIZE = 65
# (lowest, highest) input value covered by a LUT; values outside are clamped.
LINEAR_RANGE = (-1.0, 64.0)
ENCODED_RANGE = (-0.25, 4.0)
SHAPER_LINEAR_RANGE = (-0.05, 64.0)
SHAPER_ENCODED_RANGE = (-0.125, 1.125)
SHAPER_TOE = 0.01


def ocio_steps(config_path: str, source: str, target: str) -> list[dict]:
    """Return filter steps for source -> target; raise ValueError with the cause."""
    if ocio is None:
        raise ValueError("OCIO transforms require PyOpenColorIO and NumPy")
    path = Path(config_path).expanduser().resolve(strict=True)
    steps = _cached_steps(str(path), path.stat().st_mtime_ns, source, target)
    if any(not Path(step["path"]).is_file() for step in steps if "path" in step):
        _cached_steps.cache_clear()  # The temporary folder was cleaned.
        steps = _cached_steps(str(path), path.stat().st_mtime_ns, source, target)
    return [dict(step) for step in steps]


@lru_cache(maxsize=32)
def _cached_steps(config_path: str, modified: int, source: str, target: str) -> list[dict]:
    config = ocio.Config.CreateFromFile(config_path)
    processor = config.getProcessor(source, target)
    if source == target:
        return []
    key = f"{VERSION}|{config_path}|{modified}|{config.getCacheID()}|{source}|{target}"
    linear = config.isColorSpaceLinear(source, ocio.REFERENCE_SPACE_SCENE)
    steps = _separable_steps(config, processor, linear, key)
    return steps if steps is not None else _cube_steps(processor, linear, key)


def _separable_steps(config, processor, linear: bool, key: str) -> list[dict] | None:
    """Express the transform as curves and matrices, or None when that is impossible."""
    stages: list[tuple[str, object]] = []
    group = processor.getOptimizedProcessor(ocio.OPTIMIZATION_LOSSLESS).createGroupTransform()
    for transform in group:
        single = config.getProcessor(transform)
        if isinstance(transform, ocio.MatrixTransform):
            probe = np.vstack((np.zeros(3), np.eye(3))).astype(np.float32)
            _apply(single, probe)
            if not np.any(np.abs(probe[0]) > 1e-9):
                stages.append(("matrix", (probe[1:] - probe[0]).T))
                continue
        if single.hasChannelCrosstalk():
            return None
        if stages and stages[-1][0] == "curve":
            stages[-1][1].appendTransform(transform)
        else:
            curve = ocio.GroupTransform()
            curve.appendTransform(transform)
            stages.append(("curve", curve))
    steps: list[dict] = []
    for number, (kind, value) in enumerate(stages):
        if kind == "matrix":
            steps.append({"type": "matrix", "values": tuple(float(item) for item in value.flatten())})
            continue
        low, high = ENCODED_RANGE if number == 0 and not linear else LINEAR_RANGE
        samples = _curve_inputs(low, high)
        _apply(config.getProcessor(value), samples)
        steps.append(_curve_step(f"{key}|{number}|{low}|{high}", samples, low, high))
    return steps


def _cube_steps(processor, linear: bool, key: str) -> list[dict]:
    low, high = SHAPER_LINEAR_RANGE if linear else SHAPER_ENCODED_RANGE
    if linear:
        bottom, top = np.arcsinh(low / SHAPER_TOE), np.arcsinh(high / SHAPER_TOE)
        encode = lambda x: (np.arcsinh(x / SHAPER_TOE) - bottom) / (top - bottom)
        decode = lambda s: np.sinh(s * (top - bottom) + bottom) * SHAPER_TOE
    else:
        encode = lambda x: (x - low) / (high - low)
        decode = lambda s: s * (high - low) + low
    shaper = encode(_curve_inputs(low, high).astype(np.float64)).astype(np.float32)
    nodes = decode(np.linspace(0.0, 1.0, CUBE_SIZE)).astype(np.float32)
    blue, green, red = np.meshgrid(nodes, nodes, nodes, indexing="ij")
    cube = np.ascontiguousarray(np.stack((red, green, blue), axis=-1).reshape(-1, 3))
    _apply(processor, cube)
    path = _write_lut(f"{key}|cube|{low}|{high}", f"LUT_3D_SIZE {CUBE_SIZE}\n", cube)
    return [_curve_step(f"{key}|shaper|{low}|{high}", shaper, low, high), {"type": "lut3d", "path": path}]


def _curve_inputs(low: float, high: float):
    ramp = np.linspace(low, high, CURVE_SIZE).astype(np.float32)
    return np.ascontiguousarray(np.repeat(ramp[:, None], 3, axis=1))


def _apply(processor, pixels) -> None:
    processor.getDefaultCPUProcessor().applyRGB(pixels)
    np.nan_to_num(pixels, copy=False)


def _curve_step(key: str, samples, low: float, high: float) -> dict:
    # FFmpeg ignores DOMAIN_MIN, so the filter chain first shifts `low` to zero;
    # the shift also divides by (1 - low), see command_builder.
    size = (high - low) / (1.0 - low)
    header = f"LUT_1D_SIZE {CURVE_SIZE}\nDOMAIN_MIN 0 0 0\nDOMAIN_MAX {size:.9g} {size:.9g} {size:.9g}\n"
    return {"type": "lut1d", "path": _write_lut(key, header, samples), "low": low}


def _write_lut(key: str, header: str, values) -> str:
    folder = Path(tempfile.gettempdir()) / "7th-convert" / "ocio_steps"
    path = folder / f"{hashlib.sha256(key.encode()).hexdigest()}.cube"
    if path.exists():
        return str(path)
    folder.mkdir(parents=True, exist_ok=True)
    body = "\n".join("%.9g %.9g %.9g" % row for row in map(tuple, values.tolist()))
    # Atomic publication prevents FFmpeg from reading an incomplete LUT.
    with tempfile.NamedTemporaryFile(mode="w", encoding="ascii", dir=folder, delete=False) as handle:
        temporary = Path(handle.name)
        handle.write(header + body + "\n")
    temporary.replace(path)
    return str(path)
