"""Display-only color processing; never reads or mutates export presets."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from .color_transform import ocio_steps
from .presets import Preset

try:
    import PyOpenColorIO as ocio
except ImportError:
    ocio = None

MONITORS = (("sRGB Monitor", "srgb"), ("Rec.709 Monitor", "rec709"))
_TARGETS = {
    "srgb": ("sRGB", "Output - sRGB", "Utility - sRGB - Texture"),
    "rec709": ("rec709", "Rec.709", "Rec709", "Output - Rec.709"),
}


def _config(path: str):
    if ocio is None:
        raise ValueError("Monitor display transform requires PyOpenColorIO")
    return ocio.Config.CreateFromFile(path)


def _target(config, monitor: str) -> str:
    if monitor not in _TARGETS:
        raise ValueError(f"Unknown player monitor: {monitor}")
    for name in _TARGETS[monitor]:
        if config.getColorSpace(name) is not None:
            return name
    raise ValueError(f"OCIO config has no {monitor} monitor color space")


def display_preset(input_transform: str, monitor: str, config_path: str, enabled: bool) -> Preset:
    filters = {}
    if enabled:
        try:
            path = Path(config_path).expanduser().resolve(strict=True)
            source = input_transform.removeprefix("ocio:")
            steps = ocio_steps(str(path), source, _target(_config(str(path)), monitor))
            if steps:
                filters["color_steps"] = steps
        except Exception as exc:
            raise ValueError(f"Player display {input_transform} → {monitor}: {exc}") from exc
    return Preset(id="player_display", name="Player display", group="Preview",
                  output={}, video={}, audio={"enabled": False}, filters=filters)


@lru_cache(maxsize=32)
def display_processor(config_path: str, modified: int, source: str, monitor: str):
    """Qt fallback CPU processor using the same spaces as the Rust display LUT."""
    config = _config(config_path)
    return config.getProcessor(source.removeprefix("ocio:"), _target(config, monitor)).getDefaultCPUProcessor()
