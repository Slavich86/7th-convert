from __future__ import annotations

import json
import hashlib
import math
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.error
import urllib.request
from importlib import resources
from copy import deepcopy
from dataclasses import dataclass, replace
from fractions import Fraction
from functools import lru_cache
from pathlib import Path

from PySide6.QtCore import QEvent, QObject, QPoint, QRect, QSize, QSettings, Qt, QThread, QTimer, QUrl, Signal, qVersion
from PySide6.QtGui import QAction, QColor, QColorSpace, QDesktopServices, QIcon, QImage, QKeyEvent, QKeySequence, QPainter, QPixmap
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer, QVideoFrame, QVideoSink
from PySide6.QtMultimediaWidgets import QVideoWidget
from PySide6.QtWidgets import (
    QApplication,
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFileIconProvider,
    QFormLayout,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSlider,
    QSpinBox,
    QSplitter,
    QStyle,
    QStyleOptionSlider,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .display_color import MONITORS, display_preset, display_processor
from .preview_controller import PreviewController
from .command_builder import ConvertJob, build_ffmpeg_args, build_preview_frame_args, build_preview_proxy_args
from .color_transform import ocio_steps
from .converter import Conversion, ensure_sources_are_safe, format_command, output_exists_for_job
from .exr_metadata import exr_channel_plan
from .ffprobe import (
    audio_codecs, duration_seconds, probe, sample_aspect_ratio, source_is_rgb, source_timecode, usable_audio_tracks, video_stream,
)
from .media_support import unsupported_ffmpeg_video_reason
from .presets import Preset, get_preset, load_presets
from .rates import offset_timecode, parse_rate, rate_text
from .sequence import (
    contiguous_sequence_frames, sequence_frames, sequence_groups, sequence_pattern_to_regex, sequence_start_number, split_sequence_name,
)
from . import __version__

try:
    import PyOpenColorIO as ocio
except Exception:  # noqa: BLE001 - optional runtime dependency.
    ocio = None

try:
    import numpy as np
except Exception:  # noqa: BLE001 - optional runtime dependency for faster OCIO preview.
    np = None


APP_DISPLAY_NAME = "7th VFX convertor"
APP_SETTINGS_ORG = "7th Convert"
APP_SETTINGS_NAME = "7th Convert"
APP_CONFIG_DIR_NAME = "7th_VFX_convertor"
APP_SETTINGS_JSON = "settings.json"
APP_ERROR_LOG = "errors.log"
USER_PRESET_VERSION = 1
USER_PRESET_EXTENSION = ".json"

STILL_IMAGE_EXTENSIONS = {
    ".dpx",
    ".exr",
    ".gif",
    ".jpeg",
    ".jpg",
    ".png",
    ".targa",
    ".tga",
    ".tif",
    ".tiff",
}

VIDEO_INPUT_EXTENSIONS = {
    ".avi",
    ".m4v",
    ".mkv",
    ".mov",
    ".mp4",
    ".mxf",
    ".ts",
    ".webm",
}

VIDEO_OUTPUT_FILE_TYPES = {"mov", "mp4"}

# Codecs the FFmpeg muxer rejects when source audio is copied unchanged.
AUDIO_COPY_UNSUPPORTED = {
    "mov": {"adpcm_ima_wav", "adpcm_ms", "flac", "mlp", "opus", "truehd", "wavpack"},
    "mp4": {"adpcm_ima_wav", "adpcm_ms", "adpcm_swf", "mlp", "pcm_alaw", "pcm_mulaw", "pcm_u8", "truehd",
            "wavpack", "wmav1", "wmav2"},
}
MP4_MIN_MP3_SAMPLE_RATE = 16000

AUDIO_INPUT_EXTENSIONS = {
    ".aac",
    ".flac",
    ".m4a",
    ".mp3",
    ".ogg",
    ".wav",
}


COLOR_TRANSFORM_OPTIONS = [
    ("None", "none"),
    ("sRGB", "srgb"),
    ("Linear", "linear"),
    ("Rec.709", "rec709"),
]

COLOR_WORKFLOW_NONE = "none"
# Legacy value kept only so existing settings and user presets remain readable.
COLOR_WORKFLOW_BASIC = "basic"
COLOR_WORKFLOW_BUILTIN_OCIO = "builtin_ocio"
COLOR_WORKFLOW_OCIO = "ocio"
OCIO_PREVIEW_MAX_SIZE = QSize(960, 960)
PIXEL_ASPECT_AUTO = "auto"
PIXEL_ASPECT_MANUAL = "manual"
ANAMORPH_OUTPUT_PRESERVE = "preserve"
ANAMORPH_OUTPUT_BAKE = "bake"
FPS_OUTPUT_FILE_TYPES = {"mov", "mp4"}
PREVIEW_PROXY_MAX_WIDTH = 1280
QUEUE_COL_ACTIVE = 0
QUEUE_COL_INPUT = 1
QUEUE_COL_OUTPUT = 2
QUEUE_COL_PRESET = 3
QUEUE_COL_STATUS = 4
QUEUE_COL_PROGRESS = 5
QUEUE_COL_ACTIONS = 6


def _normalize_color_workflow(workflow: str) -> str:
    if workflow == COLOR_WORKFLOW_BASIC:
        return COLOR_WORKFLOW_NONE
    if workflow in {COLOR_WORKFLOW_NONE, COLOR_WORKFLOW_BUILTIN_OCIO, COLOR_WORKFLOW_OCIO}:
        return workflow
    return COLOR_WORKFLOW_NONE


@dataclass(frozen=True)
class BuiltinOcioConfig:
    id: str
    label: str
    config_relative_path: str
    default_input_by_extension: dict[str, str]
    default_output_by_file_type: dict[str, str]


@dataclass(frozen=True)
class QueueJobSnapshot:
    job: ConvertJob
    command: list[str]
    details: str


def _app_config_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME")
    root = Path(base).expanduser() if base else Path.home() / ".config"
    return root / APP_CONFIG_DIR_NAME


def _app_repo_root() -> Path | None:
    candidate = Path(__file__).resolve().parent.parent
    if (candidate / ".git").exists() or (candidate / "7th-vfx-convertor.sh").exists():
        return candidate
    return None


def _user_presets_dir(config_dir: Path | None = None) -> Path:
    return (config_dir or _app_config_dir()) / "presets"


def _settings_json_path(config_dir: Path | None = None) -> Path:
    return (config_dir or _app_config_dir()) / APP_SETTINGS_JSON


def _app_logs_dir(config_dir: Path | None = None) -> Path:
    return (config_dir or _app_config_dir()) / "logs"


def _app_error_log_path(config_dir: Path | None = None) -> Path:
    return _app_logs_dir(config_dir) / APP_ERROR_LOG


def _read_app_settings(config_dir: Path | None = None) -> dict:
    path = _settings_json_path(config_dir)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _write_app_settings(settings: dict, config_dir: Path | None = None) -> None:
    path = _settings_json_path(config_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(settings, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _existing_directory_from_setting(settings: dict, key: str) -> Path | None:
    value = settings.get(key)
    if not isinstance(value, str) or not value:
        return None
    path = Path(value).expanduser()
    return path if path.exists() and path.is_dir() else None


def _default_user_preset_path(config_dir: Path | None = None) -> Path:
    return _user_presets_dir(config_dir) / "converter_preset.json"


BUILTIN_OCIO_CONFIGS = {
    "nuke-default": BuiltinOcioConfig(
        id="nuke-default",
        label="Nuke Default",
        config_relative_path="color_configs/nuke-default/config.ocio",
        default_input_by_extension={
            ".cin": "Cineon",
            ".cineon": "Cineon",
            ".dpx": "Cineon",
            ".exr": "linear",
            ".gif": "sRGB",
            ".jpeg": "sRGB",
            ".jpg": "sRGB",
            ".m4v": "sRGB",
            ".mkv": "rec709",
            ".mov": "rec709",
            ".mp4": "sRGB",
            ".mxf": "rec709",
            ".png": "sRGB",
            ".ts": "rec709",
            ".targa": "sRGB",
            ".tga": "sRGB",
            ".avi": "rec709",
            ".webm": "sRGB",
        },
        default_output_by_file_type={
            "dpx": "Cineon",
            "exr": "linear",
            "gif": "sRGB",
            "jpg": "sRGB",
            "mov": "rec709",
            "mp4": "sRGB",
            "png": "sRGB",
            "targa": "sRGB",
        },
    )
}

INPUT_COLOR_DEFAULT_BY_EXTENSION = {
    ".dpx": "srgb",
    ".exr": "linear",
    ".gif": "srgb",
    ".jpeg": "srgb",
    ".jpg": "srgb",
    ".m4v": "srgb",
    ".mkv": "rec709",
    ".mov": "rec709",
    ".mp4": "srgb",
    ".mxf": "rec709",
    ".png": "srgb",
    ".ts": "rec709",
    ".targa": "srgb",
    ".tga": "srgb",
    ".avi": "rec709",
    ".webm": "srgb",
}

OUTPUT_COLOR_DEFAULT_BY_FILE_TYPE = {
    "dpx": "srgb",
    "exr": "linear",
    "gif": "srgb",
    "jpg": "srgb",
    "mov": "rec709",
    "mp4": "srgb",
    "png": "srgb",
    "targa": "srgb",
}


OUTPUT_OPTIONS = {
    "exr": {
        "label": "exr",
        "extension": "exr",
        "sequence": True,
        "codecs": {
            "exr": {
                "label": "OpenEXR",
                "preset": "exr_sequence",
                "profile_label": "Compression",
                "profiles": {
                    "none": {"label": "none", "compression": "none"},
                    "zip1": {"label": "Zip (1 scanline)", "compression": "zip1"},
                    "zip16": {"label": "Zip (16 scanlines)", "compression": "zip16"},
                    "rle": {"label": "RLE", "compression": "rle"},
                },
                "default_profile": "zip1",
            }
        },
        "default_codec": "exr",
    },
    "dpx": {
        "label": "dpx",
        "extension": "dpx",
        "sequence": True,
        "codecs": {
            "dpx": {
                "label": "DPX",
                "preset": "dpx_sequence",
                "profile_label": "Color / Bit Depth",
                "profiles": {
                    "rgb_10": {"label": "RGB 10-bit", "pix_fmt": "gbrp10be"},
                    "rgb_12": {"label": "RGB 12-bit", "pix_fmt": "gbrp12be"},
                    "rgb_16": {"label": "RGB 16-bit", "pix_fmt": "rgb48be"},
                    "rgba_16": {"label": "RGBA 16-bit", "pix_fmt": "rgba64be"},
                    "rgb_8": {"label": "RGB 8-bit", "pix_fmt": "rgb24"},
                },
                "default_profile": "rgb_10",
            }
        },
        "default_codec": "dpx",
    },
    "gif": {
        "label": "gif",
        "extension": "gif",
        "codecs": {
            "gif": {
                "label": "GIF",
                "preset": "gif",
                "profile_label": "Palette",
                "profiles": {
                    "palette_sierra": {
                        "label": "Optimized Palette / Sierra",
                        "gif_palette": True,
                        "palettegen": {"stats_mode": "diff"},
                        "paletteuse": {"dither": "sierra2_4a"},
                    },
                    "palette_bayer": {
                        "label": "Optimized Palette / Bayer",
                        "gif_palette": True,
                        "palettegen": {"stats_mode": "diff"},
                        "paletteuse": {"dither": "bayer", "bayer_scale": 3},
                    },
                    "palette_fast": {
                        "label": "Optimized Palette / No Dither",
                        "gif_palette": True,
                        "palettegen": {"stats_mode": "diff"},
                        "paletteuse": {"dither": "none"},
                    },
                },
                "default_profile": "palette_sierra",
            }
        },
        "default_codec": "gif",
    },
    "png": {
        "label": "png",
        "extension": "png",
        "sequence": True,
        "codecs": {
            "png": {
                "label": "PNG",
                "preset": "png_sequence",
                "profile_label": "Color / Bit Depth",
                "profiles": {
                    "rgb_8": {"label": "RGB 8-bit", "pix_fmt": "rgb24"},
                    "rgba_8": {"label": "RGBA 8-bit", "pix_fmt": "rgba"},
                    "rgb_16": {"label": "RGB 16-bit", "pix_fmt": "rgb48be"},
                    "rgba_16": {"label": "RGBA 16-bit", "pix_fmt": "rgba64be"},
                },
                "default_profile": "rgb_8",
            }
        },
        "default_codec": "png",
    },
    "jpg": {
        "label": "jpg",
        "extension": "jpg",
        "sequence": True,
        "codecs": {
            "jpg": {
                "label": "JPEG",
                "preset": "jpg_sequence",
                "profiles": {
                    "standard": {"label": "Standard"},
                },
                "default_profile": "standard",
            }
        },
        "default_codec": "jpg",
    },
    "mov": {
        "label": "mov",
        "extension": "mov",
        "codecs": {
            "apple_prores": {
                "label": "Apple ProRes",
                "preset": "prores_hq_mov",
                "profiles": {
                    "proxy": {"label": "ProRes 422 Proxy", "profile": "proxy", "pix_fmt": "yuv422p10le"},
                    "lt": {"label": "ProRes 422 LT", "profile": "lt", "pix_fmt": "yuv422p10le"},
                    "standard": {"label": "ProRes 422 10-bit", "profile": "standard", "pix_fmt": "yuv422p10le"},
                    "hq": {"label": "ProRes 422 HQ 10-bit", "profile": "hq", "pix_fmt": "yuv422p10le"},
                    "4444": {"label": "ProRes 4444", "profile": "4444", "pix_fmt": "yuva444p10le"},
                    "4444xq": {"label": "ProRes 4444 XQ", "profile": "4444xq", "pix_fmt": "yuva444p10le"},
                },
                "default_profile": "hq",
            }
        },
        "default_codec": "apple_prores",
    },
    "mp4": {
        "label": "mp4",
        "extension": "mp4",
        "codecs": {
            "h264": {
                "label": "H.264",
                "preset": "h264_mp4",
                "profiles": {
                    "high": {"label": "High", "profile": "high", "pix_fmt": "yuv420p"},
                    "main": {"label": "Main", "profile": "main", "pix_fmt": "yuv420p"},
                    "baseline": {"label": "Baseline", "profile": "baseline", "pix_fmt": "yuv420p"},
                },
                "default_profile": "high",
            },
            "h264_nvenc": {
                "label": "H.264 NVENC",
                "preset": "h264_mp4",
                "profile_label": "Quality",
                "video": {"codec": "h264_nvenc", "crf": None},
                "profiles": {
                    "balanced": {
                        "label": "Balanced",
                        "profile": "high",
                        "pix_fmt": "yuv420p",
                        "encoder_options": {"preset": "p5", "tune": "hq", "cq": 20},
                    },
                    "quality": {
                        "label": "Quality",
                        "profile": "high",
                        "pix_fmt": "yuv420p",
                        "encoder_options": {"preset": "p7", "tune": "hq", "cq": 18},
                    },
                    "fast": {
                        "label": "Fast",
                        "profile": "high",
                        "pix_fmt": "yuv420p",
                        "encoder_options": {"preset": "p3", "tune": "hq", "cq": 23},
                    },
                },
                "default_profile": "balanced",
            },
            "h265": {
                "label": "H.265",
                "preset": "h265_mp4",
                "profiles": {
                    "main": {"label": "Main", "profile": None, "pix_fmt": "yuv420p"},
                    "main10": {"label": "Main 10", "profile": None, "pix_fmt": "yuv420p10le"},
                },
                "default_profile": "main",
            },
            "h265_nvenc": {
                "label": "H.265 NVENC",
                "preset": "h265_mp4",
                "profile_label": "Quality",
                "video": {"codec": "hevc_nvenc", "crf": None},
                "profiles": {
                    "balanced": {
                        "label": "Balanced",
                        "profile": "main",
                        "pix_fmt": "yuv420p",
                        "encoder_options": {"preset": "p5", "tune": "hq", "cq": 22},
                    },
                    "quality": {
                        "label": "Quality",
                        "profile": "main",
                        "pix_fmt": "yuv420p",
                        "encoder_options": {"preset": "p7", "tune": "hq", "cq": 19},
                    },
                    "fast": {
                        "label": "Fast",
                        "profile": "main",
                        "pix_fmt": "yuv420p",
                        "encoder_options": {"preset": "p3", "tune": "hq", "cq": 25},
                    },
                },
                "default_profile": "balanced",
            },
        },
        "default_codec": "h264",
    },
    "targa": {
        "label": "targa",
        "extension": "tga",
        "sequence": True,
        "codecs": {
            "targa": {
                "label": "Targa",
                "preset": "targa_sequence",
                "profiles": {
                    "rgba": {"label": "RGBA", "pix_fmt": "bgra"},
                    "rgb": {"label": "RGB", "pix_fmt": "rgb24"},
                },
                "default_profile": "rgba",
            }
        },
        "default_codec": "targa",
    },
    "wav": {
        "label": "wav",
        "extension": "wav",
        "codecs": {
            "pcm": {
                "label": "PCM",
                "preset": "wav_pcm",
                "profile_label": "Bit Depth / Sample Rate",
                "profiles": {
                    "pcm_s16le_44100": {"label": "PCM 16-bit / 44.1 kHz", "audio_codec": "pcm_s16le", "sample_rate": 44100},
                    "pcm_s16le_48000": {"label": "PCM 16-bit / 48 kHz", "audio_codec": "pcm_s16le", "sample_rate": 48000},
                    "pcm_s16le_24000": {"label": "PCM 16-bit / 24 kHz", "audio_codec": "pcm_s16le", "sample_rate": 24000},
                    "pcm_s16le_14000": {"label": "PCM 16-bit / 14 kHz", "audio_codec": "pcm_s16le", "sample_rate": 14000},
                    "pcm_s16le_8000": {"label": "PCM 16-bit / 8 kHz", "audio_codec": "pcm_s16le", "sample_rate": 8000},
                },
                "default_profile": "pcm_s16le_48000",
            }
        },
        "default_codec": "pcm",
    },
    "mp3": {
        "label": "mp3",
        "extension": "mp3",
        "codecs": {
            "mp3": {
                "label": "MP3",
                "preset": "mp3_audio",
                "profile_label": "Bitrate / Sample Rate",
                "profiles": {
                    "mp3_256k_48000": {"label": "256 kb/s / 48 kHz", "audio_codec": "libmp3lame", "bitrate": "256k", "sample_rate": 48000},
                    "mp3_256k_44100": {"label": "256 kb/s / 44.1 kHz", "audio_codec": "libmp3lame", "bitrate": "256k", "sample_rate": 44100},
                    "mp3_192k_48000": {"label": "192 kb/s / 48 kHz", "audio_codec": "libmp3lame", "bitrate": "192k", "sample_rate": 48000},
                    "mp3_192k_44100": {"label": "192 kb/s / 44.1 kHz", "audio_codec": "libmp3lame", "bitrate": "192k", "sample_rate": 44100},
                    "mp3_128k_44100": {"label": "128 kb/s / 44.1 kHz", "audio_codec": "libmp3lame", "bitrate": "128k", "sample_rate": 44100},
                    "mp3_96k_24000": {"label": "96 kb/s / 24 kHz", "audio_codec": "libmp3lame", "bitrate": "96k", "sample_rate": 24000},
                    "mp3_32k_8000": {"label": "32 kb/s / 8 kHz", "audio_codec": "libmp3lame", "bitrate": "32k", "sample_rate": 8000},
                },
                "default_profile": "mp3_192k_48000",
            }
        },
        "default_codec": "mp3",
    },
    "aac": {
        "label": "aac",
        "extension": "aac",
        "codecs": {
            "aac": {
                "label": "AAC",
                "preset": "aac_audio",
                "profile_label": "Bitrate / Sample Rate",
                "profiles": {
                    "aac_256k_48000": {"label": "256 kb/s / 48 kHz", "audio_codec": "aac", "bitrate": "256k", "sample_rate": 48000},
                    "aac_256k_44100": {"label": "256 kb/s / 44.1 kHz", "audio_codec": "aac", "bitrate": "256k", "sample_rate": 44100},
                    "aac_192k_48000": {"label": "192 kb/s / 48 kHz", "audio_codec": "aac", "bitrate": "192k", "sample_rate": 48000},
                    "aac_192k_44100": {"label": "192 kb/s / 44.1 kHz", "audio_codec": "aac", "bitrate": "192k", "sample_rate": 44100},
                    "aac_128k_44100": {"label": "128 kb/s / 44.1 kHz", "audio_codec": "aac", "bitrate": "128k", "sample_rate": 44100},
                    "aac_96k_24000": {"label": "96 kb/s / 24 kHz", "audio_codec": "aac", "bitrate": "96k", "sample_rate": 24000},
                    "aac_32k_8000": {"label": "32 kb/s / 8 kHz", "audio_codec": "aac", "bitrate": "32k", "sample_rate": 8000},
                },
                "default_profile": "aac_192k_48000",
            }
        },
        "default_codec": "aac",
    },
}


class TimelineSlider(QSlider):
    def __init__(self, orientation: Qt.Orientation, parent: QWidget | None = None) -> None:
        super().__init__(orientation, parent)
        self.in_marker_ms: int | None = None
        self.out_marker_ms: int | None = None
        self.marker_to_slider_value = None
        self.setMinimumHeight(22)

    def set_marker_value_mapper(self, mapper) -> None:  # noqa: ANN001 - stores UI callback.
        self.marker_to_slider_value = mapper
        self.update()

    def set_in_marker(self, value_ms: int | None) -> None:
        self.in_marker_ms = value_ms
        self.update()

    def set_out_marker(self, value_ms: int | None) -> None:
        self.out_marker_ms = value_ms
        self.update()

    def clear_markers(self) -> None:
        self.in_marker_ms = None
        self.out_marker_ms = None
        self.update()

    def paintEvent(self, event) -> None:  # noqa: ANN001 - Qt override signature.
        super().paintEvent(event)
        if self.maximum() <= self.minimum():
            return

        painter = QPainter(self)
        try:
            self._draw_selected_range(painter)
            self._draw_marker(painter, self.in_marker_ms, QColor("#66d17a"))
            self._draw_marker(painter, self.out_marker_ms, QColor("#ff6b6b"))
        finally:
            painter.end()

    def _draw_selected_range(self, painter: QPainter) -> None:
        if self.in_marker_ms is None or self.out_marker_ms is None:
            return
        start_x = self._marker_x(self.in_marker_ms)
        end_x = self._marker_x(self.out_marker_ms)
        if start_x is None or end_x is None or start_x == end_x:
            return
        left = min(start_x, end_x)
        width = abs(end_x - start_x)
        groove = self._slider_groove_rect()
        track_height = max(groove.height(), 6)
        top = groove.center().y() - track_height // 2
        color = QColor("#ff9d00")
        color.setAlpha(180)
        painter.fillRect(QRect(left, top, width, track_height), color)

    def _draw_marker(self, painter: QPainter, value_ms: int | None, color: QColor) -> None:
        if value_ms is None:
            return

        x = self._marker_x(value_ms)
        if x is None:
            return

        painter.setPen(color)
        painter.setBrush(color)
        painter.drawLine(x, 3, x, self.height() - 3)
        painter.drawPolygon([QPoint(x - 5, 1), QPoint(x + 5, 1), QPoint(x, 7)])

    def _marker_x(self, value_ms: int) -> int | None:
        minimum = self.minimum()
        maximum = self.maximum()
        if maximum <= minimum:
            return None
        slider_value = self.marker_to_slider_value(value_ms) if self.marker_to_slider_value else value_ms
        value = max(minimum, min(maximum, slider_value))
        groove = self._slider_groove_rect()
        option = QStyleOptionSlider()
        self.initStyleOption(option)
        span = max(groove.width() - 1, 1)
        position = QStyle.sliderPositionFromValue(minimum, maximum, value, span, option.upsideDown)
        return groove.left() + position

    def _slider_groove_rect(self) -> QRect:
        option = QStyleOptionSlider()
        self.initStyleOption(option)
        groove = self.style().subControlRect(QStyle.ComplexControl.CC_Slider, option, QStyle.SubControl.SC_SliderGroove, self)
        if groove.isValid():
            return groove
        return QRect(8, self.height() // 2 - 3, max(self.width() - 16, 1), 6)


class PreviewLabel(QLabel):
    framePainted = Signal(object)

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self._source_pixmap = QPixmap()
        self._source_pixel_aspect = 1.0
        self.player_frame_token = None
        self._painted_frame_token = None

    def paintEvent(self, event) -> None:
        started_ns = time.perf_counter_ns()
        super().paintEvent(event)
        token = self.player_frame_token
        if token is not None and token is not self._painted_frame_token:
            self._painted_frame_token = token
            token["paint_ms"] = (time.perf_counter_ns() - started_ns) / 1e6
            self.framePainted.emit(token)

    def set_source_pixmap(self, pixmap: QPixmap, pixel_aspect: float = 1.0) -> None:
        self._source_pixmap = QPixmap(pixmap)
        self._source_pixel_aspect = _normalized_pixel_aspect(pixel_aspect)
        self.setText("")
        self._refresh_scaled_pixmap()

    def clear_source_pixmap(self) -> None:
        self._source_pixmap = QPixmap()
        self._source_pixel_aspect = 1.0
        super().setPixmap(QPixmap())

    def clear(self) -> None:
        self.clear_source_pixmap()
        super().clear()

    def resizeEvent(self, event) -> None:  # noqa: ANN001 - Qt override signature.
        super().resizeEvent(event)
        self._refresh_scaled_pixmap()

    def _refresh_scaled_pixmap(self) -> None:
        if self._source_pixmap.isNull() or self.width() <= 0 or self.height() <= 0:
            return
        source_width = self._source_pixmap.width() * self._source_pixel_aspect
        source_height = self._source_pixmap.height()
        if source_width <= 0 or source_height <= 0:
            return
        container_width = self.width()
        container_height = self.height()
        container_ratio = container_width / container_height
        source_ratio = source_width / source_height
        if source_ratio >= container_ratio:
            display_width = container_width
            display_height = max(1, round(container_width / source_ratio))
        else:
            display_height = container_height
            display_width = max(1, round(container_height * source_ratio))
        super().setPixmap(self._source_pixmap.scaled(
            display_width,
            display_height,
            Qt.AspectRatioMode.IgnoreAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        ))


class MetadataTable(QTableWidget):
    def contextMenuEvent(self, event) -> None:  # noqa: ANN001 - Qt override signature.
        index = self.indexAt(event.pos())
        row_is_selected = any(selected.row() == index.row() for selected in self.selectedIndexes()) if index.isValid() else False
        if index.isValid() and not row_is_selected:
            self.selectRow(index.row())

        menu = QMenu(self)
        copy_action = menu.addAction("Copy")
        copy_action.setShortcut(QKeySequence(QKeySequence.StandardKey.Copy))
        copy_action.setEnabled(bool(self.selectedIndexes()))
        copy_action.triggered.connect(self.copy_selected_rows)
        menu.exec(event.globalPos())

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.matches(QKeySequence.StandardKey.Copy):
            self.copy_selected_rows()
            return
        super().keyPressEvent(event)

    def copy_selected_rows(self) -> None:
        rows = sorted({index.row() for index in self.selectedIndexes() if not self.isRowHidden(index.row())})
        if not rows:
            return
        lines = []
        for row in rows:
            values = []
            for column in range(self.columnCount()):
                item = self.item(row, column)
                values.append(item.text() if item else "")
            lines.append("\t".join(values))
        QApplication.clipboard().setText("\n".join(lines))


class ConvertWorker(QThread):
    progress_changed = Signal(float, str)
    log_line = Signal(str)
    finished_with_code = Signal(int)
    failed = Signal(str, str)

    def __init__(self, job: ConvertJob, log_path: Path | None = None) -> None:
        super().__init__()
        self.job = job
        self.log_path = log_path
        self._log_file = None
        self.conversion = Conversion(job, self._log, self.progress_changed.emit)

    @property
    def process(self) -> subprocess.Popen | None:
        return self.conversion.process

    def run(self) -> None:
        self._open_log()
        try:
            filters = self.job.preset.filters
            self._log("Settings:")
            self._log(f"Input Transform: {_log_transform_value(filters, 'input')}")
            self._log(f"Output Transform: {_log_transform_value(filters, 'output')}")
            for step in filters.get("color_steps") or ():
                self._log(f"OCIO step: {step['type']} {step.get('path', '')}".rstrip())
            self._log("")
            result = self.conversion.run()
            failure = (result.error, "") if result.error else None
        except Exception as exc:  # noqa: BLE001 - worker reports concise UI errors.
            failure = (str(exc), traceback.format_exc())
        finally:
            if self._log_file:
                self._log_file.close()
                self._log_file = None
        if failure:
            self.failed.emit(*failure)
        else:
            self.finished_with_code.emit(result.code)

    def _open_log(self) -> None:
        if not self.log_path:
            return
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            self._log_file = self.log_path.open("w", encoding="utf-8")
        except OSError as exc:
            self._log(f"WARNING: log file is unavailable: {exc}")

    def _log(self, line: str) -> None:
        if self._log_file:
            self._log_file.write(line + "\n")
            self._log_file.flush()
        self.log_line.emit(line)

    def cancel(self) -> None:
        self.conversion.cancel()


class WheelGuard(QObject):
    """Let the wheel scroll the settings panel instead of changing values under the pointer."""

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if event.type() == QEvent.Type.Wheel and not watched.hasFocus():
            event.ignore()
            return True
        return super().eventFilter(watched, event)


class UpdateCheckWorker(QThread):
    update_found = Signal(str, str)
    up_to_date = Signal(str)
    failed = Signal(str)

    def run(self) -> None:
        try:
            tag, url = _latest_github_version("Slavich86", "7th-convert")
        except Exception as exc:  # noqa: BLE001 - concise UI message.
            self.failed.emit(str(exc))
            return
        if not tag:
            self.failed.emit("No GitHub release or tag was found.")
            return
        if _version_is_newer(tag, __version__):
            self.update_found.emit(tag, url or "https://github.com/Slavich86/7th-convert")
            return
        self.up_to_date.emit(tag)


class PreviewProxyWorker(QThread):
    ready = Signal(str, str, str)
    failed = Signal(str, str, str)

    def __init__(self, source_path: Path, preset: Preset, cache_key: str) -> None:
        super().__init__()
        self.source_path = source_path
        self.preset = preset
        self.cache_key = cache_key

    def run(self) -> None:
        try:
            proxy_path = _preview_proxy_path(self.source_path, self.cache_key)
            if not proxy_path.exists():
                proxy_path.parent.mkdir(parents=True, exist_ok=True)
                args = build_preview_proxy_args(self.source_path, proxy_path, self.preset, PREVIEW_PROXY_MAX_WIDTH)
                completed = subprocess.run(args, text=True, capture_output=True, check=False)
                if completed.returncode != 0:
                    raise RuntimeError(completed.stderr.strip() or "ffmpeg preview proxy failed")
            self.ready.emit(str(self.source_path), str(proxy_path), self.cache_key)
        except Exception as exc:  # noqa: BLE001 - worker reports concise UI errors.
            self.failed.emit(str(self.source_path), str(exc), traceback.format_exc())


class PreviewFrameWorker(QThread):
    ready = Signal(str, object, str, int)
    failed = Signal(str, str, str)

    def __init__(self, source_path: Path, preset: Preset, cache_key: str, position_ms: int | None = None) -> None:
        super().__init__()
        self.source_path = source_path
        self.preset = preset
        self.cache_key = cache_key
        self.position_ms = position_ms
        self.process: subprocess.Popen[bytes] | None = None

    def run(self) -> None:
        try:
            self.process = subprocess.Popen(
                build_preview_frame_args(self.source_path, None, self.preset, self.position_ms,
                                         exr_channel_plan(self.source_path)[0]),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            stdout, stderr = self.process.communicate()
            if self.isInterruptionRequested():
                return
            if self.process.returncode != 0:
                raise RuntimeError(stderr.decode(errors="replace").strip() or "ffmpeg preview frame failed")
            if not stdout:
                raise RuntimeError("ffmpeg preview frame returned no image data")
            self.ready.emit(str(self.source_path), stdout, self.cache_key, self.position_ms if self.position_ms is not None else -1)
        except Exception as exc:  # noqa: BLE001 - worker reports concise UI errors.
            if self.isInterruptionRequested():
                return
            self.failed.emit(str(self.source_path), str(exc), traceback.format_exc())
        finally:
            self.process = None

    def cancel(self) -> None:
        self.requestInterruption()
        process = self.process
        if process is not None and process.poll() is None:
            process.terminate()


@dataclass(frozen=True)
class SelectedInput:
    input_path: Path
    preview_path: Path
    is_sequence: bool = False
    sequence_start: int | None = None
    sequence_end: int | None = None
    sequence_frame_count: int | None = None
    sequence_start_text: str | None = None
    sequence_end_text: str | None = None


@dataclass(frozen=True)
class InputListItem:
    label: str
    input_path: Path
    preview_path: Path
    is_sequence: bool
    is_directory: bool = False
    sequence_start: int | None = None
    sequence_end: int | None = None
    sequence_frame_count: int | None = None
    sequence_start_text: str | None = None
    sequence_end_text: str | None = None


class SequenceFileDialog(QDialog):
    def __init__(self, parent: QWidget, start_dir: Path | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Open media file")
        self.resize(760, 520)
        self.selected_input: SelectedInput | None = None
        self.current_dir = start_dir if start_dir and start_dir.exists() else Path.cwd()

        layout = QVBoxLayout(self)

        path_row = QHBoxLayout()
        self.dir_edit = QLineEdit(str(self.current_dir))
        self.dir_edit.editingFinished.connect(self.refresh_list)
        up_icon_path = Path(__file__).resolve().parent / "assets" / "icons" / "arrow-up.png"
        self.up_button = QPushButton()
        if up_icon_path.exists():
            self.up_button.setIcon(QIcon(str(up_icon_path)))
        else:
            icon_provider = QFileIconProvider()
            self.up_button.setText("↑")
            self.up_button.setIcon(icon_provider.icon(QFileIconProvider.IconType.Folder))
        self.up_button.setToolTip("Go to parent folder")
        self.up_button.setFixedSize(32, 32)
        self.up_button.setIconSize(QSize(20, 20))
        self.up_button.clicked.connect(self.go_up)
        self.seq_check = QCheckBox("seq")
        self.seq_check.toggled.connect(self.refresh_list)
        path_row.addWidget(QLabel("Folder"))
        path_row.addWidget(self.dir_edit, stretch=1)
        path_row.addWidget(self.up_button)
        path_row.addWidget(self.seq_check)
        layout.addLayout(path_row)

        browser_row = QHBoxLayout()
        self.places_list = QListWidget()
        self.places_list.setMaximumWidth(220)
        self.places_list.itemClicked.connect(self.go_to_place)
        self.file_list = QListWidget()
        self.file_list.itemDoubleClicked.connect(lambda _item: self.accept_selection())
        browser_row.addWidget(self.places_list)
        browser_row.addWidget(self.file_list, stretch=1)
        layout.addLayout(browser_row, stretch=1)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Open | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept_selection)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self.refresh_places()
        self.refresh_list()

    @staticmethod
    def get_input(parent: QWidget, start_dir: Path | None = None) -> SelectedInput | None:
        dialog = SequenceFileDialog(parent, start_dir)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return None
        return dialog.selected_input

    def go_up(self) -> None:
        self.set_current_dir(self.current_dir.parent)

    def go_to_place(self, item: QListWidgetItem) -> None:
        path = item.data(Qt.ItemDataRole.UserRole)
        if isinstance(path, Path):
            self.set_current_dir(path)

    def set_current_dir(self, directory: Path) -> None:
        if not directory.exists() or not directory.is_dir():
            return
        self.current_dir = directory
        self.dir_edit.setText(str(self.current_dir))
        self.refresh_list()

    def refresh_places(self) -> None:
        self.places_list.clear()
        for label, path in _navigation_places():
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, path)
            self.places_list.addItem(item)

    def refresh_list(self) -> None:
        directory = Path(self.dir_edit.text()).expanduser()
        if directory.exists() and directory.is_dir():
            self.current_dir = directory

        items = _input_list_items(self.current_dir, self.seq_check.isChecked())
        self.file_list.clear()
        for item in items:
            list_item = QListWidgetItem(item.label)
            if item.is_directory:
                list_item.setIcon(QFileIconProvider().icon(QFileIconProvider.IconType.Folder))
            list_item.setData(Qt.ItemDataRole.UserRole, item)
            self.file_list.addItem(list_item)

    def accept_selection(self) -> None:
        current = self.file_list.currentItem()
        if current is None:
            return
        item = current.data(Qt.ItemDataRole.UserRole)
        if not isinstance(item, InputListItem):
            return
        if item.is_directory:
            self.set_current_dir(item.input_path)
            return
        self.selected_input = SelectedInput(
            item.input_path,
            item.preview_path,
            item.is_sequence,
            item.sequence_start,
            item.sequence_end,
            item.sequence_frame_count,
            item.sequence_start_text,
            item.sequence_end_text,
        )
        self.accept()


def _input_list_items(directory: Path, seq_mode: bool) -> list[InputListItem]:
    directories = _directory_items(directory)
    if seq_mode:
        return directories + [
            InputListItem(label, pattern, preview, True, False, start, end, count, start_text, end_text)
            for label, pattern, preview, count, start, end, start_text, end_text in sequence_groups(directory)
        ]

    if not directory.exists() or not directory.is_dir():
        return []

    items = directories
    for path in sorted(directory.iterdir(), key=lambda item: item.name.lower()):
        if not path.is_file():
            continue
        items.append(InputListItem(path.name, path, path, False))
    return items


def _selected_input_from_image_file(path: Path) -> SelectedInput:
    for _label, pattern, preview, count, start, end, start_text, end_text in sequence_groups(path.parent):
        match = split_sequence_name(path.name)
        pattern_regex = sequence_pattern_to_regex(pattern.name)
        if (
            match is not None
            and pattern_regex is not None
            and pattern_regex.match(path.name)
            and start <= int(match[1]) <= end
        ):
            return SelectedInput(
                pattern,
                preview,
                True,
                start,
                end,
                count,
                start_text,
                end_text,
            )
    return SelectedInput(path, path, False)


def _single_local_file_from_drop_event(event) -> Path | None:  # noqa: ANN001 - Qt event type differs by binding version.
    mime_data = event.mimeData() if hasattr(event, "mimeData") else None
    if mime_data is None or not mime_data.hasUrls():
        return None
    urls = mime_data.urls()
    if len(urls) != 1:
        return None
    url = urls[0]
    if not url.isLocalFile():
        return None
    return Path(url.toLocalFile()).expanduser()


def _directory_items(directory: Path) -> list[InputListItem]:
    if not directory.exists() or not directory.is_dir():
        return []
    items = []
    for path in sorted(directory.iterdir(), key=lambda item: item.name.lower()):
        if path.is_dir():
            items.append(InputListItem(path.name, path, path, False, True))
    return items


def _navigation_places() -> list[tuple[str, Path]]:
    home = Path.home()
    places: list[tuple[str, Path]] = [("Home", home), ("Root", Path("/"))]
    for base in [Path("/mnt"), Path("/media"), Path("/run/media") / os.environ.get("USER", "")]:
        if base.exists():
            places.append((str(base), base))
            for child in sorted(base.iterdir(), key=lambda item: item.name.lower()):
                if child.is_dir():
                    places.append((child.name, child))

    seen = set()
    unique = []
    for label, path in places:
        resolved = path.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        unique.append((label, path))
    return unique


def _load_ocio_color_spaces(config_path: str) -> tuple[list[str], str]:
    if not config_path.strip():
        return [], "No OCIO config selected"
    path = Path(config_path).expanduser()
    if not path.exists() or not path.is_file():
        return [], f"OCIO config not found: {path}"
    if ocio is None:
        return [], "PyOpenColorIO is not installed"
    try:
        config = ocio.Config.CreateFromFile(str(path))
        color_spaces = [
            color_space.getName()
            for color_space in config.getColorSpaces()
            if not color_space.isData()
        ]
    except Exception as exc:  # noqa: BLE001 - user-facing config validation.
        return [], f"OCIO config error: {exc}"
    if not color_spaces:
        return [], "OCIO config has no color spaces"
    return color_spaces, f"Loaded {len(color_spaces)} color spaces"


def _builtin_ocio_config_path(config_id: str) -> str:
    config = BUILTIN_OCIO_CONFIGS.get(config_id) or BUILTIN_OCIO_CONFIGS["nuke-default"]
    path = resources.files("seventh_convert").joinpath(config.config_relative_path)
    return str(path)


def _builtin_ocio_config(config_id: str) -> BuiltinOcioConfig:
    return BUILTIN_OCIO_CONFIGS.get(config_id) or BUILTIN_OCIO_CONFIGS["nuke-default"]


class PreferencesDialog(QDialog):
    def __init__(
        self,
        parent: QWidget | None,
        workflow: str,
        ocio_config_path: str,
        builtin_ocio_config: str,
        ocio_status: str,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Preferences")
        layout = QVBoxLayout(self)

        color_group = QGroupBox("Color Management")
        form = QFormLayout(color_group)

        self.workflow_combo = QComboBox()
        self.workflow_combo.addItem("None", COLOR_WORKFLOW_NONE)
        self.workflow_combo.addItem("Nuke", COLOR_WORKFLOW_BUILTIN_OCIO)
        self.workflow_combo.addItem("OCIO", COLOR_WORKFLOW_OCIO)
        self._custom_ocio_config_path = ocio_config_path
        self._set_combo_data(
            self.workflow_combo,
            _normalize_color_workflow(workflow),
        )
        form.addRow("Color Management", self.workflow_combo)

        path_row = QHBoxLayout()
        self.ocio_config_edit = QLineEdit(ocio_config_path)
        self.ocio_config_edit.setPlaceholderText("Choose config.ocio")
        self.ocio_browse_button = QPushButton("Browse")
        self.ocio_browse_button.clicked.connect(self.browse_ocio_config)
        path_row.addWidget(self.ocio_config_edit, stretch=1)
        path_row.addWidget(self.ocio_browse_button)
        form.addRow("OCIO Config", path_row)

        self.ocio_status_label = QLabel(ocio_status)
        self.ocio_status_label.setWordWrap(True)
        form.addRow("Status", self.ocio_status_label)

        self.workflow_combo.currentIndexChanged.connect(lambda _index: self.refresh_status())
        self.ocio_config_edit.textChanged.connect(self.handle_ocio_config_text_changed)
        layout.addWidget(color_group)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.refresh_status()

    def selected_workflow(self) -> str:
        return str(self.workflow_combo.currentData())

    def selected_ocio_config_path(self) -> str:
        if self.selected_workflow() != COLOR_WORKFLOW_OCIO:
            return self._custom_ocio_config_path.strip()
        return self.ocio_config_edit.text().strip()

    def selected_builtin_ocio_config(self) -> str:
        return "nuke-default"

    def handle_ocio_config_text_changed(self, text: str) -> None:
        if self.selected_workflow() == COLOR_WORKFLOW_OCIO:
            self._custom_ocio_config_path = text.strip()
        self.refresh_status()

    def browse_ocio_config(self) -> None:
        start = self.selected_ocio_config_path()
        start_path = str(Path(start).expanduser().parent) if start else str(Path.home())
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Choose OCIO config",
            start_path,
            "OCIO config (*.ocio);;All files (*)",
        )
        if path:
            self.ocio_config_edit.setText(path)

    def refresh_status(self) -> None:
        workflow = self.selected_workflow()
        self.ocio_config_edit.setEnabled(workflow == COLOR_WORKFLOW_OCIO)
        self.ocio_browse_button.setEnabled(workflow == COLOR_WORKFLOW_OCIO)
        if workflow == COLOR_WORKFLOW_NONE:
            if self.ocio_config_edit.text() == _builtin_ocio_config(self.selected_builtin_ocio_config()).label:
                self.ocio_config_edit.blockSignals(True)
                self.ocio_config_edit.setText(self._custom_ocio_config_path)
                self.ocio_config_edit.blockSignals(False)
            self.ocio_status_label.setText("Color management disabled")
            return
        if workflow == COLOR_WORKFLOW_BUILTIN_OCIO:
            config = _builtin_ocio_config(self.selected_builtin_ocio_config())
            if self.ocio_config_edit.text() != config.label:
                self.ocio_config_edit.blockSignals(True)
                self.ocio_config_edit.setText(config.label)
                self.ocio_config_edit.blockSignals(False)
            _color_spaces, status = _load_ocio_color_spaces(_builtin_ocio_config_path(config.id))
            self.ocio_status_label.setText(f"{config.label}: {status}")
            return
        if self.ocio_config_edit.text() == _builtin_ocio_config(self.selected_builtin_ocio_config()).label:
            self.ocio_config_edit.blockSignals(True)
            self.ocio_config_edit.setText(self._custom_ocio_config_path)
            self.ocio_config_edit.blockSignals(False)
        _color_spaces, status = _load_ocio_color_spaces(self.selected_ocio_config_path())
        self.ocio_status_label.setText(status)

    def _set_combo_data(self, combo: QComboBox, value: str) -> None:
        index = combo.findData(value)
        if index >= 0:
            combo.setCurrentIndex(index)


class MainWindow(QMainWindow):
    def __init__(
        self,
        use_media: bool | None = None,
        settings: QSettings | None = None,
        app_config_dir: Path | None = None,
    ) -> None:
        super().__init__()
        self.setWindowTitle(APP_DISPLAY_NAME)
        self.resize(1180, 760)
        self.setAcceptDrops(True)

        self.presets = load_presets()
        self.settings = settings or QSettings(APP_SETTINGS_ORG, APP_SETTINGS_NAME)
        self.app_config_dir = app_config_dir or _app_config_dir()
        self.app_settings = _read_app_settings(self.app_config_dir)
        self.user_presets_dir = _user_presets_dir(self.app_config_dir)
        self.color_workflow = _normalize_color_workflow(str(self.settings.value("color/workflow", COLOR_WORKFLOW_NONE)))
        self.ocio_config_path = str(self.settings.value("ocio/config_path", ""))
        self.builtin_ocio_config = str(self.settings.value("ocio/builtin_config", "nuke-default"))
        self.ocio_color_spaces: list[str] = []
        self.ocio_status = "No OCIO config selected"
        self.reload_ocio_config()
        self.current_probe_json: dict | None = None
        self.current_input_has_audio = False
        self.current_input_unsupported_reason: str | None = None
        self.last_error_report = ""
        self.current_worker: ConvertWorker | None = None
        self.update_check_worker: UpdateCheckWorker | None = None
        self.update_handoff_dir: Path | None = None
        self.queue_jobs: list[QueueJobSnapshot] = []
        self.queue_run_all_active = False
        self.queue_pause_requested = False
        self.queue_cancel_requested = False
        self._updating_queue_table = False
        self.use_media = os.environ.get("QT_QPA_PLATFORM") != "offscreen" if use_media is None else use_media
        self.source_rate = Fraction(25)
        self.source_is_vfr = False
        self.current_input_gap_warning: str | None = None
        self._audio_copy_replaced = False
        self.fps_value_is_manual = False
        self.current_source_raster_size: QSize | None = None
        self.output_directory_override: Path | None = None
        self._updating_scale_controls = False

        self.player: QMediaPlayer | None = None
        self.audio_output: QAudioOutput | None = None
        self.video_widget: QVideoWidget | None = None
        self.video_sink: QVideoSink | None = None
        self._last_video_source_pixmap = QPixmap()
        self.preview_source_path: Path | None = None
        self.preview_is_sequence = False
        self.preview_proxy_path: Path | None = None
        self.preview_proxy_requested_for: Path | None = None
        self.preview_proxy_worker: PreviewProxyWorker | None = None
        self.preview_proxy_cache_key = ""
        self.preview_proxy_pending = False
        self.preview_is_color_managed = False
        self.preview_is_raw_playback = False
        self.preview_frame_worker: PreviewFrameWorker | None = None
        self.preview_frame_pixmap = QPixmap()
        self.preview_frame_cache_key = ""
        self.preview_frame_source_path: Path | None = None
        self.preview_frame_position_ms: int | None = None
        self.preview_frame_pending: tuple[Path, str, int | None] | None = None
        self.preview_frame_render_timer = QTimer(self)
        self.preview_frame_render_timer.setSingleShot(True)
        self.preview_frame_render_timer.timeout.connect(self.render_video_frame)
        self._video_color_position_ms: int | None = None
        self.current_input_is_sequence = False
        self.current_input_sequence_start: int | None = None
        self.current_input_sequence_end: int | None = None
        self.current_input_sequence_frame_count: int | None = None
        self.current_input_sequence_start_text: str | None = None
        self.current_input_sequence_end_text: str | None = None
        self.sequence_timer = QTimer(self)
        self.sequence_timer.timeout.connect(self.advance_sequence_frame)
        self.input_edit_refresh_timer = QTimer(self)
        self.input_edit_refresh_timer.setSingleShot(True)
        self.input_edit_refresh_timer.timeout.connect(self.refresh_from_manual_input_path)
        self.output_path_is_manual = False
        self.sequence_preview_frames: list[Path] = []
        self.sequence_frame_index = 0

        self.main_widget = QWidget()
        self.main_layout = QVBoxLayout(self.main_widget)
        self.main_layout.setContentsMargins(0, 0, 0, 0)
        self.tabs = QTabWidget()
        self.main_layout.addWidget(self.tabs, stretch=1)
        self.main_layout.addWidget(self._build_status_panel())
        self.setCentralWidget(self.main_widget)

        self._build_convert_tab()
        self._build_media_info_tab()
        self._build_queue_tab()
        self._build_logs_tab()
        self._build_menu()
        self.rust_preview = PreviewController(self)
        self.fps_edit.editingFinished.connect(self.update_range_markers_from_edits)
        self.fps_edit.editingFinished.connect(self.rust_preview.refresh)
        if not self.rust_preview.available:
            self.append_log("Rust preview is not built; using Qt preview. Build with: python -m seventh_convert.build_player")

    @property
    def current_rate(self) -> Fraction:
        """Exact source rate; sequences have none of their own and use the FPS field."""
        if self.input_is_sequence():
            return parse_rate(self.fps_edit.text()) or Fraction(24)
        return self.source_rate

    @property
    def current_fps(self) -> float:
        return float(self.current_rate)

    def _stop_conversion_before_close(self) -> bool:
        worker = self.current_worker
        if worker is None or not worker.isRunning():
            return True
        answer = QMessageBox.question(
            self,
            "Conversion is running",
            "Stop the active conversion and close?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return False
        self.queue_cancel_requested = True
        self.queue_run_all_active = False
        worker.cancel()
        if not worker.wait(10_000) and worker.process is not None:
            worker.process.kill()
        worker.wait()
        return True

    def closeEvent(self, event) -> None:
        if not self._stop_conversion_before_close():
            event.ignore()
            return
        self.rust_preview.shutdown()
        self.sequence_timer.stop()
        self.preview_frame_render_timer.stop()
        if self.preview_frame_worker is not None:
            self.preview_frame_worker.cancel()
            self.preview_frame_worker.wait(3000)
        if self.player:
            self.player.stop()
        super().closeEvent(event)

    def _build_menu(self) -> None:
        file_menu = self.menuBar().addMenu("&File")
        open_action = QAction("Open Input", self)
        open_action.triggered.connect(self.browse_input)
        file_menu.addAction(open_action)

        save_preset_action = QAction("Save Preset...", self)
        save_preset_action.triggered.connect(self.save_user_preset)
        file_menu.addAction(save_preset_action)

        load_preset_action = QAction("Load Preset...", self)
        load_preset_action.triggered.connect(self.load_user_preset)
        file_menu.addAction(load_preset_action)

        file_menu.addSeparator()

        open_output_folder_action = QAction("Open Output Folder", self)
        open_output_folder_action.triggered.connect(self.open_output_folder)
        file_menu.addAction(open_output_folder_action)

        file_menu.addSeparator()

        quit_action = QAction("Quit", self)
        quit_action.triggered.connect(self.close)
        file_menu.addAction(quit_action)

        edit_menu = self.menuBar().addMenu("&Edit")
        preferences_action = QAction("Preferences", self)
        preferences_action.triggered.connect(self.open_preferences)
        edit_menu.addAction(preferences_action)

        help_menu = self.menuBar().addMenu("&Help")
        check_updates_action = QAction("Check for Updates...", self)
        check_updates_action.triggered.connect(self.check_for_updates)
        help_menu.addAction(check_updates_action)

        update_action = QAction("Update (Only Linux Update)", self)
        update_action.setEnabled(sys.platform.startswith("linux"))
        update_action.triggered.connect(self.check_for_updates)
        help_menu.addAction(update_action)

        runtime_action = QAction("Runtime", self)
        runtime_action.triggered.connect(self.show_runtime)
        help_menu.addAction(runtime_action)

        copy_last_error_action = QAction("Copy Last Error", self)
        copy_last_error_action.triggered.connect(self.copy_last_error)
        help_menu.addAction(copy_last_error_action)

        about_action = QAction("About", self)
        about_action.triggered.connect(self.show_about)
        help_menu.addAction(about_action)

    def show_about(self) -> None:
        QMessageBox.about(
            self,
            f"About {APP_DISPLAY_NAME}",
            "\n".join((
                f"{APP_DISPLAY_NAME}",
                f"Version: {__version__}",
                "",
                "Desktop media converter for VFX workflows.",
                "",
                "GitHub: https://github.com/Slavich86/7th-convert",
                "",
                "Donate for converter development",
                "PayPal: sl.oxuta@gmail.com",
            )),
        )

    def show_runtime(self) -> None:
        QMessageBox.information(
            self,
            "Runtime",
            "\n".join((
                "Runtime dependencies",
                "",
                f"Python: {platform.python_version()}",
                f"Qt/PySide6: {qVersion()}",
                f"FFmpeg: {_tool_status('ffmpeg')}",
                f"FFprobe: {_tool_status('ffprobe')}",
                f"OpenEXR Python: {_python_module_status('OpenEXR')}",
                f"PyOpenColorIO: {_python_module_status('PyOpenColorIO')}",
                "",
                f"Config: {_app_config_dir()}",
            )),
        )

    def copy_last_error(self) -> None:
        if not self.last_error_report:
            QMessageBox.information(self, "Copy Last Error", "No application or conversion error has been recorded yet.")
            return
        QApplication.clipboard().setText(self.last_error_report)
        self.progress_label.setText("Last error copied")

    def check_for_updates(self) -> None:
        if self.update_check_worker is not None and self.update_check_worker.isRunning():
            QMessageBox.information(self, "Check for Updates", "Update check is already running.")
            return
        self.progress_label.setText("Checking for updates...")
        worker = UpdateCheckWorker(self)
        worker.update_found.connect(self.handle_update_found)
        worker.up_to_date.connect(self.handle_up_to_date)
        worker.failed.connect(self.handle_update_check_failed)
        worker.finished.connect(worker.deleteLater)
        worker.finished.connect(lambda: setattr(self, "update_check_worker", None))
        self.update_check_worker = worker
        worker.start()

    def handle_update_found(self, latest_tag: str, url: str) -> None:
        self.progress_label.setText("Update available")
        repo_root = _app_repo_root()
        if repo_root is None or not sys.platform.startswith("linux"):
            QMessageBox.information(
                self,
                "Update Available",
                f"Current version: {__version__}\nLatest version: {latest_tag}\n\n{url}",
            )
            return

        reply = QMessageBox.question(
            self,
            "Update Available",
            f"Current version: {__version__}\nLatest version: {latest_tag}\n\n"
            f"Update converter automatically in:\n{repo_root}?\n\n"
            f"The converter will close, update in a separate terminal, and restart.\n"
            + ("Local changes must be committed or stashed first." if (repo_root / ".git").exists()
               else "Settings and presets are kept; replaced files go to .previous-version."),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            self._start_self_update(repo_root, latest_tag)
        else:
            QDesktopServices.openUrl(QUrl(url))

    def _start_self_update(self, repo_root: Path, latest_tag: str) -> None:
        from .self_update import launch_update

        if self.update_handoff_dir is not None:
            return
        if self.current_worker is not None and self.current_worker.isRunning():
            QMessageBox.warning(self, "Update", "Wait for conversion to finish before updating.")
            return
        try:
            self.settings.sync()
            self.update_handoff_dir = launch_update(repo_root, latest_tag, _app_logs_dir(self.app_config_dir))
        except Exception as exc:
            self.record_error("Update failed", str(exc))
            QMessageBox.warning(self, "Update Failed", str(exc))
            return
        self.setEnabled(False)
        self.progress_label.setText("Waiting for update terminal...")
        self._update_handoff_deadline = time.monotonic() + 15
        self._update_handoff_timer = QTimer(self)
        self._update_handoff_timer.timeout.connect(self._poll_update_terminal)
        self._update_handoff_timer.start(100)

    def _poll_update_terminal(self) -> None:
        directory = self.update_handoff_dir
        if directory is None:
            return
        check_running = self.update_check_worker is not None and self.update_check_worker.isRunning()
        if (directory / "ready").exists() and not check_running:
            self._update_handoff_timer.stop()
            self.close()
            return
        if time.monotonic() >= self._update_handoff_deadline:
            self._update_handoff_timer.stop()
            (directory / "cancel").touch()
            self.update_handoff_dir = None
            self.setEnabled(True)
            QMessageBox.warning(self, "Update Failed", "The update terminal did not start. The converter will remain open.")

    def handle_up_to_date(self, latest_tag: str) -> None:
        self.progress_label.setText("Up to date")
        QMessageBox.information(
            self,
            "Check for Updates",
            f"{APP_DISPLAY_NAME} is up to date.\n\nCurrent version: {__version__}\nLatest GitHub tag: {latest_tag}",
        )

    def handle_update_check_failed(self, message: str) -> None:
        self.progress_label.setText("Update check failed")
        self.record_error("Check for Updates failed", message)
        QMessageBox.warning(self, "Check for Updates failed", message)

    def record_error(
        self,
        title: str,
        message: str,
        *,
        job: ConvertJob | None = None,
        command: list[str] | None = None,
        traceback_text: str | None = None,
    ) -> None:
        report = _error_report(
            title,
            message,
            config_dir=self.app_config_dir,
            input_path=job.input if job else Path(self.input_edit.text()).expanduser() if self.input_edit.text().strip() else None,
            output_path=job.output if job else Path(self.output_edit.text()).expanduser() if self.output_edit.text().strip() else None,
            file_type=str(self.file_type_combo.currentData()) if hasattr(self, "file_type_combo") else None,
            codec=self.selected_codec() if hasattr(self, "codec_combo") else None,
            input_transform=self.selected_input_transform() if hasattr(self, "input_transform_combo") else None,
            output_transform=self.selected_output_transform() if hasattr(self, "output_transform_combo") else None,
            command=command,
            traceback_text=traceback_text,
        )
        self.last_error_report = report
        _append_error_log(report, self.app_config_dir)

    def reload_ocio_config(self) -> None:
        if self.color_workflow == COLOR_WORKFLOW_NONE:
            self.ocio_color_spaces = []
            self.ocio_status = "Color management disabled"
            return
        if self.color_workflow == COLOR_WORKFLOW_BUILTIN_OCIO:
            config = _builtin_ocio_config(self.builtin_ocio_config)
            self.ocio_color_spaces, status = _load_ocio_color_spaces(_builtin_ocio_config_path(config.id))
            self.ocio_status = f"{config.label}: {status}"
            return
        if self.color_workflow == COLOR_WORKFLOW_OCIO:
            self.ocio_color_spaces, self.ocio_status = _load_ocio_color_spaces(self.ocio_config_path)
            return
        self.color_workflow = COLOR_WORKFLOW_NONE
        self.ocio_color_spaces = []
        self.ocio_status = "Color management disabled"

    def ocio_workflow_is_active(self) -> bool:
        return self.color_workflow in {COLOR_WORKFLOW_BUILTIN_OCIO, COLOR_WORKFLOW_OCIO} and bool(self.ocio_color_spaces)

    def active_ocio_config_path(self) -> str:
        if self.color_workflow == COLOR_WORKFLOW_BUILTIN_OCIO:
            return _builtin_ocio_config_path(self.builtin_ocio_config)
        if self.color_workflow == COLOR_WORKFLOW_OCIO:
            return self.ocio_config_path
        return ""

    def open_preferences(self) -> None:
        dialog = PreferencesDialog(
            self,
            workflow=self.color_workflow,
            ocio_config_path=self.ocio_config_path,
            builtin_ocio_config=self.builtin_ocio_config,
            ocio_status=self.ocio_status,
        )
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        self.apply_color_preferences(
            dialog.selected_workflow(),
            dialog.selected_ocio_config_path(),
            dialog.selected_builtin_ocio_config(),
        )

    def apply_color_preferences(
        self,
        workflow: str,
        ocio_config_path: str,
        builtin_ocio_config: str | None = None,
    ) -> None:
        self.color_workflow = _normalize_color_workflow(workflow)
        self.ocio_config_path = ocio_config_path
        if builtin_ocio_config:
            self.builtin_ocio_config = builtin_ocio_config
        self.settings.setValue("color/workflow", self.color_workflow)
        self.settings.setValue("ocio/config_path", self.ocio_config_path)
        self.settings.setValue("ocio/builtin_config", self.builtin_ocio_config)
        self.reload_ocio_config()
        self.refresh_color_transform_options()
        self.refresh_color_transform_defaults()
        self.refresh_color_transform_visibility()
        self.refresh_preview_display_transform()

    def save_user_preset(self) -> None:
        self.user_presets_dir.mkdir(parents=True, exist_ok=True)
        path, _selected_filter = QFileDialog.getSaveFileName(
            self,
            "Save converter preset",
            str(self._default_save_preset_path()),
            "7th VFX converter presets (*.json);;All files (*)",
        )
        if not path:
            return
        preset_path = Path(path).expanduser()
        if preset_path.suffix.lower() != USER_PRESET_EXTENSION:
            preset_path = preset_path.with_suffix(USER_PRESET_EXTENSION)
        try:
            preset_path.parent.mkdir(parents=True, exist_ok=True)
            preset_path.write_text(
                json.dumps(self.converter_user_preset(), indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
        except Exception as exc:  # noqa: BLE001 - concise UI message.
            self.record_error("Save Preset failed", str(exc), traceback_text=traceback.format_exc())
            QMessageBox.warning(self, "Save Preset failed", str(exc))
            return
        self._remember_directory("last_preset_dir", preset_path.parent)
        self.progress_label.setText(f"Preset saved: {preset_path.name}")

    def load_user_preset(self) -> None:
        self.user_presets_dir.mkdir(parents=True, exist_ok=True)
        path, _selected_filter = QFileDialog.getOpenFileName(
            self,
            "Load converter preset",
            str(self._last_directory("last_preset_dir", self.user_presets_dir)),
            "7th VFX converter presets (*.json);;All files (*)",
        )
        if not path:
            return
        preset_path = Path(path).expanduser()
        try:
            data = json.loads(preset_path.read_text(encoding="utf-8"))
            self.apply_user_preset(data)
        except Exception as exc:  # noqa: BLE001 - concise UI message.
            self.record_error("Load Preset failed", str(exc), traceback_text=traceback.format_exc())
            QMessageBox.warning(self, "Load Preset failed", str(exc))
            return
        self._remember_directory("last_preset_dir", preset_path.parent)
        self.progress_label.setText(f"Preset loaded: {preset_path.name}")

    def converter_user_preset(self) -> dict:
        return {
            "version": USER_PRESET_VERSION,
            "app": APP_DISPLAY_NAME,
            "converter": self.converter_state(),
        }

    def converter_state(self) -> dict:
        return {
            "file_type": self.selected_file_type(),
            "codec": self.selected_codec(),
            "profile": self.selected_profile(),
            "fps": self.fps_edit.text().strip(),
            "fps_is_manual": self.fps_value_is_manual,
            "frame_step": self.frame_step_spin.value(),
            "time_mode": self.time_mode_combo.currentData(),
            "scale": self.scale_slider.value() / 1000,
            "scale_slider": self.scale_slider.value(),
            "output_width": self.output_width_spin.value(),
            "output_height": self.output_height_spin.value(),
            "pixel_aspect_mode": self.selected_preview_pixel_aspect_mode(),
            "manual_par": self.manual_pixel_aspect_edit.text().strip(),
            "pixel_aspect_output": self.selected_anamorph_output_mode(),
            "color_workflow": self.color_workflow,
            "builtin_ocio_config": self.builtin_ocio_config,
            "ocio_config_path": self.ocio_config_path,
            "input_transform": self.selected_input_transform(),
            "output_transform": self.selected_output_transform(),
            "output_color_tags": self.selected_output_color_tags(),
            "jpg_quality": self.jpg_quality_slider.value(),
            "audio_format": self.audio_format_combo.currentData(),
            "audio_profile": self.audio_profile_combo.currentData(),
            "copy_video_add_audio": self.copy_video_add_audio_check.isChecked(),
            "overwrite": self.overwrite_check.isChecked(),
        }

    def apply_user_preset(self, data: dict) -> None:
        """Apply conversion settings only; paths and In/Out of the current job stay."""
        if not isinstance(data, dict):
            raise ValueError("Preset JSON must be an object")
        converter = data.get("converter")
        if not isinstance(converter, dict):
            raise ValueError("Preset does not contain converter settings")

        workflow = str(converter.get("color_workflow") or self.color_workflow)
        ocio_config_path = str(converter.get("ocio_config_path") or self.ocio_config_path)
        builtin_ocio_config = str(converter.get("builtin_ocio_config") or self.builtin_ocio_config)
        self.apply_color_preferences(workflow, ocio_config_path, builtin_ocio_config)

        self._set_combo_data(self.file_type_combo, str(converter.get("file_type") or self.selected_file_type()))
        self.refresh_output_controls()
        self._set_combo_data(self.codec_combo, str(converter.get("codec") or self.selected_codec()))
        self.refresh_profile_controls()
        self._set_combo_data(self.codec_profile_combo, str(converter.get("profile") or self.selected_profile()))

        self.fps_value_is_manual = bool(converter.get("fps_is_manual", True))
        if self.fps_value_is_manual:
            self.fps_edit.setText(str(converter.get("fps") or self.fps_edit.text()))
        else:
            self.refresh_fps_from_input_metadata()
        try:
            self.frame_step_spin.setValue(int(converter.get("frame_step") or 1))
        except (TypeError, ValueError):
            self.frame_step_spin.setValue(1)
        self._set_combo_data(self.time_mode_combo, str(converter.get("time_mode") or self.time_mode_combo.currentData()))
        self.update_range_markers_from_edits()

        self.preview_pixel_aspect_combo.setCurrentIndex(max(
            self.preview_pixel_aspect_combo.findData(str(converter.get("pixel_aspect_mode") or PIXEL_ASPECT_AUTO)),
            0,
        ))
        self.manual_pixel_aspect_edit.setText(str(converter.get("manual_par") or "1.0"))
        self.anamorph_output_combo.setCurrentIndex(max(
            self.anamorph_output_combo.findData(str(converter.get("pixel_aspect_output") or ANAMORPH_OUTPUT_PRESERVE)),
            0,
        ))
        self.jpg_quality_slider.setValue(int(converter.get("jpg_quality") or self.jpg_quality_slider.value()))
        self.overwrite_check.setChecked(bool(converter.get("overwrite", False)))

        self._set_combo_data(self.audio_format_combo, str(converter.get("audio_format") or self.audio_format_combo.currentData()))
        self.refresh_audio_profile_controls()
        self._set_combo_data(self.audio_profile_combo, str(converter.get("audio_profile") or self.audio_profile_combo.currentData()))
        self.copy_video_add_audio_check.setChecked(bool(converter.get("copy_video_add_audio", False)))

        self._set_combo_data(self.input_transform_combo, str(converter.get("input_transform") or self.selected_input_transform()))
        self._set_combo_data(self.output_transform_combo, str(converter.get("output_transform") or self.selected_output_transform()))
        self._set_combo_data(self.output_color_tags_combo, str(converter.get("output_color_tags") or "auto"))
        self.scale_slider.setValue(int(converter.get("scale_slider") or round(float(converter.get("scale") or 1.0) * 1000)))
        self._restore_exact_output_size(converter)
        self.refresh_video_copy_audio_controls()
        self.refresh_preview_display_transform()
        self.refresh_media_info_summary()

    def _restore_exact_output_size(self, converter: dict) -> None:
        """The slider keeps three decimals; reuse the saved pixels when they describe the same size."""
        base = self.base_output_raster_size()
        width, height = int(converter.get("output_width") or 0), int(converter.get("output_height") or 0)
        if base is None or width <= 0 or height <= 0:
            return
        scale = self.scale_slider.value() / 1000
        tolerance = self.output_dimension_multiple() + 1
        if (abs(width - base.width() * scale) <= base.width() * 0.0005 + tolerance
                and abs(height - base.height() * scale) <= base.height() * 0.0005 + tolerance):
            self._set_scale_controls(width, height, scale)

    def _default_save_preset_path(self) -> Path:
        stem = Path(self.output_edit.text().strip()).stem if self.output_edit.text().strip() else "converter_preset"
        stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", stem).strip("._") or "converter_preset"
        directory = self._last_directory("last_preset_dir", self.user_presets_dir)
        return directory / f"{stem}{USER_PRESET_EXTENSION}"

    def _last_directory(self, key: str, fallback: Path | None = None) -> Path:
        directory = _existing_directory_from_setting(self.app_settings, key)
        if directory:
            return directory
        if fallback and fallback.exists() and fallback.is_dir():
            return fallback
        return Path.home()

    def _remember_directory(self, key: str, directory: Path | None) -> None:
        if directory is None:
            return
        path = directory.expanduser()
        if not path.exists() or not path.is_dir():
            return
        self.app_settings[key] = str(path)
        _write_app_settings(self.app_settings, self.app_config_dir)

    def open_output_folder(self) -> None:
        output_text = self.output_edit.text().strip()
        if not output_text:
            QMessageBox.warning(self, "Open Output Folder failed", "Output path is empty.")
            return
        directory = Path(output_text).expanduser().parent
        if not directory.exists() or not directory.is_dir():
            QMessageBox.warning(self, "Open Output Folder failed", f"Folder does not exist:\n{directory}")
            return
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(directory))):
            self.record_error("Open Output Folder failed", f"Could not open folder: {directory}")
            QMessageBox.warning(self, "Open Output Folder failed", f"Could not open folder:\n{directory}")

    def _build_convert_tab(self) -> None:
        tab = QWidget()
        root = QVBoxLayout(tab)

        input_row = QGridLayout()
        self.input_edit = QLineEdit()
        self.input_edit.setAcceptDrops(True)
        self.input_edit.installEventFilter(self)
        self.input_edit.textChanged.connect(lambda _text: self.schedule_manual_input_refresh())
        self.input_range_edit = QLineEdit()
        self.input_range_edit.setReadOnly(True)
        self.input_range_edit.setPlaceholderText("No sequence range selected")
        self.input_browse_button = QPushButton("Browse")
        self.input_browse_button.clicked.connect(self.browse_input)
        self.audio_input_edit = QLineEdit()
        self.audio_input_edit.setAcceptDrops(True)
        self.audio_input_edit.installEventFilter(self)
        self.audio_input_edit.textChanged.connect(lambda _text: self.handle_audio_input_changed())
        self.audio_input_browse_button = QPushButton("Browse")
        self.audio_input_browse_button.clicked.connect(self.browse_audio_input)
        input_row.addWidget(QLabel("Input"), 0, 0)
        input_row.addWidget(self.input_edit, 0, 1)
        input_row.addWidget(self.input_browse_button, 0, 2)
        input_row.addWidget(QLabel("Range"), 1, 0)
        input_row.addWidget(self.input_range_edit, 1, 1, 1, 2)
        input_row.addWidget(QLabel("Audio Input"), 2, 0)
        input_row.addWidget(self.audio_input_edit, 2, 1)
        input_row.addWidget(self.audio_input_browse_button, 2, 2)
        root.addLayout(input_row)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.addWidget(self._build_player_panel())
        settings_panel = self._build_settings_panel()
        self.settings_scroll = QScrollArea()
        self.settings_scroll.setWidgetResizable(True)
        self.settings_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.settings_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.settings_scroll.setWidget(settings_panel)
        self.settings_scroll.viewport().setAutoFillBackground(False)
        settings_panel.setAutoFillBackground(False)
        self.settings_scroll.setMinimumWidth(
            settings_panel.minimumSizeHint().width() + self.settings_scroll.verticalScrollBar().sizeHint().width())
        self._wheel_guard = WheelGuard(self)
        for kind in (QComboBox, QSpinBox, QSlider):
            for widget in settings_panel.findChildren(kind):
                widget.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
                widget.installEventFilter(self._wheel_guard)
        splitter.addWidget(self.settings_scroll)
        splitter.setSizes([700, 420])
        root.addWidget(splitter, stretch=1)

        action_row = QHBoxLayout()
        self.add_queue_button = QPushButton("Add to Queue")
        self.add_queue_button.clicked.connect(self.add_to_queue)
        self.convert_button = QPushButton("Convert Now")
        self.convert_button.clicked.connect(self.convert_now)
        action_row.addWidget(self.add_queue_button)
        action_row.addWidget(self.convert_button)
        action_row.addStretch(1)
        root.addLayout(action_row)

        self.tabs.addTab(tab, "Convert")

    def _build_status_panel(self) -> QWidget:
        panel = QFrame()
        panel.setObjectName("GlobalStatusPanel")
        panel.setFrameShape(QFrame.Shape.StyledPanel)
        layout = QHBoxLayout(panel)
        layout.setContentsMargins(8, 4, 8, 4)
        self.progress_bar = QProgressBar()
        self.progress_label = QLabel("Idle")
        self.stop_convert_button = QPushButton("Stop")
        self.stop_convert_button.setEnabled(False)
        self.stop_convert_button.clicked.connect(self.cancel_queue)
        layout.addWidget(QLabel("Progress"))
        layout.addWidget(self.progress_bar, stretch=1)
        layout.addWidget(self.progress_label)
        layout.addWidget(self.stop_convert_button)
        return panel

    def _build_player_panel(self) -> QWidget:
        panel = QWidget()
        layout = QVBoxLayout(panel)
        monitor_row = QHBoxLayout()
        monitor_row.addWidget(QLabel("Display"))
        self.monitor_combo = QComboBox()
        self.monitor_combo.setAccessibleName("Player monitor color space")
        for label, value in MONITORS:
            self.monitor_combo.addItem(label, value)
        self._set_combo_data(self.monitor_combo, str(self.settings.value("player/monitor", "srgb")))
        self.monitor_combo.currentIndexChanged.connect(self.handle_monitor_changed)
        monitor_row.addWidget(self.monitor_combo)
        monitor_row.addStretch(1)
        layout.addLayout(monitor_row)
        self.preview_container = QWidget()
        self.preview_container.setAcceptDrops(True)
        self.preview_container.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.preview_layout = QVBoxLayout(self.preview_container)
        self.preview_layout.setContentsMargins(0, 0, 0, 0)
        self.preview_placeholder = PreviewLabel("Open a media file to preview")
        self.preview_placeholder.setAcceptDrops(True)
        self.preview_placeholder.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview_placeholder.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.preview_placeholder.setMinimumHeight(320)
        self.preview_placeholder.setStyleSheet("background: #111; color: #bbb;")
        self.preview_layout.addWidget(self.preview_placeholder)
        layout.addWidget(self.preview_container, stretch=1)

        controls = QHBoxLayout()
        self.play_button = QPushButton()
        self.play_button.setFixedWidth(36)
        self.play_button.setIconSize(QSize(20, 20))
        self.update_playback_button(False)
        self.play_button.clicked.connect(self.toggle_playback)
        self.stop_button = QPushButton()
        self.stop_button.setFixedWidth(36)
        self.stop_button.setIconSize(QSize(20, 20))
        self.stop_button.setIcon(self.style().standardIcon(QStyle.StandardPixmap.SP_MediaStop))
        self.stop_button.setToolTip("Stop")
        self.stop_button.setAccessibleName("Stop")
        self.stop_button.clicked.connect(self.stop_playback)
        self.position_slider = TimelineSlider(Qt.Orientation.Horizontal)
        self.set_playback_controls_enabled(False)
        self.position_slider.setEnabled(False)
        self.position_slider.sliderMoved.connect(self.seek_preview_position)
        self.position_slider.set_marker_value_mapper(self._ms_to_slider_value)
        self.current_frame_label = QLabel("Frame: -")
        self.current_frame_label.setMinimumWidth(92)
        controls.addWidget(self.play_button)
        controls.addWidget(self.stop_button)
        controls.addWidget(self.position_slider, stretch=1)
        controls.addWidget(self.current_frame_label)
        layout.addLayout(controls)

        range_row = QHBoxLayout()
        self.time_mode_combo = QComboBox()
        self.time_mode_combo.addItem("Seconds", "seconds")
        self.time_mode_combo.addItem("Frames", "frames")
        self.time_mode_combo.currentIndexChanged.connect(lambda _index: self.switch_time_display_mode())
        self.in_edit = QLineEdit()
        self.in_edit.setPlaceholderText("00:00:00.000")
        self.in_edit.editingFinished.connect(self.update_range_markers_from_edits)
        self.out_edit = QLineEdit()
        self.out_edit.setPlaceholderText("00:00:10.000")
        self.out_edit.editingFinished.connect(self.update_range_markers_from_edits)
        self.set_in_button = QPushButton("Set In")
        self.set_in_button.clicked.connect(self.set_in_point)
        self.set_out_button = QPushButton("Set Out")
        self.set_out_button.clicked.connect(self.set_out_point)
        self.clear_range_button = QPushButton("Clear")
        self.clear_range_button.clicked.connect(self.clear_range)
        range_row.addWidget(self.time_mode_combo)
        range_row.addWidget(QLabel("In"))
        range_row.addWidget(self.in_edit)
        range_row.addWidget(self.set_in_button)
        range_row.addWidget(QLabel("Out"))
        range_row.addWidget(self.out_edit)
        range_row.addWidget(self.set_out_button)
        range_row.addWidget(self.clear_range_button)
        layout.addLayout(range_row)
        for widget in (panel, self.preview_container, self.preview_placeholder, self.play_button, self.stop_button, self.position_slider):
            widget.installEventFilter(self)
        return panel

    def _build_settings_panel(self) -> QWidget:
        group = QGroupBox("Conversion Settings")
        layout = QFormLayout(group)

        geometry_group = QGroupBox("Image")
        geometry_layout = QFormLayout(geometry_group)

        self.scale_label = QLabel("1.000")
        scale_row = QHBoxLayout()
        self.scale_slider = QSlider(Qt.Orientation.Horizontal)
        self.scale_slider.setRange(0, 2000)
        self.scale_slider.setValue(1000)
        self.scale_slider.valueChanged.connect(self.handle_scale_slider_changed)
        self.scale_label.setMinimumWidth(44)
        scale_row.addWidget(self.scale_slider, stretch=1)
        scale_row.addWidget(self.scale_label)
        geometry_layout.addRow("Scale", scale_row)

        size_row = QHBoxLayout()
        self.output_width_spin = QSpinBox()
        self.output_width_spin.setRange(1, 99999)
        self.output_width_spin.setSuffix(" px")
        self.output_width_spin.valueChanged.connect(self.handle_output_width_changed)
        self.output_height_spin = QSpinBox()
        self.output_height_spin.setRange(1, 99999)
        self.output_height_spin.setSuffix(" px")
        self.output_height_spin.valueChanged.connect(self.handle_output_height_changed)
        size_row.addWidget(self.output_width_spin)
        size_row.addWidget(QLabel("x"))
        size_row.addWidget(self.output_height_spin)
        geometry_layout.addRow("Output Size", size_row)

        self.preview_pixel_aspect_combo = QComboBox()
        self.preview_pixel_aspect_combo.addItem("Auto", PIXEL_ASPECT_AUTO)
        self.preview_pixel_aspect_combo.addItem("Manual", PIXEL_ASPECT_MANUAL)
        self.preview_pixel_aspect_combo.currentIndexChanged.connect(lambda _index: self.refresh_pixel_aspect_controls())
        geometry_layout.addRow("Pixel Aspect", self.preview_pixel_aspect_combo)

        self.manual_pixel_aspect_edit = QLineEdit("1.0")
        self.manual_pixel_aspect_edit.setPlaceholderText("1.0")
        self.manual_pixel_aspect_edit.textChanged.connect(self.handle_manual_pixel_aspect_changed)
        self.manual_pixel_aspect_edit.editingFinished.connect(self.handle_manual_pixel_aspect_changed)
        geometry_layout.addRow("Manual PAR", self.manual_pixel_aspect_edit)

        self.anamorph_output_combo = QComboBox()
        self.anamorph_output_combo.addItem("Keep Original Pixels", ANAMORPH_OUTPUT_PRESERVE)
        self.anamorph_output_combo.addItem("Resize to Square Pixels", ANAMORPH_OUTPUT_BAKE)
        self.anamorph_output_combo.currentIndexChanged.connect(lambda _index: self.refresh_scale_controls())
        geometry_layout.addRow("Pixel Aspect Output", self.anamorph_output_combo)
        layout.addRow(geometry_group)

        self.file_type_combo = QComboBox()
        for key, option in OUTPUT_OPTIONS.items():
            self.file_type_combo.addItem(option["label"], key)
        self.file_type_combo.currentIndexChanged.connect(lambda _index: self.refresh_output_controls())
        layout.addRow("File Type", self.file_type_combo)

        self.codec_combo = QComboBox()
        self.codec_combo.currentIndexChanged.connect(lambda _index: self.refresh_profile_controls())
        layout.addRow("Codec", self.codec_combo)

        self.fps_label = QLabel("FPS")
        self.fps_edit = QLineEdit("24")
        self.fps_edit.setPlaceholderText("24")
        self.fps_edit.textEdited.connect(lambda _text: self.mark_fps_manual())
        self.fps_edit.textChanged.connect(lambda _text: self.refresh_media_info_summary())
        layout.addRow(self.fps_label, self.fps_edit)

        self.frame_step_label = QLabel("Frame Step")
        self.frame_step_spin = QSpinBox()
        self.frame_step_spin.setRange(1, 1_000_000)
        self.frame_step_spin.setValue(1)
        self.frame_step_spin.setToolTip("5 saves source frames 1, 5, 10, 15...")
        layout.addRow(self.frame_step_label, self.frame_step_spin)

        self.codec_profile_label = QLabel("Codec Profile")
        self.codec_profile_combo = QComboBox()
        layout.addRow(self.codec_profile_label, self.codec_profile_combo)

        self.audio_group = QGroupBox("Audio")
        audio_layout = QFormLayout(self.audio_group)
        self.audio_format_combo = QComboBox()
        self.audio_format_combo.currentIndexChanged.connect(lambda _index: self.handle_audio_format_changed())
        audio_layout.addRow("Audio Format", self.audio_format_combo)
        self.audio_profile_label = QLabel("Audio Profile")
        self.audio_profile_combo = QComboBox()
        audio_layout.addRow(self.audio_profile_label, self.audio_profile_combo)
        self.copy_video_add_audio_check = QCheckBox("Add Audio Without Re-encoding Video")
        self.copy_video_add_audio_check.toggled.connect(lambda _checked: self.refresh_video_copy_audio_controls())
        audio_layout.addRow("", self.copy_video_add_audio_check)
        layout.addRow(self.audio_group)

        self.jpg_quality_label = QLabel("JPG Quality")
        quality_row = QHBoxLayout()
        self.jpg_quality_slider = QSlider(Qt.Orientation.Horizontal)
        self.jpg_quality_slider.setRange(0, 100)
        self.jpg_quality_slider.setValue(90)
        self.jpg_quality_value_label = QLabel("90")
        self.jpg_quality_value_label.setMinimumWidth(28)
        self.jpg_quality_slider.valueChanged.connect(lambda value: self.jpg_quality_value_label.setText(str(value)))
        quality_row.addWidget(self.jpg_quality_slider, stretch=1)
        quality_row.addWidget(self.jpg_quality_value_label)
        layout.addRow(self.jpg_quality_label, quality_row)

        self.input_transform_label = QLabel("Input Transform")
        self.output_transform_label = QLabel("Output Transform")
        self.output_color_tags_label = QLabel("Output Color Tags")
        self.input_transform_combo = QComboBox()
        self.output_transform_combo = QComboBox()
        self.output_color_tags_combo = QComboBox()
        self.output_color_tags_combo.addItem("Auto", "auto")
        self.output_color_tags_combo.addItem("sRGB / Full", "srgb")
        self.output_color_tags_combo.addItem("Rec.709 / Limited", "rec709")
        self.output_color_tags_combo.addItem("Rec.2020 HLG / Limited", "hlg")
        self.output_color_tags_combo.addItem("Preserve Source", "preserve")
        self.input_transform_combo.currentIndexChanged.connect(lambda _index: self.refresh_preview_display_transform())
        self.output_transform_combo.currentIndexChanged.connect(lambda _index: self.handle_output_transform_changed())
        self.output_color_tags_combo.currentIndexChanged.connect(lambda _index: self.handle_output_color_tags_changed())
        layout.addRow(self.input_transform_label, self.input_transform_combo)
        layout.addRow(self.output_transform_label, self.output_transform_combo)
        layout.addRow(self.output_color_tags_label, self.output_color_tags_combo)
        self.refresh_color_transform_options()
        self.refresh_color_transform_visibility()

        self.output_edit = QLineEdit()
        self.output_edit.textEdited.connect(lambda _text: self.mark_output_path_manual())
        output_row = QHBoxLayout()
        output_row.addWidget(self.output_edit)
        output_button = QPushButton("Browse")
        output_button.clicked.connect(self.browse_output)
        output_row.addWidget(output_button)
        layout.addRow("Output", output_row)

        self.overwrite_check = QCheckBox("Overwrite existing output")
        layout.addRow("", self.overwrite_check)

        self.summary_text = QPlainTextEdit()
        self.summary_text.setReadOnly(True)
        self.summary_text.setMinimumHeight(180)
        layout.addRow("Media Info", self.summary_text)

        self.refresh_output_controls()
        self.refresh_frame_step_visibility()
        self.refresh_pixel_aspect_controls()
        return group

    def _build_media_info_tab(self) -> None:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        self.metadata_table = MetadataTable(0, 2)
        self.metadata_table.setHorizontalHeaderLabels(["Key", "Value"])
        self.metadata_table.horizontalHeader().setStretchLastSection(True)
        self.metadata_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.metadata_table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.metadata_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        layout.addWidget(self.metadata_table)
        search_row = QHBoxLayout()
        search_row.addWidget(QLabel("Search metadata for"))
        self.metadata_search_edit = QLineEdit()
        self.metadata_search_edit.textChanged.connect(self.filter_metadata_table)
        search_row.addWidget(self.metadata_search_edit, stretch=1)
        layout.addLayout(search_row)
        self.tabs.addTab(tab, "Metadata")

    def _build_queue_tab(self) -> None:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        self.queue_table = QTableWidget(0, 7)
        self.queue_table.setHorizontalHeaderLabels([
            "Active",
            "Input",
            "Output",
            "Preset",
            "Status",
            "Progress",
            "Actions",
        ])
        self.queue_table.horizontalHeader().setStretchLastSection(True)
        self.queue_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.queue_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.queue_table.setEditTriggers(
            QTableWidget.EditTrigger.DoubleClicked
            | QTableWidget.EditTrigger.SelectedClicked
            | QTableWidget.EditTrigger.EditKeyPressed
        )
        self.queue_table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.queue_table.customContextMenuRequested.connect(self.open_queue_context_menu)
        self.queue_table.itemSelectionChanged.connect(self.refresh_queue_details)
        self.queue_table.itemChanged.connect(self.handle_queue_item_changed)
        layout.addWidget(self.queue_table)

        self.queue_details_text = QPlainTextEdit()
        self.queue_details_text.setReadOnly(True)
        self.queue_details_text.setMinimumHeight(150)
        layout.addWidget(self.queue_details_text)

        control_row = QHBoxLayout()
        self.start_queue_button = QPushButton("Start All Jobs")
        self.start_queue_button.clicked.connect(self.toggle_queue_run)
        self.cancel_queue_button = QPushButton("Stop")
        self.cancel_queue_button.clicked.connect(self.cancel_queue)
        control_row.addWidget(self.start_queue_button)
        control_row.addWidget(self.cancel_queue_button)
        control_row.addStretch(1)
        layout.addLayout(control_row)

        self.tabs.addTab(tab, "Queue")

    def _build_logs_tab(self) -> None:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        self.log_text = QPlainTextEdit()
        self.log_text.setObjectName("logText")
        self.log_text.setReadOnly(True)
        layout.addWidget(self.log_text)
        self.tabs.addTab(tab, "Logs")

    def browse_input(self) -> None:
        selected = SequenceFileDialog.get_input(self, self._input_dialog_start_dir())
        if not selected:
            return
        self.apply_selected_input(selected)

    def apply_selected_input(self, selected: SelectedInput) -> None:
        self.input_edit_refresh_timer.stop()
        self.input_edit.blockSignals(True)
        self.input_edit.setText(str(selected.input_path))
        self.input_edit.blockSignals(False)
        self.current_input_is_sequence = selected.is_sequence
        self.current_input_sequence_start = selected.sequence_start
        self.current_input_sequence_end = selected.sequence_end
        self.current_input_sequence_frame_count = selected.sequence_frame_count
        self.current_input_sequence_start_text = selected.sequence_start_text
        self.current_input_sequence_end_text = selected.sequence_end_text
        self.current_input_gap_warning = None
        self.current_input_has_audio = False
        self.fps_value_is_manual = False
        self.input_range_edit.setText(self._selected_range_text())
        self.refresh_audio_controls()
        self.refresh_frame_step_visibility()
        self._prepare_preview_source(selected.preview_path, selected.is_sequence)
        self.refresh_color_transform_defaults()
        next_output_path = self._auto_output_path(
            selected.input_path,
            self.current_preset(),
            output_transform=self.selected_output_transform(),
            sequence_start=selected.sequence_start,
            sequence_end=selected.sequence_end,
            sequence_start_text=selected.sequence_start_text,
            sequence_end_text=selected.sequence_end_text,
        )
        self.output_path_is_manual = False
        self.output_edit.setText(next_output_path)
        self.refresh_fps_control_visibility()
        self.probe_input(selected.preview_path)
        self._remember_directory("last_video_input_dir", selected.input_path.parent)

    def apply_dropped_file(self, path: Path) -> bool:
        suffix = path.suffix.lower()
        if not path.exists() or not path.is_file():
            QMessageBox.warning(self, "Drop failed", "Drop one file, not a folder.")
            return True
        if suffix in AUDIO_INPUT_EXTENSIONS:
            self.audio_input_edit.setText(str(path))
            self._remember_directory("last_audio_input_dir", path.parent)
            return True
        if suffix in VIDEO_INPUT_EXTENSIONS:
            self.apply_selected_input(SelectedInput(path, path, False))
            return True
        if suffix in STILL_IMAGE_EXTENSIONS:
            self.apply_selected_input(_selected_input_from_image_file(path))
            return True
        QMessageBox.warning(self, "Drop failed", f"Unsupported file type: {suffix or path.name}")
        return True

    def browse_audio_input(self) -> None:
        current = self.audio_input_edit.text().strip()
        start_path = Path(current).expanduser().parent if current else self._last_directory("last_audio_input_dir", Path.home())
        path, _selected_filter = QFileDialog.getOpenFileName(
            self,
            "Choose audio input",
            str(start_path),
            "Audio files (*.wav *.mp3 *.aac *.m4a *.flac *.ogg);;All files (*)",
        )
        if path:
            self.audio_input_edit.setText(path)
            self._remember_directory("last_audio_input_dir", Path(path).expanduser().parent)

    def handle_audio_input_changed(self) -> None:
        self.refresh_audio_controls()
        text = self.audio_input_edit.text().strip()
        if self.audio_only_enabled():
            self.output_path_is_manual = False
            self.refresh_output_path_extension()
        if not text:
            return
        path = Path(text).expanduser()
        if path.exists() and path.is_file():
            self._remember_directory("last_audio_input_dir", path.parent)

    def handle_audio_format_changed(self) -> None:
        self._audio_copy_replaced = False
        self.refresh_audio_profile_controls()
        if self.audio_only_enabled():
            self.refresh_output_path_extension()

    def schedule_manual_input_refresh(self) -> None:
        self.input_edit_refresh_timer.start(120)

    def mark_output_path_manual(self) -> None:
        self.output_path_is_manual = bool(self.output_edit.text().strip())
        if self.output_path_is_manual:
            self.output_directory_override = None

    def mark_fps_manual(self) -> None:
        self.fps_value_is_manual = bool(self.fps_edit.text().strip())

    def refresh_from_manual_input_path(self) -> None:
        input_text = self.input_edit.text().strip()
        if not input_text:
            self.refresh_audio_controls()
            if self.audio_only_enabled():
                self.output_path_is_manual = False
                self.refresh_output_path_extension()
            return
        input_path = Path(input_text).expanduser()
        sequence_start = sequence_start_number(input_path)
        frames = contiguous_sequence_frames(input_path) if sequence_start is not None else []
        available = len(sequence_frames(input_path)) if frames else 0
        self.current_input_gap_warning = None
        if len(frames) < available:
            self.current_input_gap_warning = (
                f"sequence has gaps; only {frames[0].name} - {frames[-1].name} "
                f"({len(frames)} of {available} frames) will be converted"
            )
            self.append_log(f"WARNING: {self.current_input_gap_warning}")
        sequence_end = None
        sequence_start_text = None
        sequence_end_text = None
        if frames:
            start_match = split_sequence_name(frames[0].name)
            end_match = split_sequence_name(frames[-1].name)
            if start_match and end_match:
                sequence_start = int(start_match[1])
                sequence_end = int(end_match[1])
                sequence_start_text = start_match[1]
                sequence_end_text = end_match[1]

        self.current_input_is_sequence = sequence_start is not None
        self.current_input_sequence_start = sequence_start
        self.current_input_sequence_end = sequence_end
        self.current_input_sequence_frame_count = len(frames) if frames else None
        self.current_input_sequence_start_text = sequence_start_text
        self.current_input_sequence_end_text = sequence_end_text
        self.current_input_has_audio = False
        self.fps_value_is_manual = False
        self.input_range_edit.setText(self._selected_range_text())
        self.refresh_audio_controls()
        self.refresh_frame_step_visibility()
        self.refresh_color_transform_defaults()
        self.refresh_fps_control_visibility()
        self.output_path_is_manual = False
        self.output_edit.setText(self._auto_output_path(
            input_path,
            self.current_preset(),
            output_transform=self.selected_output_transform(),
            sequence_start=sequence_start,
            sequence_end=sequence_end,
            sequence_start_text=sequence_start_text,
            sequence_end_text=sequence_end_text,
        ))
        preview_path = frames[0] if frames else input_path
        if preview_path.exists():
            self._prepare_preview_source(preview_path, is_sequence=bool(frames))
            self.probe_input(preview_path, show_errors=False)
            self._remember_directory("last_video_input_dir", input_path.parent)
        else:
            self.current_probe_json = None

    def _selected_range_text(self) -> str:
        if not self.current_input_is_sequence:
            return ""
        start = self.current_input_sequence_start_text
        end = self.current_input_sequence_end_text
        count = self.current_input_sequence_frame_count
        if start and end and count:
            return f"{start}-{end}, {count} frames"
        return "Full sequence"

    def _input_dialog_start_dir(self) -> Path:
        text = self.input_edit.text().strip()
        if text:
            path = Path(text).expanduser()
            if path.parent.exists():
                return path.parent
        return self._last_directory("last_video_input_dir", Path.home())

    def _auto_output_path(
        self,
        input_path: Path,
        preset: Preset,
        *,
        output_transform: str | None = None,
        sequence_start: int | None = None,
        sequence_end: int | None = None,
        sequence_start_text: str | None = None,
        sequence_end_text: str | None = None,
    ) -> str:
        output_path = Path(_default_output_path(
            input_path,
            preset,
            output_transform=output_transform,
            sequence_start=sequence_start,
            sequence_end=sequence_end,
            sequence_start_text=sequence_start_text,
            sequence_end_text=sequence_end_text,
        ))
        if self.output_directory_override is not None:
            output_path = self.output_directory_override / output_path.name
        if (output_path.parent == input_path.parent and output_path.suffix.lower() == input_path.suffix.lower()
                and _clean_sequence_stem(output_path.stem) == _clean_sequence_stem(input_path.stem)):
            stem = _clean_sequence_stem(output_path.stem)
            output_path = output_path.with_name(output_path.name.replace(stem, f"{stem}_converted", 1))
        return str(output_path)

    def browse_output(self) -> None:
        current = self.output_edit.text().strip()
        start_path = str(Path(current).expanduser()) if current else ""
        path, _ = QFileDialog.getSaveFileName(self, "Choose output file", start_path)
        if path:
            selected_path = Path(path).expanduser()
            input_text = (self.audio_input_edit.text() if self.audio_only_enabled() else self.input_edit.text()).strip()
            auto_output_name = None
            if input_text:
                auto_output_name = Path(_default_output_path(
                    Path(input_text).expanduser(),
                    self.current_preset(),
                    output_transform=None if self.audio_only_enabled() else self.selected_output_transform(),
                    sequence_start=self.current_input_sequence_start,
                    sequence_end=self.current_input_sequence_end,
                    sequence_start_text=self.current_input_sequence_start_text,
                    sequence_end_text=self.current_input_sequence_end_text,
                )).name
            if auto_output_name and selected_path.name == auto_output_name:
                self.output_directory_override = selected_path.parent
                self.output_path_is_manual = False
                self.output_edit.setText(self._auto_output_path(
                    Path(input_text).expanduser(),
                    self.current_preset(),
                    output_transform=None if self.audio_only_enabled() else self.selected_output_transform(),
                    sequence_start=self.current_input_sequence_start,
                    sequence_end=self.current_input_sequence_end,
                    sequence_start_text=self.current_input_sequence_start_text,
                    sequence_end_text=self.current_input_sequence_end_text,
                ))
            else:
                self.output_directory_override = None
                self.output_edit.setText(path)
                self.output_path_is_manual = True

    def probe_input(self, input_path: Path | None = None, *, show_errors: bool = True) -> None:
        input_path = input_path or Path(self.input_edit.text()).expanduser()
        try:
            self.current_probe_json = probe(input_path)
        except Exception as exc:  # noqa: BLE001 - concise UI message.
            self.current_probe_json = None
            self.current_input_has_audio = False
            self.current_input_unsupported_reason = None
            self.refresh_audio_controls()
            if hasattr(self, "summary_text"):
                self.summary_text.setPlainText(f"Analyze failed:\n{exc}")
            if hasattr(self, "metadata_table"):
                self.metadata_table.setRowCount(0)
            self.progress_label.setText("Analyze failed")
            self.record_error("Analyze failed", str(exc), traceback_text=traceback.format_exc())
            if show_errors:
                QMessageBox.warning(self, "Analyze failed", str(exc))
            return

        self.current_input_unsupported_reason = unsupported_ffmpeg_video_reason(self.current_probe_json, input_path)
        self.current_input_has_audio = _has_audio_stream(self.current_probe_json)
        stream = video_stream(self.current_probe_json)
        average, nominal = parse_rate(stream.get("avg_frame_rate")), parse_rate(stream.get("r_frame_rate"))
        self.source_is_vfr = bool(average and nominal and average != nominal)
        if average or nominal:
            self.source_rate = average or nominal
        self.refresh_fps_from_input_metadata()
        self.refresh_audio_controls()
        self.update_source_raster_size(_video_size_from_probe(self.current_probe_json))
        self.refresh_media_info_summary()
        self.refresh_metadata_table(input_path)
        self._sync_video_timeline_from_probe()
        if self.current_input_unsupported_reason:
            self.disable_unsupported_video_preview()
        self.tabs.setCurrentIndex(0)

    def disable_unsupported_video_preview(self) -> None:
        self.rust_preview.stop()
        if self.player:
            self.player.stop()
            self.player.setSource(QUrl())
            self.player.deleteLater()
            self.player = None
            self.audio_output = None
        if self.video_sink:
            self.video_sink.deleteLater()
            self.video_sink = None
        self._last_video_source_pixmap = QPixmap()
        self.sequence_timer.stop()
        self.position_slider.setEnabled(False)
        self.set_playback_controls_enabled(False)
        self.update_playback_button(False)
        self.preview_placeholder.clear()
        self.preview_placeholder.setText(self.current_input_unsupported_reason or "Unsupported video")
        self.preview_placeholder.show()
        if self.preview_layout.indexOf(self.preview_placeholder) == -1:
            self.preview_layout.addWidget(self.preview_placeholder)

    def refresh_media_info_summary(self) -> None:
        if not hasattr(self, "summary_text") or self.current_probe_json is None:
            return
        self.summary_text.setPlainText(_media_summary(
            self.current_probe_json,
            input_path=Path(self.input_edit.text()).expanduser(),
            fps=self.current_fps,
            output_fps=float(self._requested_output_rate()),
            sequence_frame_count=self.current_input_sequence_frame_count,
            output_resolution=self.selected_output_raster_size(),
            output_codec=self.selected_output_codec_label(),
            output_color_space=self.selected_output_transform_label(),
            warning=self._input_warning(),
        ))

    def _input_warning(self) -> str | None:
        warnings = [self.current_input_unsupported_reason, self.current_input_gap_warning]
        layer, dropped = exr_channel_plan(self.preview_source_path)
        if layer:
            warnings.append(f"EXR has no top-level RGB; layer {layer} is used")
        if dropped:
            warnings.append(f"EXR channels not exported: {', '.join(dropped)}")
        return "; ".join(item for item in warnings if item) or None

    def refresh_metadata_table(self, input_path: Path | None = None) -> None:
        if not hasattr(self, "metadata_table") or self.current_probe_json is None:
            return
        rows = _metadata_rows(
            self.current_probe_json,
            input_path or Path(self.input_edit.text()).expanduser(),
        )
        self.metadata_table.setRowCount(len(rows))
        for row_index, (source, group, key, value) in enumerate(rows):
            key_item = QTableWidgetItem(_metadata_display_key(source, group, key))
            key_item.setData(Qt.ItemDataRole.UserRole, _metadata_full_key(source, group, key))
            self.metadata_table.setItem(row_index, 0, key_item)
            self.metadata_table.setItem(row_index, 1, QTableWidgetItem(value))
        self.metadata_table.resizeColumnsToContents()
        self.filter_metadata_table()

    def filter_metadata_table(self) -> None:
        if not hasattr(self, "metadata_table") or not hasattr(self, "metadata_search_edit"):
            return
        needle = self.metadata_search_edit.text().strip().casefold()
        for row in range(self.metadata_table.rowCount()):
            key_item = self.metadata_table.item(row, 0)
            value_item = self.metadata_table.item(row, 1)
            full_key = key_item.data(Qt.ItemDataRole.UserRole) if key_item else ""
            haystack = " ".join((
                key_item.text() if key_item else "",
                str(full_key or ""),
                value_item.text() if value_item else "",
            )).casefold()
            self.metadata_table.setRowHidden(row, bool(needle and needle not in haystack))

    def _sync_video_timeline_from_probe(self) -> None:
        if self.preview_is_sequence or self.sequence_preview_frames or not self.preview_source_path:
            return
        if not self.use_media or self.current_probe_json is None:
            return
        duration = duration_seconds(self.current_probe_json)
        if duration is None or duration <= 0:
            return
        self.position_slider.setMaximum(round(duration * 1000))
        self.position_slider.setEnabled(True)

    def refresh_output_controls(self) -> None:
        file_type = self.selected_file_type()
        option = OUTPUT_OPTIONS[file_type]
        previous_codec = self.codec_combo.currentData()

        self.codec_combo.blockSignals(True)
        self.codec_combo.clear()
        for codec_key, codec_option in option["codecs"].items():
            self.codec_combo.addItem(codec_option["label"], codec_key)
        default_codec = previous_codec if previous_codec in option["codecs"] else option["default_codec"]
        self.codec_combo.setCurrentIndex(max(self.codec_combo.findData(default_codec), 0))
        self.codec_combo.blockSignals(False)

        self.refresh_profile_controls()
        self.refresh_fps_control_visibility()
        self.refresh_jpg_quality_visibility()
        self.refresh_frame_step_visibility()
        self.refresh_output_path_extension()
        self.refresh_color_transform_defaults()
        self.refresh_scale_controls()
        self.refresh_audio_controls()
        self.refresh_video_copy_audio_controls()
        self.refresh_media_info_summary()

    def refresh_profile_controls(self) -> None:
        file_type = self.selected_file_type()
        codec = self.selected_codec()
        codec_option = OUTPUT_OPTIONS[file_type]["codecs"][codec]
        previous_profile = self.codec_profile_combo.currentData()

        self.codec_profile_combo.blockSignals(True)
        self.codec_profile_combo.clear()
        self.codec_profile_label.setText(codec_option.get("profile_label", "Codec Profile"))
        for profile_key, profile_option in codec_option["profiles"].items():
            self.codec_profile_combo.addItem(profile_option["label"], profile_key)
            if profile_option.get("enabled", True) is False:
                item = self.codec_profile_combo.model().item(self.codec_profile_combo.count() - 1)
                if item:
                    item.setEnabled(False)
        default_profile = previous_profile if previous_profile in codec_option["profiles"] else codec_option["default_profile"]
        self.codec_profile_combo.setCurrentIndex(max(self.codec_profile_combo.findData(default_profile), 0))
        self.codec_profile_combo.blockSignals(False)
        self.refresh_video_copy_audio_controls()
        self.refresh_media_info_summary()

    def refresh_audio_controls(self) -> None:
        if not hasattr(self, "audio_group"):
            return
        mode = self.audio_control_mode()
        has_audio_controls = mode is not None
        self.audio_group.setVisible(has_audio_controls)
        self.audio_group.setEnabled(has_audio_controls)
        self.audio_group.setTitle("Audio Only" if self.audio_only_enabled() else "Audio")
        self.refresh_audio_format_options(mode)
        if has_audio_controls:
            self.refresh_audio_profile_controls()
        else:
            self.audio_profile_label.setVisible(False)
            self.audio_profile_combo.setVisible(False)
        external_audio = mode == "external" and not self.audio_only_enabled()
        self.copy_video_add_audio_check.setVisible(external_audio and self.selected_file_type() == "mp4")
        self.copy_video_add_audio_check.setEnabled(external_audio and self.selected_file_type() == "mp4")
        if not external_audio or self.selected_file_type() != "mp4":
            self.copy_video_add_audio_check.blockSignals(True)
            self.copy_video_add_audio_check.setChecked(False)
            self.copy_video_add_audio_check.blockSignals(False)
        self.refresh_video_copy_audio_controls()

    def refresh_audio_format_options(self, mode: str | None = None) -> None:
        if not hasattr(self, "audio_format_combo"):
            return
        mode = mode if mode is not None else self.audio_control_mode()
        previous_format = self.audio_format_combo.currentData()
        formats: list[tuple[str, str]] = []
        copy_allowed = not (set(audio_codecs(self.current_probe_json))
                            & AUDIO_COPY_UNSUPPORTED.get(self.selected_file_type(), set()))
        if mode == "source":
            if copy_allowed:
                formats.append(("Copy Source Audio", "copy"))
            formats.append(("No Audio", "none"))
        if mode in {"external", "source"}:
            formats.extend((OUTPUT_OPTIONS[file_type]["label"], file_type) for file_type in ("aac", "mp3", "wav"))

        current_values = [self.audio_format_combo.itemData(index) for index in range(self.audio_format_combo.count())]
        new_values = [value for _label, value in formats]
        if current_values == new_values:
            return

        self.audio_format_combo.blockSignals(True)
        self.audio_format_combo.clear()
        for label, value in formats:
            self.audio_format_combo.addItem(label, value)
        if self._audio_copy_replaced and "copy" in new_values:
            default_format = "copy"
        elif previous_format in new_values:
            default_format = str(previous_format)
        else:
            default_format = "copy" if mode == "source" and copy_allowed else "aac"
        self._audio_copy_replaced = mode == "source" and not copy_allowed and (
            self._audio_copy_replaced or previous_format not in new_values)
        self.audio_format_combo.setCurrentIndex(max(self.audio_format_combo.findData(default_format), 0))
        self.audio_format_combo.blockSignals(False)

    def refresh_audio_profile_controls(self) -> None:
        if not hasattr(self, "audio_profile_combo"):
            return
        file_type = self.selected_external_audio_format()
        if file_type in {"copy", "none"}:
            self.audio_profile_label.setVisible(False)
            self.audio_profile_combo.setVisible(False)
            self.audio_profile_combo.clear()
            self.refresh_media_info_summary()
            return
        self.audio_profile_label.setVisible(True)
        self.audio_profile_combo.setVisible(True)
        option = OUTPUT_OPTIONS[file_type]
        codec_key = option["default_codec"]
        codec_option = option["codecs"][codec_key]
        previous_profile = self.audio_profile_combo.currentData()
        limit_rate = file_type == "mp3" and self.selected_file_type() == "mp4" and not self.audio_only_enabled()

        self.audio_profile_combo.blockSignals(True)
        self.audio_profile_combo.clear()
        self.audio_profile_label.setText(codec_option.get("profile_label", "Audio Profile"))
        for profile_key, profile_option in codec_option["profiles"].items():
            if limit_rate and profile_option["sample_rate"] < MP4_MIN_MP3_SAMPLE_RATE:
                continue  # MP4 cannot store MPEG-2.5 audio.
            self.audio_profile_combo.addItem(profile_option["label"], profile_key)
        default_profile = previous_profile if previous_profile in codec_option["profiles"] else codec_option["default_profile"]
        self.audio_profile_combo.setCurrentIndex(max(self.audio_profile_combo.findData(default_profile), 0))
        self.audio_profile_combo.blockSignals(False)
        self.refresh_media_info_summary()

    def refresh_video_copy_audio_controls(self) -> None:
        if not hasattr(self, "copy_video_add_audio_check"):
            return
        mux_mode = self.video_copy_audio_mux_enabled()
        audio_only = self.audio_only_enabled()
        self.file_type_combo.setEnabled(not audio_only)
        self.file_type_combo.setToolTip("Choose the output format in Audio Only below." if audio_only else "")
        for widget in (
            self.codec_combo,
            self.codec_profile_combo,
            self.input_transform_combo,
            self.output_transform_combo,
            self.preview_pixel_aspect_combo,
            self.anamorph_output_combo,
            self.jpg_quality_slider,
        ):
            widget.setEnabled(not mux_mode and not audio_only)
        self.jpg_quality_label.setEnabled(not mux_mode)
        self.jpg_quality_value_label.setEnabled(not mux_mode)
        self.refresh_fps_control_visibility()
        self.refresh_pixel_aspect_controls()
        self.refresh_scale_controls()
        self.refresh_media_info_summary()

    def selected_monitor(self) -> str:
        return str(self.monitor_combo.currentData() or "srgb")

    def current_player_preset(self) -> Preset:
        return display_preset(self.selected_input_transform(), self.selected_monitor(),
                              self.active_ocio_config_path(), self.color_workflow != COLOR_WORKFLOW_NONE)

    def handle_monitor_changed(self) -> None:
        self.settings.setValue("player/monitor", self.selected_monitor())
        self.refresh_preview_display_transform()

    def handle_output_transform_changed(self) -> None:
        self.refresh_output_path_extension()
        self.refresh_media_info_summary()

    def handle_output_color_tags_changed(self) -> None:
        self.refresh_media_info_summary()

    def refresh_output_path_extension(self) -> None:
        if not hasattr(self, "output_edit"):
            return
        if self.audio_only_enabled():
            if not self.output_path_is_manual or not self.output_edit.text().strip():
                self.output_edit.setText(self._auto_output_path(
                    Path(self.audio_input_edit.text().strip()).expanduser(), self.current_preset(),
                ))
            return
        if not self.input_edit.text().strip():
            return
        current_output = self.output_edit.text().strip()
        if not current_output:
            self.output_path_is_manual = False
            self.output_edit.setText(self._auto_output_path(
                Path(self.input_edit.text()),
                self.current_preset(),
                output_transform=self.selected_output_transform(),
                sequence_start=self.current_input_sequence_start,
                sequence_end=self.current_input_sequence_end,
                sequence_start_text=self.current_input_sequence_start_text,
                sequence_end_text=self.current_input_sequence_end_text,
            ))
            return
        if self.output_path_is_manual:
            return
        self.output_edit.setText(self._auto_output_path(
            Path(self.input_edit.text()).expanduser(),
            self.current_preset(),
            output_transform=self.selected_output_transform(),
        ))

    def selected_file_type(self) -> str:
        return str(self.file_type_combo.currentData())

    def selected_codec(self) -> str:
        return str(self.codec_combo.currentData())

    def selected_profile(self) -> str:
        return str(self.codec_profile_combo.currentData())

    def external_audio_enabled(self) -> bool:
        return bool(hasattr(self, "audio_input_edit") and self.audio_input_edit.text().strip())

    def audio_only_enabled(self) -> bool:
        return not self.input_edit.text().strip() and self.external_audio_enabled()

    def input_is_video_file(self) -> bool:
        input_text = self.input_edit.text().strip()
        if not input_text or self.input_is_sequence():
            return False
        return Path(input_text).expanduser().suffix.lower() in VIDEO_INPUT_EXTENSIONS

    def source_audio_controls_enabled(self) -> bool:
        return (
            not self.external_audio_enabled()
            and self.selected_file_type() in VIDEO_OUTPUT_FILE_TYPES
            and self.input_is_video_file()
            and self.current_input_has_audio
        )

    def audio_control_mode(self) -> str | None:
        if self.external_audio_enabled():
            return "external"
        if self.source_audio_controls_enabled():
            return "source"
        return None

    def selected_external_audio_format(self) -> str:
        return str(self.audio_format_combo.currentData() or "aac")

    def selected_external_audio_profile(self) -> str:
        return str(self.audio_profile_combo.currentData())

    def video_copy_audio_mux_enabled(self) -> bool:
        return (
            hasattr(self, "copy_video_add_audio_check")
            and self.selected_file_type() == "mp4"
            and self.external_audio_enabled()
            and not self.audio_only_enabled()
            and self.copy_video_add_audio_check.isChecked()
        )

    def selected_external_audio_settings(self) -> dict:
        file_type = self.selected_external_audio_format()
        return self.selected_audio_settings(file_type, self.selected_external_audio_profile(), shortest=True)

    def selected_embedded_audio_settings(self) -> dict:
        file_type = self.selected_external_audio_format()
        if file_type == "none":
            return {"enabled": False}
        if file_type == "copy":
            audio = {"enabled": True, "codec": "copy"}
        else:
            audio = self.selected_audio_settings(file_type, self.selected_external_audio_profile(), shortest=False)
        audio["tracks"] = usable_audio_tracks(self.current_probe_json)
        return audio

    def selected_audio_settings(self, file_type: str, profile_key: str, *, shortest: bool) -> dict:
        option = OUTPUT_OPTIONS[file_type]
        codec_key = option["default_codec"]
        codec_option = option["codecs"][codec_key]
        profile_key = profile_key or codec_option["default_profile"]
        profile_option = codec_option["profiles"].get(profile_key) or codec_option["profiles"][codec_option["default_profile"]]
        audio = deepcopy(get_preset(codec_option["preset"]).audio)
        if "audio_codec" in profile_option:
            audio["codec"] = profile_option["audio_codec"]
        if "sample_rate" in profile_option:
            audio["sample_rate"] = profile_option["sample_rate"]
        if "bitrate" in profile_option:
            audio["bitrate"] = profile_option["bitrate"]
        audio["shortest"] = shortest
        return audio

    def selected_input_transform(self) -> str:
        if self.color_workflow == COLOR_WORKFLOW_NONE:
            return "none"
        return str(self.input_transform_combo.currentData() or "none")

    def selected_output_transform(self) -> str:
        if self.color_workflow == COLOR_WORKFLOW_NONE:
            return "none"
        return str(self.output_transform_combo.currentData() or "none")

    def selected_output_transform_label(self) -> str:
        return self.output_transform_combo.currentText() or self.selected_output_transform()

    def selected_output_color_tags(self) -> str:
        return str(self.output_color_tags_combo.currentData() or "auto")

    def selected_output_codec_label(self) -> str:
        codec = self.codec_combo.currentText()
        profile = self.codec_profile_combo.currentText()
        if codec and profile:
            return f"{codec} / {profile}"
        return codec or profile or "unknown"

    def refresh_color_transform_options(self) -> None:
        previous_input = self.input_transform_combo.currentData()
        previous_output = self.output_transform_combo.currentData()

        self.input_transform_combo.blockSignals(True)
        self.output_transform_combo.blockSignals(True)
        self.input_transform_combo.clear()
        self.output_transform_combo.clear()

        if self.color_workflow == COLOR_WORKFLOW_NONE:
            pass
        elif self.ocio_workflow_is_active():
            for color_space in self.ocio_color_spaces:
                value = f"ocio:{color_space}"
                self.input_transform_combo.addItem(color_space, value)
                self.output_transform_combo.addItem(color_space, value)
        else:
            for label, value in COLOR_TRANSFORM_OPTIONS:
                self.input_transform_combo.addItem(label, value)
                self.output_transform_combo.addItem(label, value)

        if previous_input:
            self._set_combo_data(self.input_transform_combo, str(previous_input))
        if previous_output:
            self._set_combo_data(self.output_transform_combo, str(previous_output))

        self.input_transform_combo.blockSignals(False)
        self.output_transform_combo.blockSignals(False)

    def refresh_color_transform_visibility(self) -> None:
        visible = self.color_workflow != COLOR_WORKFLOW_NONE
        self.monitor_combo.setEnabled(visible)
        self.monitor_combo.setToolTip("Player display only; export is independent." if visible else
                                      "Enable Color Management in Preferences to use a monitor transform.")
        for widget in (
            self.input_transform_label,
            self.input_transform_combo,
            self.output_transform_label,
            self.output_transform_combo,
            self.output_color_tags_label,
            self.output_color_tags_combo,
        ):
            widget.setVisible(visible)

    def refresh_color_transform_defaults(self) -> None:
        if self.color_workflow == COLOR_WORKFLOW_NONE:
            return
        if self.ocio_workflow_is_active():
            input_path = Path(self.input_edit.text()).expanduser() if self.input_edit.text().strip() else None
            input_default = self._default_ocio_input_color_space(input_path)
            output_default = self._default_ocio_output_color_space(self.selected_file_type())
            self._set_combo_data(self.input_transform_combo, input_default)
            self._set_combo_data(self.output_transform_combo, output_default)
            return
        input_path = Path(self.input_edit.text()).expanduser() if self.input_edit.text().strip() else None
        input_default = _default_input_color_space(input_path)
        output_default = OUTPUT_COLOR_DEFAULT_BY_FILE_TYPE.get(self.selected_file_type(), "none")
        self._set_combo_data(self.input_transform_combo, input_default)
        self._set_combo_data(self.output_transform_combo, output_default)

    def _default_ocio_input_color_space(self, input_path: Path | None) -> str:
        if self.color_workflow == COLOR_WORKFLOW_BUILTIN_OCIO:
            config = _builtin_ocio_config(self.builtin_ocio_config)
            name = config.default_input_by_extension.get(input_path.suffix.lower() if input_path else "", "sRGB")
            return f"ocio:{name}"
        current = self.input_transform_combo.currentData()
        return str(current) if current else f"ocio:{self.ocio_color_spaces[0]}"

    def _default_ocio_output_color_space(self, file_type: str) -> str:
        if self.color_workflow == COLOR_WORKFLOW_BUILTIN_OCIO:
            config = _builtin_ocio_config(self.builtin_ocio_config)
            name = config.default_output_by_file_type.get(file_type, "sRGB")
            return f"ocio:{name}"
        current = self.output_transform_combo.currentData()
        return str(current) if current else f"ocio:{self.ocio_color_spaces[0]}"

    def _set_combo_data(self, combo: QComboBox, value: str) -> None:
        index = combo.findData(value)
        if index >= 0:
            combo.setCurrentIndex(index)

    def current_preset(self) -> Preset:
        if self.audio_only_enabled():
            file_type = self.selected_external_audio_format()
            option = OUTPUT_OPTIONS[file_type]
            codec_option = option["codecs"][option["default_codec"]]
            preset = get_preset(codec_option["preset"])
            return Preset(
                id=preset.id, name=preset.name, group=preset.group,
                output=deepcopy(preset.output), video={"enabled": False},
                audio=self.selected_audio_settings(
                    file_type, self.selected_external_audio_profile(), shortest=False,
                ),
                filters={},
            )
        file_type = self.selected_file_type()
        codec = self.selected_codec()
        profile = self.selected_profile()
        codec_option = OUTPUT_OPTIONS[file_type]["codecs"][codec]
        profile_option = codec_option["profiles"][profile]
        preset = deepcopy(get_preset(codec_option["preset"]))

        video = deepcopy(preset.video)
        audio = deepcopy(preset.audio)
        filters = deepcopy(preset.filters)
        output = deepcopy(preset.output)

        output["extension"] = OUTPUT_OPTIONS[file_type]["extension"]

        if "video" in codec_option:
            video.update(deepcopy(codec_option["video"]))
        if "profile" in profile_option:
            if profile_option["profile"] is None:
                video.pop("profile", None)
            else:
                video["profile"] = profile_option["profile"]
        if "pix_fmt" in profile_option:
            video["pix_fmt"] = profile_option["pix_fmt"]
        if "compression" in profile_option:
            video["compression"] = profile_option["compression"]
        if "quality" in profile_option:
            video["quality"] = profile_option["quality"]
        if "encoder_options" in profile_option:
            video["encoder_options"] = deepcopy(profile_option["encoder_options"])
        if profile_option.get("gif_palette"):
            video["palette"] = True
            video["palettegen"] = deepcopy(profile_option.get("palettegen", {}))
            video["paletteuse"] = deepcopy(profile_option.get("paletteuse", {}))
        if file_type == "jpg":
            video["quality"] = _jpeg_quality_percent_to_qscale(self.jpg_quality_slider.value())
        if "audio_codec" in profile_option:
            audio["codec"] = profile_option["audio_codec"]
        if "sample_rate" in profile_option:
            audio["sample_rate"] = profile_option["sample_rate"]
        if "bitrate" in profile_option:
            audio["bitrate"] = profile_option["bitrate"]

        external_audio = self.external_audio_enabled()
        source_audio = self.source_audio_controls_enabled()
        mux_without_video_encode = self.video_copy_audio_mux_enabled()
        if external_audio:
            audio = self.selected_external_audio_settings()
        elif source_audio:
            audio = self.selected_embedded_audio_settings()
        elif file_type in VIDEO_OUTPUT_FILE_TYPES and self.input_is_video_file():
            audio = {"enabled": False}
        if mux_without_video_encode:
            video = {"enabled": True, "codec": "copy"}
            filters = {
                "scale": "keep",
                "fps": "source",
                "force_even_dimensions": False,
                "copy_video_with_external_audio": True,
            }
            return Preset(
                id=f"{file_type}_copy_video_add_audio_{self.selected_external_audio_format()}",
                name=f"{OUTPUT_OPTIONS[file_type]['label']} / Copy Video + {self.audio_format_combo.currentText()} Audio",
                group=preset.group,
                output=output,
                video=video,
                audio=audio,
                filters=filters,
            )

        selected_input_transform = self.selected_input_transform()
        selected_output_transform = self.selected_output_transform()
        if self.color_workflow == COLOR_WORKFLOW_NONE:
            for key in ("color_primaries", "color_trc", "colorspace", "color_range"):
                video.pop(key, None)
        video.update(_output_color_metadata(self.selected_output_color_tags(), selected_output_transform, file_type))
        filters["input_color_space"] = _command_color_space_value(selected_input_transform)
        filters["output_color_space"] = _command_color_space_value(selected_output_transform)
        filters["output_color_tags"] = self.selected_output_color_tags()
        ocio_input_color_space = _ocio_color_space_name(selected_input_transform)
        ocio_output_color_space = _ocio_color_space_name(selected_output_transform)
        if ocio_input_color_space:
            filters["ocio_input_color_space"] = ocio_input_color_space
        if ocio_output_color_space:
            filters["ocio_output_color_space"] = ocio_output_color_space
        if (ocio_input_color_space and ocio_output_color_space
                and ocio_input_color_space != ocio_output_color_space):
            try:
                filters["color_steps"] = ocio_steps(
                    self.active_ocio_config_path(), ocio_input_color_space, ocio_output_color_space)
            except Exception as exc:  # noqa: BLE001 - OCIO raises its own exception types.
                filters["ocio_lut_error"] = f"OCIO {ocio_input_color_space} → {ocio_output_color_space} failed: {exc}"
        filters["source_is_rgb"] = source_is_rgb(self.current_probe_json)
        if self.should_show_fps_control():
            filters["fps"] = self._output_fps_filter()
        preview_path = self._current_preview_frame_path()
        filters["pixel_aspect_is_manual"] = self.selected_preview_pixel_aspect_mode() == PIXEL_ASPECT_MANUAL
        filters["output_pixel_aspect"] = self.selected_pixel_aspect_for_path(preview_path)
        if (not filters["pixel_aspect_is_manual"] and self.selected_anamorph_output_mode() == ANAMORPH_OUTPUT_PRESERVE
                and not (preview_path and preview_path.suffix.lower() == ".exr")):
            filters["output_pixel_aspect"] = 1.0  # FFmpeg already carries the exact source ratio.
        filters["anamorph_output"] = self.selected_anamorph_output_mode()
        filters["preserve_pixel_aspect"] = self.selected_anamorph_output_mode() == ANAMORPH_OUTPUT_PRESERVE
        target_size = self.selected_output_raster_size()
        base_size = self.base_output_raster_size()
        if target_size and base_size and target_size != base_size:
            filters["scale"] = {
                "mode": "dimensions",
                "width": target_size.width(),
                "height": target_size.height(),
            }

        return Preset(
            id=f"{file_type}_{codec}_{profile}",
            name=f"{OUTPUT_OPTIONS[file_type]['label']} / {codec_option['label']} / {profile_option['label']}",
            group=preset.group,
            output=output,
            video=video,
            audio=audio,
            filters=filters,
        )

    def _requested_output_rate(self) -> Fraction:
        if self.should_show_fps_control() and self.fps_value_is_manual and not self.input_is_sequence():
            return parse_rate(self.fps_edit.text()) or self.source_rate
        return self.current_rate

    def _output_fps_filter(self) -> str:
        """Resample only when the rate really changes; VFR sources become constant."""
        if self.input_is_sequence():
            return "source"  # The rate is already applied while reading the frames.
        rate = self._requested_output_rate()
        return rate_text(rate) if rate != self.source_rate or self.source_is_vfr else "source"

    def should_show_fps_control(self) -> bool:
        file_type = self.selected_file_type()
        output_is_sequence = bool(OUTPUT_OPTIONS[file_type].get("sequence"))
        return file_type in FPS_OUTPUT_FILE_TYPES and not output_is_sequence

    def refresh_fps_from_input_metadata(self) -> None:
        if not hasattr(self, "fps_edit"):
            return
        if self.fps_value_is_manual:
            return
        value = 24.0 if self.input_is_sequence() else float(self.source_rate)
        text = _format_summary_fps(value, None)
        self.fps_edit.blockSignals(True)
        self.fps_edit.setText(text)
        self.fps_edit.blockSignals(False)

    def input_is_sequence(self) -> bool:
        if self.current_input_is_sequence:
            return True
        input_text = self.input_edit.text().strip()
        if not input_text:
            return False
        return sequence_start_number(Path(input_text).expanduser()) is not None

    def refresh_fps_control_visibility(self) -> None:
        self.refresh_fps_from_input_metadata()
        show_fps = self.should_show_fps_control()
        self.fps_label.setVisible(show_fps)
        self.fps_edit.setVisible(show_fps)
        enabled = show_fps and not self.video_copy_audio_mux_enabled()
        self.fps_label.setEnabled(enabled)
        self.fps_edit.setEnabled(enabled)

    def refresh_jpg_quality_visibility(self) -> None:
        show_quality = self.selected_file_type() == "jpg"
        self.jpg_quality_label.setVisible(show_quality)
        self.jpg_quality_slider.setVisible(show_quality)
        self.jpg_quality_value_label.setVisible(show_quality)
        enabled = show_quality and not self.video_copy_audio_mux_enabled()
        self.jpg_quality_label.setEnabled(enabled)
        self.jpg_quality_slider.setEnabled(enabled)
        self.jpg_quality_value_label.setEnabled(enabled)

    def frame_step_is_available(self) -> bool:
        return self.input_is_video_file() and bool(OUTPUT_OPTIONS[self.selected_file_type()].get("sequence"))

    def refresh_frame_step_visibility(self) -> None:
        if not hasattr(self, "frame_step_spin"):
            return
        visible = self.frame_step_is_available()
        self.frame_step_label.setVisible(visible)
        self.frame_step_spin.setVisible(visible)
        self.frame_step_spin.setEnabled(visible)

    def refresh_scale_controls(self) -> None:
        if not hasattr(self, "scale_slider"):
            return
        base_size = self.base_output_raster_size()
        enabled = base_size is not None and not self.video_copy_audio_mux_enabled()
        for widget in (self.scale_slider, self.output_width_spin, self.output_height_spin):
            widget.setEnabled(enabled)
        if not enabled:
            self.scale_label.setText("1.000")
            return
        self._set_output_size_from_scale(self.scale_slider.value() / 1000)

    def handle_scale_slider_changed(self, value: int) -> None:
        if self._updating_scale_controls:
            return
        self._set_output_size_from_scale(value / 1000)

    def handle_output_width_changed(self, value: int) -> None:
        if self._updating_scale_controls:
            return
        base_size = self.base_output_raster_size()
        if not base_size:
            return
        multiple = self.output_dimension_multiple()
        width = _rounded_output_dimension(value, multiple)
        scale = width / base_size.width()
        height = _rounded_output_dimension(width * base_size.height() / base_size.width(), multiple)
        self._set_scale_controls(width, height, scale)

    def handle_output_height_changed(self, value: int) -> None:
        if self._updating_scale_controls:
            return
        base_size = self.base_output_raster_size()
        if not base_size:
            return
        multiple = self.output_dimension_multiple()
        height = _rounded_output_dimension(value, multiple)
        scale = height / base_size.height()
        width = _rounded_output_dimension(height * base_size.width() / base_size.height(), multiple)
        self._set_scale_controls(width, height, scale)

    def _set_output_size_from_scale(self, scale: float) -> None:
        base_size = self.base_output_raster_size()
        if not base_size:
            return
        multiple = self.output_dimension_multiple()
        width = _rounded_output_dimension(base_size.width() * scale, multiple)
        height = _rounded_output_dimension(base_size.height() * scale, multiple)
        self._set_scale_controls(width, height, scale)

    def _set_scale_controls(self, width: int, height: int, scale: float) -> None:
        self._updating_scale_controls = True
        try:
            self.output_width_spin.setValue(width)
            self.output_height_spin.setValue(height)
            slider_value = max(self.scale_slider.minimum(), min(self.scale_slider.maximum(), round(scale * 1000)))
            self.scale_slider.setValue(slider_value)
            self.scale_label.setText(f"{slider_value / 1000:.3f}")
        finally:
            self._updating_scale_controls = False
        self.refresh_media_info_summary()

    def selected_output_raster_size(self) -> QSize | None:
        if not self.base_output_raster_size():
            return None
        return QSize(self.output_width_spin.value(), self.output_height_spin.value())

    def base_output_raster_size(self) -> QSize | None:
        source_size = self._source_raster_size_for_output()
        if not source_size:
            return None
        width = source_size.width()
        height = source_size.height()
        if width <= 0 or height <= 0:
            return None
        if self.selected_anamorph_output_mode() == ANAMORPH_OUTPUT_BAKE:
            pixel_aspect = self.selected_pixel_aspect_for_path(self._current_preview_frame_path())
            width = _rounded_output_dimension(width * pixel_aspect, 1)
        return QSize(width, height)

    def _source_raster_size_for_output(self) -> QSize | None:
        probed_size = _video_size_from_probe(self.current_probe_json) if self.current_probe_json else None
        if probed_size and probed_size.width() > 0 and probed_size.height() > 0:
            return probed_size
        if self.current_source_raster_size and self.current_source_raster_size.width() > 0 and self.current_source_raster_size.height() > 0:
            return QSize(self.current_source_raster_size)
        return None

    def output_dimension_multiple(self) -> int:
        return 2 if self.selected_file_type() == "mp4" else 1

    def update_source_raster_size(self, size: QSize | None) -> None:
        if size is None or size.width() <= 0 or size.height() <= 0:
            return
        if self.current_source_raster_size == size:
            return
        self.current_source_raster_size = QSize(size)
        self.refresh_scale_controls()

    def refresh_pixel_aspect_controls(self) -> None:
        controls_enabled = not self.video_copy_audio_mux_enabled()
        manual = controls_enabled and self.selected_preview_pixel_aspect_mode() == PIXEL_ASPECT_MANUAL
        self.preview_pixel_aspect_combo.setEnabled(controls_enabled)
        self.anamorph_output_combo.setEnabled(controls_enabled)
        self.manual_pixel_aspect_edit.setEnabled(manual)
        if not manual:
            self._set_pixel_aspect_edit_value(self.selected_pixel_aspect_for_path(self._current_preview_frame_path()))
        self.refresh_preview_display_transform()
        self.refresh_scale_controls()

    def handle_manual_pixel_aspect_changed(self) -> None:
        self.refresh_preview_display_transform()
        self.refresh_scale_controls()

    def selected_preview_pixel_aspect_mode(self) -> str:
        return str(self.preview_pixel_aspect_combo.currentData())

    def selected_anamorph_output_mode(self) -> str:
        return str(self.anamorph_output_combo.currentData())

    def selected_pixel_aspect_for_path(self, path: Path | None) -> float:
        if self.selected_preview_pixel_aspect_mode() == PIXEL_ASPECT_MANUAL:
            return _normalized_pixel_aspect(_parse_positive_float(self.manual_pixel_aspect_edit.text()) or 1.0)
        if path is not None and path.suffix.lower() == ".exr":
            return _pixel_aspect_for_path(path)
        return _normalized_pixel_aspect(sample_aspect_ratio(self.current_probe_json))

    def _sync_auto_pixel_aspect_edit(self, path: Path | None) -> None:
        if self.selected_preview_pixel_aspect_mode() == PIXEL_ASPECT_AUTO:
            self._set_pixel_aspect_edit_value(self.selected_pixel_aspect_for_path(path))

    def _set_pixel_aspect_edit_value(self, value: float) -> None:
        self.manual_pixel_aspect_edit.blockSignals(True)
        self.manual_pixel_aspect_edit.setText(_format_pixel_aspect(value))
        self.manual_pixel_aspect_edit.blockSignals(False)

    def _current_preview_frame_path(self) -> Path | None:
        if self.sequence_preview_frames:
            return self.sequence_preview_frames[max(0, min(self.sequence_frame_index, len(self.sequence_preview_frames) - 1))]
        return self.preview_source_path

    def build_job(self) -> ConvertJob:
        audio_only = self.audio_only_enabled()
        input_text = (self.audio_input_edit.text() if audio_only else self.input_edit.text()).strip()
        output_text = self.output_edit.text().strip()
        if not input_text:
            raise ValueError("Video or audio input is required")
        if not output_text:
            raise ValueError("Output path is required")
        if not audio_only and self.should_show_fps_control():
            fps_text = self.fps_edit.text().strip()
            if fps_text and parse_rate(fps_text) is None:
                raise ValueError("FPS must be a positive number such as 24, 23.976 or 24000/1001")
        input_path = Path(input_text).expanduser()
        output_path = Path(output_text).expanduser()
        preset = self.current_preset()
        if preset.filters.get("ocio_lut_error"):
            raise ValueError(str(preset.filters["ocio_lut_error"]))
        in_ms, out_ms = self._range_ms_for_job()
        frame_step = self.frame_step_spin.value() if not audio_only and self.frame_step_is_available() else None
        start_frame = _ms_to_frame(in_ms or 0, self.current_fps)
        end_frame = _ms_to_frame(out_ms, self.current_fps) if out_ms is not None else None
        job = ConvertJob(
            input=input_path,
            output=output_path,
            preset=preset,
            audio_input=Path(self.audio_input_edit.text()).expanduser() if self.external_audio_enabled() and not audio_only else None,
            in_point=self._source_time(in_ms, audio_only, early_us=1000),
            out_point=self._source_time(out_ms, audio_only, early_us=3000),
            exr_layer=None if audio_only else exr_channel_plan(self._current_preview_frame_path())[0],
            timecode=None if audio_only else self._job_timecode(preset, start_frame),
            frame_step=frame_step,
            source_frame_start=start_frame if frame_step is not None else 0,
            source_frame_end=end_frame if frame_step is not None else None,
            overwrite=self.overwrite_check.isChecked(),
        )
        if not audio_only and self.input_is_sequence():
            job = replace(job, **self._sequence_job_fields(input_path, preset, start_frame, end_frame))
        ensure_sources_are_safe(job)
        return job

    def _selected_sequence_frames(self, input_path: Path) -> list[Path]:
        start, end = self.current_input_sequence_start, self.current_input_sequence_end
        if start is None or end is None:
            return contiguous_sequence_frames(input_path)
        return [frame for frame in sequence_frames(input_path)
                if start <= (_frame_number_from_path(frame) or 0) <= end]

    def _sequence_job_fields(self, input_path: Path, preset: Preset, start_frame: int, end_frame: int | None) -> dict:
        frames = self._selected_sequence_frames(input_path)
        if not frames:
            raise ValueError(f"No frames found: {input_path}")
        count = min(len(frames), end_frame if end_frame is not None else len(frames)) - start_frame
        if count <= 0:
            raise ValueError("In/Out lie outside the selected sequence")
        first = (_frame_number_from_path(frames[0]) or 0) + start_frame
        return {
            "input_start_number": first,
            "output_start_number": first if preset.output.get("requires_pattern") else None,
            "input_frame_rate": rate_text(self.current_rate),
            "input_frame_count": count,
        }

    def _range_ms_for_job(self) -> tuple[int | None, int | None]:
        values = []
        for name, edit in (("In", self.in_edit), ("Out", self.out_edit)):
            text = edit.text().strip()
            value = self._edit_value_to_ms(text)
            if text and value is None:
                expected = "a frame number" if self._time_mode() == "frames" else "a time such as 00:00:10.000"
                raise ValueError(f"{name} point must be {expected}")
            values.append(value or None)
        in_ms, out_ms = values
        if in_ms is not None and out_ms is not None and out_ms <= in_ms:
            raise ValueError("Out point must be greater than In point")
        return in_ms, out_ms

    def _source_time(self, value_ms: int | None, audio_only: bool, early_us: int) -> str | None:
        """Use the exact frame time; milliseconds cannot address 29.97 fps frames.

        Containers such as Matroska round timestamps to 1 ms and FFmpeg counts the
        duration from the first kept frame, so video points are moved slightly early.
        """
        if value_ms is None:
            return None
        if audio_only:
            return _ms_to_time(value_ms)
        rate = self.current_rate
        micros = _ms_to_frame(value_ms, float(rate)) * 1_000_000 * rate.denominator // rate.numerator
        if abs(micros - value_ms * 1000) > 1000:
            micros = value_ms * 1000  # A typed time or a variable-rate frame off the regular grid.
        if not self.input_is_sequence():
            micros = max(0, micros - min(early_us, early_us * 100 * rate.denominator // rate.numerator))
        if micros % 1000 == 0:
            return _ms_to_time(micros // 1000)
        return f"{_ms_to_time(micros // 1_000_000 * 1000)[:8]}.{micros % 1_000_000:06d}"

    def _job_timecode(self, preset: Preset, start_frame: int) -> str | None:
        timecode = source_timecode(self.current_probe_json)
        if not timecode or preset.output.get("container") not in VIDEO_OUTPUT_FILE_TYPES or self.input_is_sequence():
            return None
        output_rate = parse_rate(preset.filters.get("fps")) or self.source_rate
        if not start_frame and output_rate == self.source_rate:
            return None
        return offset_timecode(timecode, start_frame, self.source_rate, output_rate)

    def copy_command(self) -> None:
        try:
            command = build_ffmpeg_args(self.build_job())
        except Exception as exc:  # noqa: BLE001
            self.record_error("Copy failed", str(exc), traceback_text=traceback.format_exc())
            QMessageBox.warning(self, "Copy failed", str(exc))
            return
        QApplication.clipboard().setText(format_command(command))
        self.progress_label.setText("Command copied")

    def create_queue_snapshot(self) -> QueueJobSnapshot:
        job = self.build_job()
        command = build_ffmpeg_args(job)
        return QueueJobSnapshot(
            job=job,
            command=command,
            details=self.queue_job_details(job, command),
        )

    def add_to_queue(self) -> None:
        try:
            snapshot = self.create_queue_snapshot()
        except Exception as exc:  # noqa: BLE001
            self.record_error("Add to Queue failed", str(exc), traceback_text=traceback.format_exc())
            QMessageBox.warning(self, "Add to Queue failed", str(exc))
            return
        row = self._append_queue_snapshot(snapshot)
        self.queue_table.selectRow(row)
        self.tabs.setCurrentIndex(2)
        self.progress_label.setText("Added to Queue")

    def _append_queue_snapshot(self, snapshot: QueueJobSnapshot, status: str = "Queued") -> int:
        row = self.queue_table.rowCount()
        self.queue_jobs.append(snapshot)
        self._updating_queue_table = True
        try:
            self.queue_table.insertRow(row)

            active_item = QTableWidgetItem()
            active_item.setFlags(
                Qt.ItemFlag.ItemIsUserCheckable
                | Qt.ItemFlag.ItemIsEnabled
                | Qt.ItemFlag.ItemIsSelectable
            )
            active_item.setCheckState(Qt.CheckState.Checked)
            self.queue_table.setItem(row, QUEUE_COL_ACTIVE, active_item)

            values = {
                QUEUE_COL_INPUT: str(snapshot.job.input),
                QUEUE_COL_OUTPUT: str(snapshot.job.output),
                QUEUE_COL_PRESET: snapshot.job.preset.id,
                QUEUE_COL_STATUS: status,
                QUEUE_COL_PROGRESS: "0%",
                QUEUE_COL_ACTIONS: "",
            }
            for column, value in values.items():
                self.queue_table.setItem(row, column, self._queue_table_item(value, editable=column == QUEUE_COL_OUTPUT))
            self.queue_table.resizeColumnsToContents()
        finally:
            self._updating_queue_table = False
        return row

    def _queue_table_item(self, value: str, editable: bool = False) -> QTableWidgetItem:
        item = QTableWidgetItem(value)
        if editable:
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsEditable)
        else:
            item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
        return item

    def queue_job_details(self, job: ConvertJob, command: list[str]) -> str:
        filters = job.preset.filters
        video = job.preset.video
        audio = job.preset.audio
        output_size = "source"
        scale = filters.get("scale")
        if isinstance(scale, dict) and scale.get("mode") == "dimensions":
            output_size = f"{scale.get('width')} x {scale.get('height')} px"
        source_frame_range = "-"
        if job.frame_step is not None:
            end = str(job.source_frame_end) if job.source_frame_end is not None else "end"
            source_frame_range = f"{job.source_frame_start + 1}-{end}"
        return "\n".join([
            f"Input: {job.input}",
            f"Audio Input: {job.audio_input if job.audio_input else '-'}",
            f"Output: {job.output}",
            f"Preset: {job.preset.name} ({job.preset.id})",
            f"Container: {job.preset.output.get('container', 'unknown')}",
            f"Video Codec: {video.get('codec', 'disabled') if video.get('enabled', True) else 'disabled'}",
            f"Audio Codec: {audio.get('codec', 'disabled') if audio.get('enabled', True) else 'disabled'}",
            f"Audio Bitrate: {audio.get('bitrate', '-')}",
            f"Audio Sample Rate: {audio.get('sample_rate', '-')}",
            f"FPS: {job.input_frame_rate or filters.get('fps', 'source')}",
            f"In: {job.in_point or '-'}",
            f"Out: {job.out_point or '-'}",
            f"Input Frames: {job.input_frame_count or '-'}",
            f"EXR Layer: {job.exr_layer or '-'}",
            f"Timecode: {job.timecode or '-'}",
            f"Frame Step: {job.frame_step or '-'}",
            f"Source Frame Range: {source_frame_range}",
            f"Scale: {scale}",
            f"Output Size: {output_size}",
            f"Pixel Aspect: {filters.get('output_pixel_aspect', '1.0')}",
            f"Pixel Aspect Output: {filters.get('anamorph_output', '-')}",
            f"Color Management: {self.color_workflow}",
            f"Input Transform: {_log_transform_value(filters, 'input')}",
            f"Output Transform: {_log_transform_value(filters, 'output')}",
            f"Output Color Tags: {filters.get('output_color_tags', 'auto')}",
            f"Copy Video + External Audio: {bool(filters.get('copy_video_with_external_audio'))}",
            "",
            "FFmpeg Command:",
            format_command(command),
        ])

    def refresh_queue_details(self) -> None:
        selected_rows = sorted({index.row() for index in self.queue_table.selectedIndexes()})
        if not selected_rows:
            self.queue_details_text.clear()
            return
        row = selected_rows[0]
        if 0 <= row < len(self.queue_jobs):
            self.queue_details_text.setPlainText(self.queue_jobs[row].details)

    def handle_queue_item_changed(self, item: QTableWidgetItem) -> None:
        if self._updating_queue_table or item.column() != QUEUE_COL_OUTPUT:
            return
        row = item.row()
        if not (0 <= row < len(self.queue_jobs)):
            return
        if self._queue_status(row) == "Running":
            self._reset_queue_output_item(row)
            QMessageBox.warning(self, "Output is locked", "Cannot edit output while the job is running.")
            return
        output_text = item.text().strip()
        if not output_text:
            self._reset_queue_output_item(row)
            QMessageBox.warning(self, "Output is required", "Output path cannot be empty.")
            return
        snapshot = self.queue_jobs[row]
        job = replace(snapshot.job, output=Path(output_text).expanduser(), overwrite=False)
        try:
            ensure_sources_are_safe(job)
        except ValueError as exc:
            self._reset_queue_output_item(row)
            QMessageBox.warning(self, "Invalid output", str(exc))
            return
        command = build_ffmpeg_args(job)
        self.queue_jobs[row] = QueueJobSnapshot(
            job=job,
            command=command,
            details=self.queue_job_details(job, command),
        )
        if self._queue_status(row) in {"Finished", "Failed", "Cancelled"}:
            self._set_queue_status(row, "Queued")
            self.queue_table.setItem(row, QUEUE_COL_PROGRESS, self._queue_table_item("0%"))
            self._set_queue_row_active(row, True)
        self.refresh_queue_details()

    def _reset_queue_output_item(self, row: int) -> None:
        self._updating_queue_table = True
        try:
            self.queue_table.setItem(
                row,
                QUEUE_COL_OUTPUT,
                self._queue_table_item(str(self.queue_jobs[row].job.output), editable=True),
            )
        finally:
            self._updating_queue_table = False

    def open_queue_context_menu(self, position: QPoint) -> None:
        index = self.queue_table.indexAt(position)
        if index.isValid():
            self.queue_table.selectRow(index.row())
        menu = QMenu(self)
        delete_action = menu.addAction("Delete Job")
        delete_action.setEnabled(index.isValid())
        delete_action.triggered.connect(lambda: self.delete_queue_row(index.row()))
        menu.exec(self.queue_table.viewport().mapToGlobal(position))

    def delete_queue_row(self, row: int) -> None:
        if self.current_worker is not None and self.current_worker.isRunning():
            QMessageBox.warning(self, "Queue is running", "Stop the active conversion before deleting jobs.")
            return
        if not (0 <= row < len(self.queue_jobs)):
            return
        del self.queue_jobs[row]
        self.queue_table.removeRow(row)
        self.refresh_queue_details()

    def convert_now(self) -> None:
        try:
            snapshot = self.create_queue_snapshot()
        except Exception as exc:  # noqa: BLE001
            self.record_error("Convert failed", str(exc), traceback_text=traceback.format_exc())
            QMessageBox.warning(self, "Convert failed", str(exc))
            return
        row = self._append_queue_snapshot(snapshot, status="Queued")
        self.queue_table.selectRow(row)
        self._start_queue_row(row, continue_queue=False)

    def toggle_queue_run(self) -> None:
        if self.current_worker is not None and self.current_worker.isRunning():
            self.queue_pause_requested = True
            self.queue_run_all_active = False
            self.start_queue_button.setText("Start All Jobs")
            self.progress_label.setText("Pause requested")
            return
        self.queue_cancel_requested = False
        self.queue_pause_requested = False
        self.queue_run_all_active = True
        self.start_queue_button.setText("Pause")
        self._start_next_active_queue_job()

    def cancel_queue(self) -> None:
        if self.current_worker is not None and self.current_worker.isRunning():
            result = QMessageBox.question(
                self,
                "Stop conversion?",
                "Stop the active conversion?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if result != QMessageBox.StandardButton.Yes:
                return
            self.queue_cancel_requested = True
            self.queue_run_all_active = False
            self.current_worker.cancel()
            self.progress_label.setText("Stop requested")
            self.stop_convert_button.setEnabled(False)
            return
        self.queue_run_all_active = False
        self.queue_pause_requested = False
        self.start_queue_button.setText("Start All Jobs")
        self.progress_label.setText("Queue stopped")
        self.stop_convert_button.setEnabled(False)

    def _start_next_active_queue_job(self) -> None:
        for row in range(self.queue_table.rowCount()):
            if not self._queue_row_is_active(row):
                continue
            status = self._queue_status(row)
            if status == "Queued":
                self._start_queue_row(row, continue_queue=True)
                return
        self.queue_run_all_active = False
        self.start_queue_button.setText("Start All Jobs")
        self.progress_label.setText("Queue finished")

    def _start_queue_row(self, row: int, continue_queue: bool) -> None:
        if self.current_worker is not None and self.current_worker.isRunning():
            QMessageBox.warning(self, "Queue busy", "A conversion is already running.")
            return
        if not (0 <= row < len(self.queue_jobs)):
            return
        snapshot = self.queue_jobs[row]
        job = snapshot.job
        unsupported_reason = self.unsupported_input_reason_for_job(job)
        if unsupported_reason:
            self._set_queue_status(row, "Failed")
            self.queue_table.setItem(row, QUEUE_COL_PROGRESS, self._queue_table_item("0%"))
            self._set_queue_row_active(row, False)
            self.progress_label.setText("Unsupported input")
            QMessageBox.warning(self, "Unsupported input", unsupported_reason)
            if continue_queue:
                QTimer.singleShot(0, self._start_next_active_queue_job)
            return
        if output_exists_for_job(job) and not job.overwrite:
            if not self.confirm_overwrite(job):
                self._set_queue_status(row, "Cancelled")
                self.progress_label.setText("Cancelled")
                if continue_queue:
                    QTimer.singleShot(0, self._start_next_active_queue_job)
                return
            job = replace(job, overwrite=True)
            command = build_ffmpeg_args(job)
            snapshot = QueueJobSnapshot(
                job=job,
                command=command,
                details=self.queue_job_details(job, command),
            )
            self.queue_jobs[row] = snapshot
            self.refresh_queue_details()

        log_path = _app_logs_dir(self.app_config_dir) / f"{job.output.name}.log"
        self.progress_bar.setValue(0)
        self.progress_label.setText("Running")
        self._set_queue_status(row, "Running")
        self.queue_table.setItem(row, QUEUE_COL_PROGRESS, self._queue_table_item("0%"))
        self.tabs.setCurrentIndex(3)

        self.current_worker = ConvertWorker(job, log_path)
        self.current_worker.progress_changed.connect(lambda value, status: self._update_progress(row, value, status))
        self.current_worker.log_line.connect(self.append_log)
        self.current_worker.finished_with_code.connect(lambda code: self._conversion_finished(row, code, continue_queue))
        self.current_worker.failed.connect(lambda message, trace: self._conversion_failed(row, message, continue_queue, trace))
        self.stop_convert_button.setEnabled(True)
        self.current_worker.start()

    def unsupported_input_reason_for_job(self, job: ConvertJob) -> str | None:
        try:
            return unsupported_ffmpeg_video_reason(probe(job.input), job.input)
        except Exception:
            return None

    def _queue_row_is_active(self, row: int) -> bool:
        item = self.queue_table.item(row, QUEUE_COL_ACTIVE)
        return bool(item and item.checkState() == Qt.CheckState.Checked)

    def _queue_status(self, row: int) -> str:
        item = self.queue_table.item(row, QUEUE_COL_STATUS)
        return item.text() if item else ""

    def _set_queue_status(self, row: int, status: str) -> None:
        self.queue_table.setItem(row, QUEUE_COL_STATUS, self._queue_table_item(status))

    def _set_queue_row_active(self, row: int, active: bool) -> None:
        item = self.queue_table.item(row, QUEUE_COL_ACTIVE)
        if item:
            item.setCheckState(Qt.CheckState.Checked if active else Qt.CheckState.Unchecked)

    def confirm_overwrite(self, job: ConvertJob) -> bool:
        if "%" in job.output.name:
            message = f"Output sequence frames already exist:\n{job.output}\n\nOverwrite?"
        else:
            message = f"Output file already exists:\n{job.output}\n\nOverwrite?"
        result = QMessageBox.question(
            self,
            "Overwrite output?",
            message,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return result == QMessageBox.StandardButton.Yes

    def _update_progress(self, row: int, value: float, status: str) -> None:
        percent = max(0, min(100, int(value)))
        self.progress_bar.setValue(percent)
        self.progress_label.setText(status)
        self.queue_table.setItem(row, QUEUE_COL_PROGRESS, self._queue_table_item(f"{percent}%"))
        if percent >= 100:
            self._set_queue_row_active(row, False)

    def _conversion_finished(self, row: int, code: int, continue_queue: bool = False) -> None:
        if code == 0:
            status = "Finished"
        else:
            status = "Cancelled" if self.queue_cancel_requested else f"Failed ({code})"
        self.progress_label.setText(status)
        self._set_queue_status(row, status)
        if status == "Finished":
            self._set_queue_row_active(row, False)
        self.append_log("")
        self.append_log(status)
        self._release_worker()
        self.stop_convert_button.setEnabled(False)
        if continue_queue and self.queue_run_all_active and not self.queue_pause_requested and not self.queue_cancel_requested:
            QTimer.singleShot(0, self._start_next_active_queue_job)
            return
        self.queue_run_all_active = False
        self.queue_pause_requested = False
        self.queue_cancel_requested = False
        self.start_queue_button.setText("Start All Jobs")

    def _conversion_failed(
        self,
        row: int,
        message: str,
        continue_queue: bool = False,
        traceback_text: str | None = None,
    ) -> None:
        self.progress_label.setText("Failed")
        self._set_queue_status(row, "Failed")
        self.append_log(f"ERROR: {message}")
        snapshot = self.queue_jobs[row] if 0 <= row < len(self.queue_jobs) else None
        self.record_error(
            "Convert failed",
            message,
            job=snapshot.job if snapshot else None,
            command=snapshot.command if snapshot else None,
            traceback_text=traceback_text,
        )
        self._release_worker()
        self.stop_convert_button.setEnabled(False)
        if continue_queue and self.queue_run_all_active and not self.queue_pause_requested and not self.queue_cancel_requested:
            QTimer.singleShot(0, self._start_next_active_queue_job)
            return
        self.queue_run_all_active = False
        self.queue_pause_requested = False
        self.queue_cancel_requested = False
        self.start_queue_button.setText("Start All Jobs")
        QMessageBox.warning(self, "Convert failed", message)

    def _release_worker(self) -> None:
        # The result signal arrives just before the thread itself ends.
        if self.current_worker is not None:
            self.current_worker.wait()
        self.current_worker = None

    def append_log(self, line: str) -> None:
        self.log_text.appendPlainText(line)

    def _prepare_preview_source(self, path: Path, is_sequence: bool = False) -> None:
        self.rust_preview.stop()
        self.sequence_timer.stop()
        self.sequence_preview_frames = []
        self.sequence_frame_index = 0
        self.preview_source_path = path
        self.preview_is_sequence = is_sequence
        self.current_probe_json = None
        self.preview_proxy_path = None
        self.preview_proxy_requested_for = None
        self.preview_proxy_cache_key = ""
        self.preview_is_color_managed = False
        self.preview_is_raw_playback = False
        self.preview_frame_pixmap = QPixmap()
        self.preview_frame_cache_key = ""
        self.preview_frame_source_path = None
        self.preview_frame_position_ms = None
        self.current_source_raster_size = None
        self.refresh_scale_controls()
        self.position_slider.setValue(0)
        self.position_slider.setMaximum(0)
        self.position_slider.clear_markers()
        self.update_current_frame_label()
        self.update_playback_button(False)

        if self.player:
            self.player.stop()
            self.player.setSource(QUrl())
            self.player.deleteLater()
            self.player = None
            self.audio_output = None

        if self.video_widget:
            self.preview_layout.removeWidget(self.video_widget)
            self.video_widget.hide()
            self.video_widget.deleteLater()
            self.video_widget = None
        if self.video_sink:
            self.video_sink.deleteLater()
            self.video_sink = None
        self._last_video_source_pixmap = QPixmap()

        self.preview_placeholder.clear()
        self.preview_placeholder.setText("Ready to preview. Press Play.")
        self.preview_placeholder.show()
        if self.preview_layout.indexOf(self.preview_placeholder) == -1:
            self.preview_layout.addWidget(self.preview_placeholder)

        if self.rust_preview.available and self.use_media:
            if is_sequence:
                self.sequence_preview_frames = self._selected_sequence_frames(Path(self.input_edit.text()).expanduser())
            elif _is_still_image_path(path):
                self.sequence_preview_frames = [path]
            self.position_slider.setMaximum(max(len(self.sequence_preview_frames) - 1, 0))
            self.position_slider.setEnabled(is_sequence or not self.sequence_preview_frames)
            self.set_playback_controls_enabled(not self.sequence_preview_frames or len(self.sequence_preview_frames) > 1)
            self.rust_preview.open()
            return

        if is_sequence:
            self.sequence_preview_frames = self._selected_sequence_frames(Path(self.input_edit.text()).expanduser())
            if not self.sequence_preview_frames:
                self.sequence_preview_frames = [path] if path.exists() else []
            self.position_slider.setMaximum(max(len(self.sequence_preview_frames) - 1, 0))
            self.position_slider.setEnabled(len(self.sequence_preview_frames) > 1)
            self.set_playback_controls_enabled(len(self.sequence_preview_frames) > 1)
            self.show_sequence_frame(0)
            return

        if _is_still_image_path(path):
            self.sequence_preview_frames = [path] if path.exists() else []
            self.position_slider.setEnabled(False)
            self.set_playback_controls_enabled(False)
            self.show_sequence_frame(0)
            return

        if not self.use_media:
            self.preview_placeholder.setText("Preview disabled in offscreen mode")
            return

        self.set_playback_controls_enabled(True)
        if self.color_preview_is_active():
            self.preview_is_color_managed = True
            self.set_playback_controls_enabled(True)
            self.position_slider.setEnabled(True)
            self.render_video_frame()
            return
        self._start_preview_source()

    def _start_preview_source(self, raw_playback: bool = False) -> None:
        if not self.use_media or not self.preview_source_path:
            return
        if self.player:
            return

        self.player = QMediaPlayer(self)
        self.audio_output = QAudioOutput(self)
        self.video_sink = QVideoSink(self)
        self.player.setAudioOutput(self.audio_output)
        self.player.setVideoSink(self.video_sink)
        self.player.mediaStatusChanged.connect(self.handle_media_status)
        self.player.errorOccurred.connect(self.handle_player_error)
        self.video_sink.videoFrameChanged.connect(self.handle_video_frame_changed)
        self.preview_placeholder.show()
        if self.preview_layout.indexOf(self.preview_placeholder) == -1:
            self.preview_layout.addWidget(self.preview_placeholder)

        self.player.positionChanged.connect(self.handle_player_position_changed)
        self.player.durationChanged.connect(self.position_slider.setMaximum)
        self.position_slider.setEnabled(True)

        source_path = self.preview_source_path if raw_playback else (self.preview_proxy_path or self.preview_source_path)
        self.player.setSource(QUrl.fromLocalFile(str(source_path)))

    def handle_video_frame_changed(self, frame: QVideoFrame) -> None:
        image = frame.toImage()
        if image.isNull():
            return
        self._last_video_source_pixmap = QPixmap.fromImage(image)
        self.update_source_raster_size(self._last_video_source_pixmap.size())
        self._refresh_video_display_transform()

    def handle_player_position_changed(self, position_ms: int) -> None:
        self.position_slider.setValue(position_ms)
        self.update_current_frame_label()

    def update_playback_button(self, playing: bool) -> None:
        action = "Pause" if playing else "Play"
        icon = QStyle.StandardPixmap.SP_MediaPause if playing else QStyle.StandardPixmap.SP_MediaPlay
        self.play_button.setIcon(self.style().standardIcon(icon))
        self.play_button.setToolTip(action)
        self.play_button.setAccessibleName(action)

    def set_playback_controls_enabled(self, enabled: bool) -> None:
        self.play_button.setEnabled(enabled)
        self.stop_button.setEnabled(enabled)

    def stop_playback(self) -> None:
        if hasattr(self, "rust_preview") and self.rust_preview.active:
            self.rust_preview.stop_playback()
            self.position_slider.setSliderDown(False)
            return
        self.sequence_timer.stop()
        self.preview_frame_render_timer.stop()
        self.preview_is_raw_playback = False
        if self.player:
            self.player.stop()
            self.player.setPosition(0)
        self.update_playback_button(False)
        if self.sequence_preview_frames:
            self.show_sequence_frame(0)
        else:
            self.position_slider.setValue(0)
            self.update_current_frame_label()
            if self.preview_is_color_managed:
                self.render_video_frame()

    def toggle_playback(self) -> None:
        if hasattr(self, "rust_preview") and self.rust_preview.active:
            self.rust_preview.toggle()
            return
        if self.preview_is_sequence:
            if not self.preview_is_raw_playback:
                self.preview_is_raw_playback = True
                self.preview_frame_render_timer.stop()
            self.toggle_sequence_playback()
            return
        if not self.player and self.preview_source_path:
            self.preview_is_raw_playback = True
            self.preview_frame_render_timer.stop()
            self._start_preview_source(raw_playback=True)
            if self.player:
                self.player.setPosition(self._current_position_ms())
        if not self.player:
            return
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.player.pause()
            self.preview_is_raw_playback = False
            self.update_playback_button(False)
            if self.preview_is_color_managed:
                self.render_video_frame()
        else:
            self.preview_is_raw_playback = True
            self.player.play()
            self.update_playback_button(True)

    def toggle_sequence_playback(self) -> None:
        if len(self.sequence_preview_frames) <= 1:
            return
        if self.sequence_timer.isActive():
            self.sequence_timer.stop()
            self.preview_is_raw_playback = False
            self.update_playback_button(False)
            if self.color_preview_is_active():
                self.show_sequence_frame(self.sequence_frame_index)
            return
        interval_ms = max(round(1000 / (self.current_fps if self.current_fps > 0 else 25.0)), 1)
        self.sequence_timer.start(interval_ms)
        self.update_playback_button(True)

    def advance_sequence_frame(self) -> None:
        if not self.sequence_preview_frames:
            self.sequence_timer.stop()
            self.update_playback_button(False)
            return
        next_index = self.sequence_frame_index + 1
        if next_index >= len(self.sequence_preview_frames):
            self.sequence_timer.stop()
            self.update_playback_button(False)
            return
        self.show_sequence_frame(next_index)

    def seek_preview_position(self, value: int) -> None:
        if hasattr(self, "rust_preview") and self.rust_preview.active:
            self.rust_preview.seek(value)
            return
        if self.preview_is_sequence:
            self.show_sequence_frame(value)
        elif self.preview_is_raw_playback and self.player:
            self.player.setPosition(value)
        elif self.preview_is_color_managed:
            self.position_slider.setValue(value)
            self.update_current_frame_label()
            self.preview_frame_render_timer.start(200)
        elif self.player:
            self.player.setPosition(value)
        else:
            if self.preview_source_path and self.use_media:
                self._start_preview_source()
            if self.player:
                self.player.setPosition(value)
            else:
                self.position_slider.setValue(value)
                self.update_current_frame_label()

    def show_sequence_frame(self, index: int) -> None:
        if hasattr(self, "rust_preview") and self.rust_preview.active:
            self.rust_preview.seek(index)
            return
        if not self.sequence_preview_frames:
            self.preview_placeholder.setText("Image sequence selected")
            self.update_current_frame_label()
            return
        self.sequence_frame_index = max(0, min(index, len(self.sequence_preview_frames) - 1))
        frame = self.sequence_preview_frames[self.sequence_frame_index]
        preview_cache_key = self._preview_cache_key(frame, self.current_player_preset(), "frame")
        color_managed = self.color_preview_is_active() and not self.preview_is_raw_playback
        ram_preview_ready = (
            color_managed
            and self.preview_frame_cache_key == preview_cache_key
            and self.preview_frame_source_path == frame
            and not self.preview_frame_pixmap.isNull()
        )
        if ram_preview_ready:
            pixmap = self.preview_frame_pixmap
        else:
            pixmap = _preview_pixmap_for_path(frame)
            if color_managed:
                self.start_preview_frame_generation(frame, preview_cache_key)
        self.preview_placeholder.clear()
        if pixmap.isNull():
            self.preview_placeholder.setText(frame.name)
            self.update_current_frame_label()
            return
        self.update_source_raster_size(pixmap.size())
        self._sync_auto_pixel_aspect_edit(frame)
        if not ram_preview_ready:
            pixmap = self._display_pixmap_for_selected_input_transform(pixmap)
        self.preview_placeholder.set_source_pixmap(pixmap, self.selected_pixel_aspect_for_path(frame))
        self.position_slider.blockSignals(True)
        self.position_slider.setValue(self.sequence_frame_index)
        self.position_slider.blockSignals(False)
        self.update_current_frame_label()

    def refresh_preview_display_transform(self) -> None:
        if hasattr(self, "rust_preview") and self.rust_preview.active:
            self.rust_preview.refresh()
            return
        if self.preview_is_raw_playback:
            if self.sequence_preview_frames:
                self.show_sequence_frame(self.sequence_frame_index)
            else:
                self._refresh_video_display_transform()
            return
        if self.sequence_preview_frames:
            self.show_sequence_frame(self.sequence_frame_index)
        elif self.preview_source_path and self.preview_is_color_managed:
            self.render_video_frame()
        elif not self._last_video_source_pixmap.isNull():
            self._refresh_video_display_transform()

    def _refresh_video_display_transform(self) -> None:
        if self._last_video_source_pixmap.isNull():
            return
        pixmap = self._display_pixmap_for_selected_input_transform(self._last_video_source_pixmap)
        self.preview_placeholder.set_source_pixmap(pixmap, self.selected_pixel_aspect_for_path(self._current_preview_frame_path()))

    def _display_pixmap_for_selected_input_transform(self, pixmap: QPixmap) -> QPixmap:
        if pixmap.isNull() or self.color_workflow == COLOR_WORKFLOW_NONE:
            return pixmap
        try:
            path = Path(self.active_ocio_config_path()).expanduser().resolve(strict=True)
            processor = display_processor(str(path), path.stat().st_mtime_ns,
                                          self.selected_input_transform(), self.selected_monitor())
            if np is None:
                raise ValueError("Player display transform requires NumPy")
            image = pixmap.toImage().convertToFormat(QImage.Format.Format_RGBA8888)
            return _ocio_display_pixmap_with_numpy(image, processor)
        except Exception as exc:
            self.record_error("Player display failed", str(exc))
            self.preview_placeholder.setText(f"Player display failed: {exc}")
            return QPixmap()

    def handle_media_status(self, status: QMediaPlayer.MediaStatus) -> None:
        if status == QMediaPlayer.MediaStatus.EndOfMedia:
            self.reset_preview_after_finished()

    def handle_player_error(self, error, error_text: str) -> None:  # noqa: ANN001 - Qt enum differs by binding version.
        if error == QMediaPlayer.Error.NoError:
            return
        source_path = self.preview_source_path
        if (
            error == QMediaPlayer.Error.FormatError
            and source_path is not None
            and not self.preview_is_sequence
            and not _is_still_image_path(source_path)
            and self.preview_proxy_path is None
            and self.preview_proxy_requested_for != source_path
        ):
            self.start_preview_proxy_generation(source_path)
            return

        message = error_text or "Preview failed."
        self.preview_placeholder.setText(message)
        self.preview_placeholder.show()
        self.update_playback_button(False)
        self.record_error("Preview failed", message)
        self.progress_label.setText("Preview failed")

    def start_preview_proxy_generation(self, source_path: Path) -> None:
        # Keep proxy pixels in the source space so the monitor can change live.
        preset = display_preset("", "", "", False)
        cache_key = self._preview_cache_key(source_path, preset, "source_proxy")
        proxy_path = _preview_proxy_path(source_path, cache_key)
        self.preview_proxy_cache_key = cache_key
        self.preview_is_color_managed = False
        worker = self.preview_proxy_worker
        if worker is not None and worker.isRunning():
            self.preview_proxy_pending = True
            return
        if proxy_path.exists():
            self.handle_preview_proxy_ready(str(source_path), str(proxy_path), cache_key)
            return
        self.preview_proxy_requested_for = source_path
        self.progress_label.setText("Preparing preview proxy...")
        self.preview_placeholder.setText("Preparing preview proxy...")
        self.update_playback_button(False)
        self.set_playback_controls_enabled(False)
        worker = PreviewProxyWorker(source_path, preset, cache_key)
        worker.ready.connect(self.handle_preview_proxy_ready)
        worker.failed.connect(self.handle_preview_proxy_failed)
        self.preview_proxy_worker = worker
        worker.start()

    def handle_preview_proxy_ready(self, source_path: str, proxy_path: str, cache_key: str) -> None:
        self.set_playback_controls_enabled(True)
        self.preview_proxy_worker = None
        if self.preview_proxy_pending:
            self.preview_proxy_pending = False
            if self.preview_source_path is not None:
                self.start_preview_proxy_generation(self.preview_source_path)
            return
        current_source = self.preview_source_path
        if current_source is None or str(current_source) != source_path or cache_key != self.preview_proxy_cache_key:
            return
        self.preview_proxy_path = Path(proxy_path)
        self.progress_label.setText("Preview proxy ready")
        self.preview_placeholder.setText("Preview proxy ready")
        if self.player:
            self.player.stop()
            self.player.setSource(QUrl())
            self.player.deleteLater()
            self.player = None
            self.audio_output = None
            self.video_sink = None
        self._start_preview_source()
        if self.player:
            self.player.play()
            self.update_playback_button(True)

    def handle_preview_proxy_failed(self, source_path: str, message: str, traceback_text: str) -> None:
        self.set_playback_controls_enabled(True)
        self.preview_proxy_worker = None
        if self.preview_proxy_pending:
            self.preview_proxy_pending = False
            if self.preview_source_path is not None:
                self.start_preview_proxy_generation(self.preview_source_path)
            return
        current_source = self.preview_source_path
        if current_source is None or str(current_source) != source_path:
            return
        self.progress_label.setText("Preview proxy failed")
        self.preview_placeholder.setText(message)
        self.record_error("Preview proxy failed", message, traceback_text=traceback_text)

    def color_preview_is_active(self) -> bool:
        if self.color_workflow == COLOR_WORKFLOW_NONE:
            return False
        return bool(self.current_player_preset().filters)

    def _preview_cache_key(self, source_path: Path, preset: Preset, kind: str, position_ms: int | None = None) -> str:
        try:
            stat = source_path.stat()
            source_stamp = f"{source_path.resolve()}|{stat.st_mtime_ns}|{stat.st_size}"
        except OSError:
            source_stamp = str(source_path)
        payload = json.dumps(
            {
                "kind": kind,
                "source": source_stamp,
                "video": preset.video,
                "filters": preset.filters,
                "output": preset.output,
                "position_ms": position_ms,
            },
            sort_keys=True,
            default=str,
        )
        return hashlib.sha1(payload.encode("utf-8")).hexdigest()

    def render_video_frame(self) -> None:
        if hasattr(self, "rust_preview") and self.rust_preview.active:
            self.rust_preview.refresh()
            return
        if not self.preview_source_path or not self.preview_is_color_managed:
            return
        position_ms = self._current_position_ms()
        cache_key = self._preview_cache_key(self.preview_source_path, self.current_player_preset(), "videoframe", position_ms=position_ms)
        self._video_color_position_ms = position_ms
        if (
            self.preview_frame_cache_key == cache_key
            and self.preview_frame_source_path == self.preview_source_path
            and self.preview_frame_position_ms == position_ms
            and not self.preview_frame_pixmap.isNull()
        ):
            self._show_video_color_frame(self.preview_frame_pixmap, position_ms)
            return
        self.start_preview_frame_generation(self.preview_source_path, cache_key, position_ms)

    def _show_video_color_frame(self, pixmap: QPixmap, position_ms: int) -> None:
        if position_ms != self._current_position_ms():
            return
        if pixmap.isNull():
            return
        self.update_source_raster_size(pixmap.size())
        self.preview_placeholder.clear()
        self.preview_placeholder.set_source_pixmap(pixmap, self.selected_pixel_aspect_for_path(self._current_preview_frame_path()))
        self.update_current_frame_label()

    def start_preview_frame_generation(self, source_path: Path, cache_key: str, position_ms: int | None = None) -> None:
        worker = self.preview_frame_worker
        if worker is not None and worker.isRunning():
            worker.cancel()
            self.preview_frame_pending = (source_path, cache_key, position_ms)
            return
        worker = PreviewFrameWorker(source_path, self.current_player_preset(), cache_key, position_ms)
        worker.ready.connect(self.handle_preview_frame_ready)
        worker.failed.connect(self.handle_preview_frame_failed)
        worker.finished.connect(lambda worker=worker: self._handle_preview_frame_worker_finished(worker))
        self.preview_frame_worker = worker
        worker.start()

    def handle_preview_frame_ready(self, source_path: str, image_data: object, cache_key: str, position_ms: int) -> None:
        self.preview_frame_worker = None
        pixmap = QPixmap()
        if isinstance(image_data, (bytes, bytearray)):
            pixmap.loadFromData(bytes(image_data), "PNG")
        if pixmap.isNull():
            self.record_error("Preview frame failed", "Rendered preview image could not be decoded")
            return
        self.preview_frame_pixmap = pixmap
        self.preview_frame_cache_key = cache_key
        self.preview_frame_source_path = Path(source_path)
        self.preview_frame_position_ms = position_ms if position_ms >= 0 else None
        if self.preview_frame_pending is not None:
            pending_source, pending_key, pending_position = self.preview_frame_pending
            self.preview_frame_pending = None
            self.start_preview_frame_generation(pending_source, pending_key, pending_position)
            return
        if position_ms >= 0:
            self._show_video_color_frame(pixmap, position_ms)
            return
        current = self._current_preview_frame_path()
        if current is not None and str(current) == source_path:
            self.show_sequence_frame(self.sequence_frame_index)

    def _handle_preview_frame_worker_finished(self, worker: PreviewFrameWorker) -> None:
        if self.preview_frame_worker is not worker:
            return
        self.preview_frame_worker = None
        if self.preview_frame_pending is not None:
            pending_source, pending_key, pending_position = self.preview_frame_pending
            self.preview_frame_pending = None
            self.start_preview_frame_generation(pending_source, pending_key, pending_position)

    def handle_preview_frame_failed(self, source_path: str, message: str, traceback_text: str) -> None:
        self.preview_frame_worker = None
        if self.preview_frame_pending is not None:
            pending_source, pending_key, pending_position = self.preview_frame_pending
            self.preview_frame_pending = None
            self.start_preview_frame_generation(pending_source, pending_key, pending_position)
            return
        self.record_error("Preview frame failed", message, traceback_text=traceback_text)

    def reset_preview_after_finished(self) -> None:
        self.sequence_timer.stop()
        if self.player:
            self.player.stop()
            self.player.setSource(QUrl())
            self.player.deleteLater()
            self.player = None
            self.audio_output = None

        if self.video_widget:
            self.preview_layout.removeWidget(self.video_widget)
            self.video_widget.hide()
            self.video_widget.deleteLater()
            self.video_widget = None
        if self.video_sink:
            self.video_sink.deleteLater()
            self.video_sink = None
        self._last_video_source_pixmap = QPixmap()

        self.preview_placeholder.setText("Playback finished. Press Play to preview again.")
        self.preview_placeholder.show()
        if self.preview_layout.indexOf(self.preview_placeholder) == -1:
            self.preview_layout.addWidget(self.preview_placeholder)
        self.position_slider.setValue(0)
        self.update_current_frame_label()
        self.update_playback_button(False)
        self.set_playback_controls_enabled(self.preview_source_path is not None and self.use_media)
        self.position_slider.setEnabled(False)

    def step_preview_frames(self, delta: int) -> None:
        if hasattr(self, "rust_preview") and self.rust_preview.active:
            self.rust_preview.step(delta)
            return
        if not self.preview_source_path or delta == 0:
            return
        if self.preview_is_sequence or self.sequence_preview_frames:
            target = self.sequence_frame_index + delta
            self.show_sequence_frame(target)
            return
        target_ms = self._current_position_ms() + _frame_to_ms(delta, self.current_fps)
        if self.position_slider.maximum() > 0:
            target_ms = min(target_ms, self.position_slider.maximum())
        target_ms = max(target_ms, 0)
        if self.preview_is_color_managed:
            self.position_slider.setValue(target_ms)
            self.update_current_frame_label()
            self.render_video_frame()
        elif self.player:
            self.player.setPosition(target_ms)
        else:
            self.position_slider.setValue(target_ms)
            self.update_current_frame_label()

    def update_current_frame_label(self) -> None:
        self.current_frame_label.setText(f"Frame: {self._current_frame_label_value()}")

    def _current_frame_label_value(self) -> str:
        if self.sequence_preview_frames:
            frame = self.sequence_preview_frames[max(0, min(self.sequence_frame_index, len(self.sequence_preview_frames) - 1))]
            frame_number = _frame_number_from_path(frame)
            if frame_number is not None:
                return str(frame_number)
            return str(self.sequence_frame_index)
        if self.preview_source_path:
            return str(_ms_to_frame(self._current_position_ms(), self.current_fps))
        return "-"

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if self._handle_preview_key(event):
            return
        super().keyPressEvent(event)

    def dragEnterEvent(self, event) -> None:  # noqa: ANN001 - Qt event type differs by binding version.
        if _single_local_file_from_drop_event(event) is not None:
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dragMoveEvent(self, event) -> None:  # noqa: ANN001 - Qt event type differs by binding version.
        if _single_local_file_from_drop_event(event) is not None:
            event.acceptProposedAction()
            return
        super().dragMoveEvent(event)

    def dropEvent(self, event) -> None:  # noqa: ANN001 - Qt event type differs by binding version.
        path = _single_local_file_from_drop_event(event)
        if path is None:
            QMessageBox.warning(self, "Drop failed", "Drop one local file.")
            return
        if self.apply_dropped_file(path):
            event.acceptProposedAction()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if event.type() in {QEvent.Type.DragEnter, QEvent.Type.DragMove}:
            if _single_local_file_from_drop_event(event) is not None:
                event.acceptProposedAction()
                return True
        if event.type() == QEvent.Type.Drop:
            path = _single_local_file_from_drop_event(event)
            if path is not None:
                self.apply_dropped_file(path)
                event.acceptProposedAction()
                return True
            mime_data = event.mimeData() if hasattr(event, "mimeData") else None
            if mime_data is not None and mime_data.hasUrls():
                QMessageBox.warning(self, "Drop failed", "Drop one local file.")
                event.acceptProposedAction()
                return True
        if event.type() == QEvent.Type.KeyPress and isinstance(event, QKeyEvent):
            return self._handle_preview_key(event)
        return super().eventFilter(watched, event)

    def _handle_preview_key(self, event: QKeyEvent) -> bool:
        if event.modifiers() in {Qt.KeyboardModifier.NoModifier, Qt.KeyboardModifier.ShiftModifier}:
            if event.key() == Qt.Key.Key_I:
                self.set_in_point()
                event.accept()
                return True
            if event.key() == Qt.Key.Key_O:
                self.set_out_point()
                event.accept()
                return True
        key_steps = {
            Qt.Key.Key_Left: -1,
            Qt.Key.Key_Right: 1,
            Qt.Key.Key_Up: 10,
            Qt.Key.Key_Down: -10,
        }
        step = key_steps.get(event.key())
        if step is None:
            return False
        self.step_preview_frames(step)
        event.accept()
        return True

    def clear_range(self) -> None:
        self.in_edit.clear()
        self.out_edit.clear()
        self.position_slider.clear_markers()

    def set_in_point(self) -> None:
        value_ms = self._current_position_ms()
        self.in_edit.setText(self._ms_to_display_value(value_ms))
        self.position_slider.set_in_marker(value_ms)

    def set_out_point(self) -> None:
        value_ms = self._current_position_ms()
        self.out_edit.setText(self._ms_to_display_value(value_ms))
        self.position_slider.set_out_marker(value_ms)

    def update_range_markers_from_edits(self) -> None:
        self.position_slider.set_in_marker(self._edit_value_to_ms(self.in_edit.text().strip()))
        self.position_slider.set_out_marker(self._edit_value_to_ms(self.out_edit.text().strip()))

    def switch_time_display_mode(self) -> None:
        in_ms = self.position_slider.in_marker_ms
        out_ms = self.position_slider.out_marker_ms
        if in_ms is not None:
            self.in_edit.setText(self._ms_to_display_value(in_ms))
        if out_ms is not None:
            self.out_edit.setText(self._ms_to_display_value(out_ms))

    def _time_mode(self) -> str:
        return str(self.time_mode_combo.currentData())

    def _current_position_ms(self) -> int:
        if hasattr(self, "rust_preview") and self.rust_preview.active:
            return self.rust_preview.engine.position_us // 1000
        if self.preview_is_sequence:
            return _frame_to_ms(self.sequence_frame_index, self.current_fps)
        if self.player:
            return self.player.position()
        return self._slider_value_to_ms(self.position_slider.value())

    def _slider_value_to_ms(self, value: int) -> int:
        if self.preview_is_sequence:
            return _frame_to_ms(value, self.current_fps)
        return value

    def _ms_to_slider_value(self, value_ms: int) -> int:
        if self.preview_is_sequence:
            return _ms_to_frame(value_ms, self.current_fps)
        return value_ms

    def _ms_to_display_value(self, value_ms: int) -> str:
        if self._time_mode() == "frames":
            return str(_ms_to_frame(value_ms, self.current_fps))
        return _ms_to_time(value_ms)

    def _edit_value_to_ms(self, value: str) -> int | None:
        if self._time_mode() == "frames":
            return _frame_text_to_ms(value, self.current_fps)
        return _time_to_ms(value)

    def _edit_value_to_ffmpeg_time(self, value: str) -> str | None:
        value_ms = self._edit_value_to_ms(value)
        if value_ms is None:
            return None
        return _ms_to_time(value_ms)


def main() -> int:
    from .runtime_tools import configure_media_tools

    configure_media_tools()
    QApplication.setDesktopFileName("7th-vfx-convertor")
    app = QApplication(sys.argv)
    apply_theme(app)
    window = MainWindow()
    window.show()
    return app.exec()


def apply_theme(app: QApplication) -> None:
    app.setStyleSheet(
        """
        QMainWindow,
        QWidget {
            background: #323232;
            color: #e6e6e6;
        }

        QMenuBar,
        QMenu {
            background: #323232;
            color: #e6e6e6;
            border: 1px solid #444;
        }

        QMenuBar::item:selected,
        QMenu::item:selected {
            background: #454545;
        }

        QTabWidget::pane {
            border: 1px solid #4a4a4a;
            background: #323232;
        }

        QTabBar::tab {
            background: #3a3a3a;
            color: #d8d8d8;
            border: 1px solid #4a4a4a;
            padding: 7px 14px;
        }

        QTabBar::tab:selected {
            background: #505050;
            color: #ffffff;
        }

        QGroupBox {
            border: 1px solid #4a4a4a;
            margin-top: 10px;
            padding: 10px;
        }

        QGroupBox::title {
            subcontrol-origin: margin;
            left: 8px;
            padding: 0 4px;
        }

        QLineEdit,
        QPlainTextEdit,
        QComboBox,
        QTableWidget {
            background: #242424;
            color: #eeeeee;
            border: 1px solid #555;
            selection-background-color: #5a6f8f;
            selection-color: #ffffff;
        }

        QLineEdit,
        QComboBox {
            min-height: 26px;
            padding: 2px 6px;
        }

        QPlainTextEdit {
            padding: 6px;
        }

        QPlainTextEdit#logText {
            background: #000000;
            color: #a8a8a8;
            border: 1px solid #3a3a3a;
            selection-background-color: #404040;
            selection-color: #e0e0e0;
        }

        QLabel:disabled {
            color: #8c8c8c;
        }

        QLineEdit:disabled,
        QComboBox:disabled,
        QSpinBox:disabled {
            background: #3a3a3a;
            color: #8c8c8c;
            border-color: #484848;
        }

        QComboBox:disabled::drop-down {
            border-color: #484848;
        }

        QPushButton {
            background: #464646;
            color: #f0f0f0;
            border: 1px solid #666;
            padding: 6px 12px;
        }

        QPushButton:hover {
            background: #555;
        }

        QPushButton:pressed {
            background: #3d3d3d;
        }

        QPushButton:disabled {
            background: #383838;
            color: #8c8c8c;
            border-color: #484848;
        }

        QProgressBar {
            background: #242424;
            color: #eeeeee;
            border: 1px solid #555;
            text-align: center;
        }

        QProgressBar::chunk {
            background: #6f8fb8;
        }

        QHeaderView::section {
            background: #3a3a3a;
            color: #eeeeee;
            border: 1px solid #555;
            padding: 4px;
        }

        QSlider::groove:horizontal {
            height: 6px;
            background: #242424;
            border: 1px solid #555;
        }

        QSlider::handle:horizontal {
            width: 14px;
            margin: -5px 0;
            background: #8fa8c8;
            border: 1px solid #adc2dc;
        }

        QSlider::groove:horizontal:disabled {
            background: #383838;
            border-color: #484848;
        }

        QSlider::handle:horizontal:disabled {
            background: #5a5a5a;
            border-color: #666666;
        }
        """
    )


def _ms_to_time(ms: int) -> str:
    total = max(ms, 0) / 1000
    hours = int(total // 3600)
    minutes = int((total % 3600) // 60)
    seconds = total % 60
    return f"{hours:02d}:{minutes:02d}:{seconds:06.3f}"


def _time_to_ms(value: str) -> int | None:
    if not value:
        return None

    parts = value.split(":")
    try:
        if len(parts) == 3:
            hours = int(parts[0])
            minutes = int(parts[1])
            seconds = float(parts[2])
        elif len(parts) == 2:
            hours = 0
            minutes = int(parts[0])
            seconds = float(parts[1])
        else:
            hours = 0
            minutes = 0
            seconds = float(parts[0])
    except ValueError:
        return None

    if hours < 0 or minutes < 0 or seconds < 0:
        return None
    return round(((hours * 60 + minutes) * 60 + seconds) * 1000)


def _ms_to_frame(value_ms: int, fps: float) -> int:
    safe_fps = fps if fps > 0 else 25.0
    return round((value_ms / 1000) * safe_fps)


def _frame_to_ms(frame: int, fps: float) -> int:
    safe_fps = fps if fps > 0 else 25.0
    return round((frame / safe_fps) * 1000)


def _frame_text_to_ms(value: str, fps: float) -> int | None:
    if not value:
        return None
    try:
        frame = int(value)
    except ValueError:
        return None
    if frame < 0:
        return None
    return _frame_to_ms(frame, fps)


def _parse_positive_float(value: str) -> float | None:
    try:
        parsed = float(value)
    except ValueError:
        return None
    return parsed if parsed > 0 else None


def _rounded_output_dimension(value: float, multiple: int = 1) -> int:
    rounded = max(1, math.floor(float(value) + 0.5))
    if multiple <= 1:
        return rounded
    return max(multiple, (rounded // multiple) * multiple)


def _normalized_pixel_aspect(value: float | None) -> float:
    if value is None or not math.isfinite(value) or value <= 0:
        return 1.0
    return max(0.01, min(100.0, float(value)))


def _format_pixel_aspect(value: float) -> str:
    return f"{_normalized_pixel_aspect(value):.6g}"


def _pixel_aspect_for_path(path: Path | None) -> float:
    if path is None or path.suffix.lower() != ".exr" or not path.exists():
        return 1.0
    try:
        stat = path.stat()
    except OSError:
        return 1.0
    return _cached_exr_pixel_aspect_ratio(str(path), stat.st_mtime_ns)


@lru_cache(maxsize=1024)
def _cached_exr_pixel_aspect_ratio(path: str, _mtime_ns: int) -> float:
    try:
        import OpenEXR  # noqa: PLC0415
    except Exception:  # noqa: BLE001 - optional preview dependency.
        return 1.0

    try:
        file_object = OpenEXR.InputFile(path)
    except Exception:  # noqa: BLE001 - invalid/unreadable EXR header should not break preview.
        return 1.0

    try:
        header = file_object.header()
        return _normalized_pixel_aspect(header.get("pixelAspectRatio", 1.0))
    except Exception:  # noqa: BLE001 - invalid/unreadable EXR header should not break preview.
        return 1.0
    finally:
        close = getattr(file_object, "close", None)
        if callable(close):
            close()


def _preview_pixmap_for_path(path: Path) -> QPixmap:
    if path.suffix.lower() != ".exr":
        return QPixmap.fromImage(QImage(str(path)))
    return _load_exr_preview_pixmap(path)


def _load_exr_preview_pixmap(path: Path) -> QPixmap:
    if np is None or not path.exists() or path.suffix.lower() != ".exr":
        return QPixmap()
    try:
        stat = path.stat()
    except OSError:
        return QPixmap()
    image = _cached_exr_preview_image(str(path), stat.st_mtime_ns)
    if image is None or image.isNull():
        return QPixmap()
    return QPixmap.fromImage(image)


@lru_cache(maxsize=1)
def _cached_exr_preview_image(path: str, _mtime_ns: int) -> QImage | None:
    if np is None:
        return None
    try:
        import Imath  # noqa: PLC0415
        import OpenEXR  # noqa: PLC0415
    except Exception:  # noqa: BLE001 - EXR preview fallback is optional.
        return None

    try:
        file_object = OpenEXR.InputFile(path)
    except Exception:  # noqa: BLE001 - invalid EXR should not break preview.
        return None

    try:
        header = file_object.header()
        data_window = header.get("dataWindow")
        if data_window is None:
            return None
        width = data_window.max.x - data_window.min.x + 1
        height = data_window.max.y - data_window.min.y + 1
        if width <= 0 or height <= 0:
            return None

        channels = header.get("channels", {})
        if not isinstance(channels, dict) or not channels:
            return None
        channel_names = tuple(str(name) for name in channels.keys())
        red_name = _exr_channel_name(channel_names, "R")
        green_name = _exr_channel_name(channel_names, "G")
        blue_name = _exr_channel_name(channel_names, "B")
        alpha_name = _exr_channel_name(channel_names, "A")
        luma_name = _exr_channel_name(channel_names, "Y")

        pixel_type = Imath.PixelType(Imath.PixelType.FLOAT)
        if red_name and green_name and blue_name:
            red = _exr_channel_array(file_object, red_name, pixel_type, width, height)
            green = _exr_channel_array(file_object, green_name, pixel_type, width, height)
            blue = _exr_channel_array(file_object, blue_name, pixel_type, width, height)
        elif luma_name:
            luma = _exr_channel_array(file_object, luma_name, pixel_type, width, height)
            red = green = blue = luma
        else:
            return None

        alpha = (
            _exr_channel_array(file_object, alpha_name, pixel_type, width, height)
            if alpha_name
            else np.ones((height, width), dtype=np.float32)
        )
        rgba = np.stack((red, green, blue, alpha), axis=-1)
        np.nan_to_num(rgba, copy=False, nan=0.0, posinf=1.0, neginf=0.0)
        np.clip(rgba, 0.0, 1.0, out=rgba)
        rgba_u8 = np.rint(rgba * 255.0).astype(np.uint8)
        image = QImage(rgba_u8.data, width, height, width * 4, QImage.Format.Format_RGBA8888)
        return image.copy()
    except Exception:  # noqa: BLE001 - EXR preview fallback must not break UI.
        return None
    finally:
        close = getattr(file_object, "close", None)
        if callable(close):
            close()


def _exr_channel_name(channel_names: tuple[str, ...], target: str) -> str | None:
    target_upper = target.upper()
    for name in channel_names:
        if name.upper() == target_upper:
            return name
    for name in channel_names:
        upper_name = name.upper()
        if upper_name.endswith(f".{target_upper}") or upper_name.endswith(f"_{target_upper}"):
            return name
    return None


def _exr_channel_array(file_object, channel_name: str, pixel_type, width: int, height: int):  # noqa: ANN001
    data = file_object.channel(channel_name, pixel_type)
    return np.frombuffer(data, dtype=np.float32).reshape((height, width))


def _jpeg_quality_percent_to_qscale(value: int) -> int:
    clamped = max(0, min(100, value))
    return round(31 - (clamped / 100) * 29)


def _is_still_image_path(path: Path | str) -> bool:
    return Path(path).suffix.lower() in STILL_IMAGE_EXTENSIONS


def _command_color_space_value(value: str) -> str:
    return "none" if value.startswith("ocio:") else value


def _video_color_metadata_for_output_transform(output_transform: str, file_type: str) -> dict[str, str]:
    if file_type not in {"mov", "mp4", "png", "jpg"}:
        return {}
    is_still_output = file_type in {"png", "jpg"}
    color_space = _ocio_color_space_name(output_transform) or output_transform
    normalized = color_space.lower()
    if normalized in {"rec709", "rec.709", "bt709", "rec709_display"}:
        metadata = {
            "color_primaries": "bt709",
            "color_trc": "bt709",
            "colorspace": "bt709",
        }
        if is_still_output:
            metadata["color_range"] = "pc"
        return metadata
    if normalized in {"srgb", "output - srgb", "srgb_texture"}:
        metadata = {
            "color_primaries": "bt709",
            "color_trc": "iec61966-2-1",
            "colorspace": "bt709",
        }
        if is_still_output:
            metadata["color_range"] = "pc"
        return metadata
    if normalized in {"linear"}:
        metadata = {
            "color_primaries": "bt709",
            "color_trc": "linear",
            "colorspace": "bt709",
        }
        if is_still_output:
            metadata["color_range"] = "pc"
        return metadata
    if "hlg" in normalized and "2020" in normalized:
        return {
            "color_primaries": "bt2020",
            "color_trc": "arib-std-b67",
            "colorspace": "bt2020nc",
            "color_range": "tv",
        }
    return {}


def _output_color_metadata(policy: str, output_transform: str, file_type: str) -> dict[str, str]:
    if policy == "preserve":
        return {}
    if policy == "srgb":
        return _video_color_metadata_for_output_transform("srgb", file_type)
    if policy == "rec709":
        metadata = _video_color_metadata_for_output_transform("rec709", file_type)
        metadata["color_range"] = "tv"
        return metadata
    if policy == "hlg":
        return {
            "color_primaries": "bt2020",
            "color_trc": "arib-std-b67",
            "colorspace": "bt2020nc",
            "color_range": "tv",
        }
    return _video_color_metadata_for_output_transform(output_transform, file_type)


def _log_transform_value(filters: dict, side: str) -> str:
    ocio_key = f"ocio_{side}_color_space"
    basic_key = f"{side}_color_space"
    return str(filters.get(ocio_key, filters.get(basic_key, "none")))


def _display_pixmap_for_input_transform(
    pixmap: QPixmap,
    input_transform: str,
    ocio_config_path: str = "",
) -> QPixmap:
    if pixmap.isNull():
        return pixmap
    if input_transform.startswith("ocio:"):
        return _ocio_display_pixmap(pixmap, input_transform.removeprefix("ocio:"), ocio_config_path)
    if input_transform == "linear":
        source_space = QColorSpace(QColorSpace.NamedColorSpace.SRgbLinear)
    elif input_transform == "rec709":
        source_space = QColorSpace(QColorSpace.Primaries.SRgb, QColorSpace.TransferFunction.Bt2020)
    else:
        return pixmap
    image = pixmap.toImage()
    image.setColorSpace(source_space)
    converted = image.convertedToColorSpace(QColorSpace(QColorSpace.NamedColorSpace.SRgb))
    if converted.isNull():
        return pixmap
    return QPixmap.fromImage(converted)


def _ocio_display_pixmap(pixmap: QPixmap, input_color_space: str, config_path: str) -> QPixmap:
    if ocio is None or not input_color_space or not config_path.strip():
        return pixmap
    path = Path(config_path).expanduser()
    if not path.exists() or not path.is_file():
        return pixmap
    try:
        processor = _ocio_preview_processor(
            str(path.resolve()),
            path.stat().st_mtime_ns,
            input_color_space,
        )
    except Exception:  # noqa: BLE001 - preview fallback must not break playback.
        return pixmap

    if pixmap.width() > OCIO_PREVIEW_MAX_SIZE.width() or pixmap.height() > OCIO_PREVIEW_MAX_SIZE.height():
        pixmap = pixmap.scaled(
            OCIO_PREVIEW_MAX_SIZE,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
    if np is None:
        return pixmap
    image = pixmap.toImage().convertToFormat(QImage.Format.Format_RGBA8888)
    try:
        return _ocio_display_pixmap_with_numpy(image, processor)
    except Exception:  # noqa: BLE001 - preview fallback must not break playback.
        return pixmap


def _ocio_display_pixmap_with_numpy(image: QImage, processor) -> QPixmap:  # noqa: ANN001 - optional OCIO type.
    width = image.width()
    height = image.height()
    bytes_per_line = image.bytesPerLine()
    raw = np.frombuffer(image.bits(), dtype=np.uint8, count=bytes_per_line * height)
    rows = raw.reshape((height, bytes_per_line))
    rgba_u8 = rows[:, : width * 4].reshape((height, width, 4))
    rgba = np.ascontiguousarray(rgba_u8, dtype=np.float32) / 255.0
    processor.applyRGBA(rgba)
    np.clip(rgba, 0.0, 1.0, out=rgba)
    out_u8 = np.rint(rgba * 255.0).astype(np.uint8)
    out_image = QImage(out_u8.data, width, height, width * 4, QImage.Format.Format_RGBA8888)
    return QPixmap.fromImage(out_image.copy())


@lru_cache(maxsize=32)
def _ocio_preview_processor(config_path: str, config_mtime_ns: int, input_color_space: str):  # noqa: ANN001, ARG001
    config = ocio.Config.CreateFromFile(config_path)
    display_color_space = _ocio_display_color_space(config)
    if not display_color_space:
        raise ValueError("OCIO display color space not found")
    return config.getProcessor(input_color_space, display_color_space).getDefaultCPUProcessor()


def _ocio_display_color_space(config) -> str | None:  # noqa: ANN001 - optional OCIO type.
    for name in ("Output - sRGB", "Utility - sRGB - Texture", "Utility - Curve - sRGB"):
        if config.getColorSpace(name):
            return name
    try:
        role_color_space = config.getRoleColorSpace("color_picking")
    except Exception:  # noqa: BLE001 - compatible with different OCIO configs.
        return None
    return role_color_space or None


def _preview_proxy_path(source_path: Path, cache_key: str) -> Path:
    return Path(tempfile.gettempdir()) / "7th-convert" / "preview_proxy" / f"{cache_key}.mp4"




def _ocio_color_space_name(value: str) -> str | None:
    if not value.startswith("ocio:"):
        return None
    name = value.removeprefix("ocio:").strip()
    return name or None


def _default_input_color_space(path: Path | None) -> str:
    if path is None:
        return "none"
    return INPUT_COLOR_DEFAULT_BY_EXTENSION.get(path.suffix.lower(), "none")


def _fps_from_probe(probe_json: dict) -> float | None:
    for stream in probe_json.get("streams", []):
        if stream.get("codec_type") != "video":
            continue
        for key in ("avg_frame_rate", "r_frame_rate"):
            fps = _fraction_to_float(stream.get(key))
            if fps:
                return fps
    return None


def _video_size_from_probe(probe_json: dict) -> QSize | None:
    for stream in probe_json.get("streams", []):
        if stream.get("codec_type") != "video":
            continue
        try:
            width = int(stream.get("width", 0))
            height = int(stream.get("height", 0))
        except (TypeError, ValueError):
            return None
        if width > 0 and height > 0:
            return QSize(width, height)
    return None


def _fraction_to_float(value: object) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    if "/" not in value:
        try:
            parsed = float(value)
        except ValueError:
            return None
        return parsed if parsed > 0 else None

    numerator_text, denominator_text = value.split("/", 1)
    try:
        numerator = float(numerator_text)
        denominator = float(denominator_text)
    except ValueError:
        return None
    if denominator == 0:
        return None
    parsed = numerator / denominator
    return parsed if parsed > 0 else None


def _default_output_path(
    input_path: Path,
    preset: Preset,
    output_transform: str | None = None,
    sequence_start: int | None = None,
    sequence_end: int | None = None,
    sequence_start_text: str | None = None,
    sequence_end_text: str | None = None,
) -> str:
    extension = preset.output.get("extension", "mp4")
    stem = _clean_sequence_stem(input_path.stem)
    transform_suffix = _output_transform_suffix(output_transform)
    if transform_suffix:
        stem = f"{stem}_{transform_suffix}"
    if preset.output.get("requires_pattern"):
        return str(input_path.with_name(f"{stem}.%04d.{extension}"))
    return str(input_path.with_name(f"{stem}.{extension}"))


def _clean_sequence_stem(stem: str) -> str:
    cleaned = re.sub(r"[_\-.]?%0?\d*d", "", stem).rstrip("_-.")
    cleaned = re.sub(r"[_\-.]?\d{3,}-\d{3,}$", "", cleaned).rstrip("_-.")
    return cleaned or stem


def _output_transform_suffix(output_transform: str | None) -> str | None:
    if not output_transform:
        return None
    value = output_transform.strip()
    if value == "none":
        return None
    if value.startswith("ocio:"):
        value = value.removeprefix("ocio:")
    value = value.lower()
    value = value.replace("rec.709", "rec709").replace("rec 709", "rec709")
    value = re.sub(r"[^a-z0-9]+", "_", value).strip("_")
    return value or None


def _media_summary(
    probe_json: dict,
    input_path: Path | None = None,
    fps: float | None = None,
    sequence_frame_count: int | None = None,
    output_fps: float | None = None,
    output_resolution: QSize | None = None,
    output_codec: str | None = None,
    output_color_space: str | None = None,
    warning: str | None = None,
) -> str:
    lines: list[str] = ["Input"]
    fmt = probe_json.get("format", {})
    video_stream = _first_stream(probe_json, "video")
    audio_stream = _first_stream(probe_json, "audio")
    resolution = _stream_resolution(video_stream)
    if resolution:
        lines.append(f"Resolution: {resolution}")
    else:
        lines.append("Resolution: unknown")
    lines.append(f"FPS: {_format_summary_fps(fps or _fps_from_probe(probe_json), video_stream)}")
    lines.append(f"Codec: {_summary_codec(video_stream or audio_stream)}")
    if fmt:
        lines.append(f"Format: {fmt.get('format_name', 'unknown')}")
        lines.append(_duration_summary_line(
            probe_json,
            input_path=input_path,
            fps=fps,
            sequence_frame_count=sequence_frame_count,
        ))
        lines.append(f"Size: {_format_file_size(_summary_size_value(fmt.get('size'), input_path))}")
    lines.append(f"Created by: {_summary_created_by(probe_json, input_path)}")
    if warning:
        lines.append(f"Warning: {warning}")

    if audio_stream:
        lines.append("")
        lines.append("Audio")
        lines.append(f"Codec: {_summary_codec(audio_stream)}")
        lines.append(f"Sample rate: {audio_stream.get('sample_rate', 'unknown')}")
        lines.append(f"Channels: {audio_stream.get('channels', 'unknown')}")

    if output_resolution is not None or output_codec or output_color_space:
        lines.append("")
        lines.append("Output")
        if output_resolution is not None:
            lines.append(f"Resolution: {output_resolution.width()} x {output_resolution.height()} px")
        else:
            lines.append("Resolution: unknown")
        lines.append(f"FPS: {_format_summary_fps(output_fps or fps, None)}")
        lines.append(f"Codec: {output_codec or 'unknown'}")
        lines.append(f"Color Space: {output_color_space or 'unknown'}")
    return "\n".join(lines)


def _first_stream(probe_json: dict, stream_type: str) -> dict | None:
    for stream in probe_json.get("streams", []):
        if stream.get("codec_type") == stream_type:
            return stream
    return None


def _has_audio_stream(probe_json: dict | None) -> bool:
    return bool(probe_json and _first_stream(probe_json, "audio") is not None)


def _stream_resolution(stream: dict | None) -> str | None:
    if not stream:
        return None
    width = stream.get("width")
    height = stream.get("height")
    if width is None or height is None:
        return None
    try:
        width_value = int(width)
        height_value = int(height)
    except (TypeError, ValueError):
        return None
    if width_value <= 0 or height_value <= 0:
        return None
    return f"{width} x {height} px"


def _summary_codec(stream: dict | None) -> str:
    if not stream:
        return "unknown"
    return str(stream.get("codec_long_name") or stream.get("codec_name") or "unknown")


def _format_summary_fps(fps: float | None, stream: dict | None) -> str:
    safe_fps = fps
    if not safe_fps and stream:
        safe_fps = _fraction_to_float(stream.get("avg_frame_rate"))
    if not safe_fps:
        return "unknown"
    return f"{safe_fps:.3f}".rstrip("0").rstrip(".")


def _summary_created_by(probe_json: dict, input_path: Path | None = None) -> str:
    for tags in _summary_tag_sources(probe_json):
        for key in ("encoded_by", "encoder", "writing_application", "software", "creation_app"):
            value = tags.get(key)
            if value:
                return str(value)
    header = _openexr_header(_metadata_source_path(input_path))
    if header:
        for key in ("software", "cameraSoftwarePackageName", "owner"):
            value = header.get(key)
            if value:
                return _metadata_value_to_string(value)
    return "unknown"


def _summary_tag_sources(probe_json: dict) -> list[dict]:
    sources: list[dict] = []
    fmt = probe_json.get("format", {})
    if isinstance(fmt.get("tags"), dict):
        sources.append(fmt["tags"])
    for stream in probe_json.get("streams", []):
        if isinstance(stream.get("tags"), dict):
            sources.append(stream["tags"])
    return sources


def _duration_summary_line(
    probe_json: dict,
    input_path: Path | None = None,
    fps: float | None = None,
    sequence_frame_count: int | None = None,
) -> str:
    if sequence_frame_count and sequence_frame_count > 1:
        safe_fps = fps if fps and fps > 0 else _fps_from_probe(probe_json)
        if safe_fps:
            duration = sequence_frame_count / safe_fps
            return f"Duration: {duration:.3f}s / {sequence_frame_count} frames"
        return f"Duration: unknown / {sequence_frame_count} frames"

    if input_path is not None:
        frames = sequence_frames(input_path)
        if len(frames) > 1:
            safe_fps = fps if fps and fps > 0 else _fps_from_probe(probe_json)
            if safe_fps:
                duration = len(frames) / safe_fps
                return f"Duration: {duration:.3f}s / {len(frames)} frames"
            return f"Duration: unknown / {len(frames)} frames"

    duration = duration_seconds(probe_json)
    if duration is None:
        return "Duration: unknown"

    fps = _fps_from_probe(probe_json)
    if fps:
        frames = round(duration * fps)
        return f"Duration: {duration:.3f}s / {frames} frames"
    return f"Duration: {duration:.3f}s / unknown frames"


def _format_file_size(value: object) -> str:
    try:
        size = int(value)  # ffprobe returns format.size as a string.
    except (TypeError, ValueError):
        return "unknown"
    if size < 0:
        return "unknown"
    if size < 1024 * 1024:
        return f"{size / 1024:.2f} KB"
    return f"{size / (1024 * 1024):.2f} MB"


def _summary_size_value(format_size: object, input_path: Path | None = None) -> object:
    if input_path is not None:
        frames = sequence_frames(input_path)
        if len(frames) > 1:
            total = 0
            for frame in frames:
                try:
                    total += frame.stat().st_size
                except OSError:
                    return format_size
            return total
    return format_size


def _metadata_rows(probe_json: dict, input_path: Path | None = None) -> list[tuple[str, str, str, str]]:
    rows: list[tuple[str, str, str, str]] = []
    exr_path = _metadata_source_path(input_path)
    if exr_path and exr_path.suffix.lower() == ".exr":
        rows.extend(_openexr_metadata_rows(exr_path))
    rows.extend(_flatten_metadata_rows("ffprobe", "root", probe_json))
    return rows


def _metadata_display_key(source: str, group: str, key: str) -> str:
    return key


def _metadata_full_key(source: str, group: str, key: str) -> str:
    parts = [part for part in (source, "" if group == "root" else group, key) if part]
    return ".".join(parts)


def _metadata_source_path(input_path: Path | None) -> Path | None:
    if input_path is None:
        return None
    frames = sequence_frames(input_path)
    if frames:
        return frames[0]
    if input_path.exists():
        return input_path
    return None


def _error_report(
    title: str,
    message: str,
    *,
    config_dir: Path,
    input_path: Path | None = None,
    output_path: Path | None = None,
    file_type: str | None = None,
    codec: str | None = None,
    input_transform: str | None = None,
    output_transform: str | None = None,
    command: list[str] | None = None,
    traceback_text: str | None = None,
) -> str:
    lines = [
        f"{APP_DISPLAY_NAME} error report",
        "",
        f"Time: {time.strftime('%Y-%m-%d %H:%M:%S %Z')}",
        f"Version: {__version__}",
        f"OS: {platform.platform()}",
        f"Python: {platform.python_version()}",
        f"Qt/PySide6: {qVersion()}",
        f"FFmpeg: {_tool_status('ffmpeg')}",
        f"FFprobe: {_tool_status('ffprobe')}",
        f"Config: {config_dir}",
        f"Error log: {_app_error_log_path(config_dir)}",
        "",
        "Converter state:",
        f"Input: {input_path or '-'}",
        f"Output: {output_path or '-'}",
        f"File Type: {file_type or '-'}",
        f"Codec: {codec or '-'}",
        f"Input Transform: {input_transform or '-'}",
        f"Output Transform: {output_transform or '-'}",
        "",
        "Error:",
        f"{title}: {message}",
    ]
    if command:
        lines.extend(("", "Last FFmpeg Command:", format_command(command)))
    if traceback_text:
        lines.extend(("", "Traceback:", traceback_text.strip()))
    return "\n".join(lines).strip() + "\n"


def _append_error_log(report: str, config_dir: Path | None = None) -> None:
    try:
        path = _app_error_log_path(config_dir)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(report)
            handle.write("\n" + "=" * 80 + "\n\n")
    except Exception:
        return


def _tool_status(name: str) -> str:
    path = shutil.which(name)
    return path or "not found"


def _python_module_status(name: str) -> str:
    try:
        module = __import__(name)
    except Exception:  # noqa: BLE001 - optional dependency status only.
        return "not available"
    version = getattr(module, "__version__", None)
    return str(version) if version else "available"


def _latest_github_version(owner: str, repo: str) -> tuple[str | None, str | None]:
    release_url = f"https://api.github.com/repos/{owner}/{repo}/releases/latest"
    try:
        release = _github_json(release_url)
        tag = str(release.get("tag_name") or "").strip()
        url = str(release.get("html_url") or "").strip()
        if tag:
            return tag, url
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise RuntimeError(f"GitHub update check failed: HTTP {exc.code}") from exc

    best_tag = _latest_github_api_tag(owner, repo) or _latest_git_remote_tag(owner, repo)
    if not best_tag:
        return None, None
    return best_tag, f"https://github.com/{owner}/{repo}/releases/tag/{best_tag}"


def _latest_github_api_tag(owner: str, repo: str) -> str | None:
    tags_url = f"https://api.github.com/repos/{owner}/{repo}/tags?per_page=20"
    try:
        tags = _github_json(tags_url)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise RuntimeError(f"GitHub update check failed: HTTP {exc.code}") from exc
    if not isinstance(tags, list):
        return None
    return _best_version_tag(str(item.get("name") or "").strip() for item in tags if isinstance(item, dict))


def _latest_git_remote_tag(owner: str, repo: str) -> str | None:
    remote_url = f"https://github.com/{owner}/{repo}.git"
    try:
        completed = subprocess.run(
            ["git", "ls-remote", "--tags", "--refs", remote_url],
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if completed.returncode != 0:
        return None
    tags: list[str] = []
    for line in completed.stdout.splitlines():
        _sha, _separator, ref = line.partition("\t")
        if ref.startswith("refs/tags/"):
            tags.append(ref.removeprefix("refs/tags/"))
    return _best_version_tag(tags)


def _best_version_tag(tags) -> str | None:  # noqa: ANN001 - accepts any iterable of strings.
    best_tag = ""
    for tag in tags:
        tag = str(tag).strip()
        if tag and (not best_tag or _version_is_newer(tag, best_tag)):
            best_tag = tag
    return best_tag or None


def _github_json(url: str):
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"7th-vfx-convertor/{__version__}",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=8) as response:  # noqa: S310 - fixed GitHub API URL.
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError:
        raise
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Could not reach GitHub: {exc.reason}") from exc
    except json.JSONDecodeError as exc:
        raise RuntimeError("GitHub returned invalid JSON.") from exc


def _version_is_newer(candidate: str, current: str) -> bool:
    candidate_parts = _version_parts(candidate)
    current_parts = _version_parts(current)
    max_len = max(len(candidate_parts), len(current_parts), 1)
    candidate_parts.extend([0] * (max_len - len(candidate_parts)))
    current_parts.extend([0] * (max_len - len(current_parts)))
    return candidate_parts > current_parts


def _version_parts(value: str) -> list[int]:
    normalized = value.strip().lower().removeprefix("v")
    parts: list[int] = []
    for match in re.finditer(r"\d+", normalized):
        parts.append(int(match.group(0)))
    return parts or [0]


def _openexr_metadata_rows(path: Path) -> list[tuple[str, str, str, str]]:
    header = _openexr_header(path)
    if not header:
        return []
    rows: list[tuple[str, str, str, str]] = []
    for key in sorted(header):
        rows.append(("OpenEXR", "header", str(key), _metadata_value_to_string(header[key])))
    return rows


def _openexr_header(path: Path | None) -> dict | None:
    if path is None or path.suffix.lower() != ".exr" or not path.exists():
        return None
    try:
        import OpenEXR  # noqa: PLC0415
    except Exception:  # noqa: BLE001 - OpenEXR is optional for metadata display.
        return None
    try:
        file_object = OpenEXR.InputFile(str(path))
    except Exception:  # noqa: BLE001 - unreadable EXR metadata should not break probe.
        return None
    try:
        return dict(file_object.header())
    except Exception:  # noqa: BLE001 - unreadable EXR metadata should not break probe.
        return None
    finally:
        close = getattr(file_object, "close", None)
        if callable(close):
            close()


def _flatten_metadata_rows(
    source: str,
    group: str,
    value: object,
    key_prefix: str = "",
) -> list[tuple[str, str, str, str]]:
    rows: list[tuple[str, str, str, str]] = []
    if isinstance(value, dict):
        for key in sorted(value):
            child = value[key]
            key_text = str(key)
            if isinstance(child, dict):
                rows.extend(_flatten_metadata_rows(source, _join_metadata_path(group, key_text), child))
            elif isinstance(child, list):
                rows.extend(_flatten_metadata_rows(source, _join_metadata_path(group, key_text), child))
            else:
                rows.append((source, group, f"{key_prefix}{key_text}", _metadata_value_to_string(child)))
        return rows
    if isinstance(value, list):
        for index, child in enumerate(value):
            indexed_group = f"{group}[{index}]"
            if isinstance(child, (dict, list)):
                rows.extend(_flatten_metadata_rows(source, indexed_group, child))
            else:
                rows.append((source, group, str(index), _metadata_value_to_string(child)))
        return rows
    rows.append((source, group, key_prefix.rstrip(".") or "value", _metadata_value_to_string(value)))
    return rows


def _join_metadata_path(group: str, key: str) -> str:
    if not group or group == "root":
        return key
    return f"{group}.{key}"


def _metadata_value_to_string(value: object) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, (dict, list, tuple)):
        try:
            return json.dumps(value, ensure_ascii=False, default=str)
        except TypeError:
            return str(value)
    return str(value)


def _frame_number_from_path(path: Path) -> int | None:
    match = split_sequence_name(path.name)
    if match is None:
        return None
    return int(match[1])


if __name__ == "__main__":
    raise SystemExit(main())
