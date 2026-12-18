"""Media probing helpers built on ffprobe (R-14, T-09; extended by T-10).

All subprocess invocations pass explicit argument lists (never shell strings)
and resolve executables cleanly on both Linux and Windows Server 2022.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from app.errors import AppError, ErrorCode

MAX_VIDEO_DURATION_SEC = Decimal("1800")
DEFAULT_FFPROBE_TIMEOUT_SEC = 30.0
_ALLOWED_MP4_FORMAT_TOKENS = frozenset({"mp4"})


@dataclass(frozen=True)
class VideoProbeResult:
    """Validated metadata extracted by ffprobe from an uploaded MP4 video."""

    duration_sec: Decimal
    format_name: str
    video_codec: str
    width: int | None
    height: int | None


def _resolve_binary(name: str, ffmpeg_dir: Path | None = None) -> str:
    """Resolve an FFmpeg/ffprobe binary from FFMPEG_DIR first, then system PATH."""
    candidates: list[Path] = []
    if ffmpeg_dir is not None:
        if os.name == "nt":
            candidates.append(ffmpeg_dir / f"{name}.exe")
            candidates.append(ffmpeg_dir / name)
        else:
            candidates.append(ffmpeg_dir / name)
            candidates.append(ffmpeg_dir / f"{name}.exe")

    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)

    found = shutil.which(name)
    if found:
        return found

    raise FileNotFoundError(f"找不到 {name} 可执行文件（已检查 FFMPEG_DIR={ffmpeg_dir} 与系统 PATH）")


def resolve_ffprobe_path(ffmpeg_dir: Path | None = None) -> str:
    """Resolve the ffprobe executable path."""
    return _resolve_binary("ffprobe", ffmpeg_dir)


def resolve_ffmpeg_path(ffmpeg_dir: Path | None = None) -> str:
    """Resolve the ffmpeg executable path."""
    return _resolve_binary("ffmpeg", ffmpeg_dir)


def _parse_positive_decimal(raw: Any) -> Decimal | None:
    """Parse a finite positive Decimal from ffprobe string/number output."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text or text.upper() == "N/A":
        return None
    try:
        value = Decimal(text)
    except InvalidOperation:
        return None
    if not value.is_finite() or value <= Decimal("0"):
        return None
    return value


def _parse_optional_positive_int(raw: Any) -> int | None:
    if raw is None:
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _is_real_video_stream(stream: Any) -> bool:
    if not isinstance(stream, dict):
        return False
    if stream.get("codec_type") != "video":
        return False
    disposition = stream.get("disposition")
    if isinstance(disposition, dict) and disposition.get("attached_pic") == 1:
        return False
    codec_name = str(stream.get("codec_name") or "").strip()
    if not codec_name:
        return False
    return True


def _extract_duration(format_info: dict[str, Any], video_streams: list[dict[str, Any]]) -> Decimal | None:
    """Extract duration from container format first, falling back to video streams."""
    fmt_duration = _parse_positive_decimal(format_info.get("duration"))
    if fmt_duration is not None:
        return fmt_duration

    stream_durations = [
        d for stream in video_streams if (d := _parse_positive_decimal(stream.get("duration"))) is not None
    ]
    if stream_durations:
        return max(stream_durations)
    return None


def probe_video(
    file_path: Path,
    *,
    ffmpeg_dir: Path | None = None,
    timeout_sec: float = DEFAULT_FFPROBE_TIMEOUT_SEC,
) -> VideoProbeResult:
    """Run ffprobe on a video file and validate MP4 container, video stream, and positive duration.

    Raises AppError(ErrorCode.VIDEO_INVALID) if the file cannot be read as an MP4 with a video track.
    Does not enforce duration upper bound; callers check against MAX_VIDEO_DURATION_SEC (R-14).
    """
    if not file_path.is_file():
        raise AppError(ErrorCode.VIDEO_INVALID, "视频文件不存在或无法读取")

    ffprobe_bin = resolve_ffprobe_path(ffmpeg_dir)
    cmd = [
        ffprobe_bin,
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(file_path),
    ]

    run_kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout_sec,
        "check": False,
    }
    if os.name == "nt":
        create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if create_no_window:
            run_kwargs["creationflags"] = create_no_window

    try:
        proc = subprocess.run(cmd, **run_kwargs)
    except subprocess.TimeoutExpired as exc:
        raise AppError(ErrorCode.VIDEO_INVALID, "视频探测超时，文件可能已损坏") from exc

    if proc.returncode != 0:
        raise AppError(ErrorCode.VIDEO_INVALID, "不是可读取的 mp4 视频文件")

    try:
        payload = json.loads(proc.stdout or "")
    except json.JSONDecodeError as exc:
        raise AppError(ErrorCode.VIDEO_INVALID, "无法解析视频元数据，文件可能已损坏") from exc

    if not isinstance(payload, dict):
        raise AppError(ErrorCode.VIDEO_INVALID, "不是有效的 mp4 视频文件")

    format_info = payload.get("format")
    if not isinstance(format_info, dict):
        raise AppError(ErrorCode.VIDEO_INVALID, "视频容器信息缺失")

    format_name = str(format_info.get("format_name") or "").strip().lower()
    format_tokens = {token.strip() for token in format_name.split(",") if token.strip()}
    if not (format_tokens & _ALLOWED_MP4_FORMAT_TOKENS):
        raise AppError(ErrorCode.VIDEO_INVALID, "仅支持有效的 mp4 容器格式视频")

    raw_streams = payload.get("streams")
    if not isinstance(raw_streams, list):
        raise AppError(ErrorCode.VIDEO_INVALID, "视频轨信息缺失")

    video_streams = [s for s in raw_streams if _is_real_video_stream(s)]
    if not video_streams:
        raise AppError(ErrorCode.VIDEO_INVALID, "视频文件缺少有效的视频轨")

    duration_sec = _extract_duration(format_info, video_streams)
    if duration_sec is None:
        raise AppError(ErrorCode.VIDEO_INVALID, "无法读取有效的视频时长")

    primary_video = video_streams[0]
    return VideoProbeResult(
        duration_sec=duration_sec,
        format_name=format_name,
        video_codec=str(primary_video.get("codec_name") or "").strip(),
        width=_parse_optional_positive_int(primary_video.get("width")),
        height=_parse_optional_positive_int(primary_video.get("height")),
    )
