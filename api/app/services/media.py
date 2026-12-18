"""Media probing and encrypted HLS transcoding helpers (R-14, R-15, R-16, R-18, R-19; T-09, T-10).

All subprocess invocations pass explicit argument lists (never shell strings)
and resolve executables cleanly on both Linux and Windows Server 2022.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import IPNetwork
from app.deps import is_lan_ip
from app.errors import AppError, ErrorCode
from app.models import Material, TranscodeJob

MAX_VIDEO_DURATION_SEC = Decimal("1800")
DEFAULT_FFPROBE_TIMEOUT_SEC = 30.0
_ALLOWED_MP4_FORMAT_TOKENS = frozenset({"mp4"})

HLS_RENDITIONS: tuple[str, ...] = ("720p", "540p")
HLS_PLAYLIST_FILENAME = "index.m3u8"
HLS_KEY_LENGTH_BYTES = 16
HLS_IV_LENGTH_BYTES = 16
HLS_DURATION_TOLERANCE_SEC = Decimal("1.0")
HLS_KEY_URL_PREFIX = "/api/hls/keys"
HLS_PUBLIC_URL_PREFIX = "/hls"
MAX_TRANSCODE_ATTEMPTS = 3

_EXTINF_RE = re.compile(r"^#EXTINF:([0-9]+(?:\.[0-9]+)?),")
_HEX_KEY_RE = re.compile(r"^[0-9a-f]{32}$")
_BELOW_NORMAL_PRIORITY_CLASS = getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0x00004000)
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class TranscodeVerificationError(ValueError):
    """Raised when transcoded HLS output fails completeness, encryption, or duration checks."""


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


def default_hls_quality_for_ip(client_ip: str, lan_cidrs: tuple[IPNetwork, ...]) -> str:
    """Select default HLS quality per R-18: LAN/loopback -> 720p, otherwise 540p."""
    return "720p" if is_lan_ip(client_ip, lan_cidrs) else "540p"


def resolve_hls_quality(
    *,
    client_ip: str,
    lan_cidrs: tuple[IPNetwork, ...],
    requested_quality: str | None = None,
) -> str:
    """Resolve requested quality (720p/540p) or fall back to R-18 IP-based default."""
    if requested_quality is None:
        return default_hls_quality_for_ip(client_ip, lan_cidrs)

    clean = requested_quality.strip()
    if clean not in HLS_RENDITIONS:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "清晰度参数只能为 720p 或 540p",
            details={"fields": [{"field": "quality", "reason": "清晰度只能为 720p 或 540p"}]},
        )
    return clean


def build_hls_url(hls_dir: str, quality: str) -> str:
    """Build the public HLS playlist URL for a material rendition."""
    if quality not in HLS_RENDITIONS:
        raise ValueError(f"Unsupported HLS rendition: {quality}")
    clean_dir = hls_dir.strip("/")
    return f"{HLS_PUBLIC_URL_PREFIX}/{clean_dir}/{quality}/{HLS_PLAYLIST_FILENAME}"


def generate_hls_key_and_iv() -> tuple[bytes, str]:
    """Generate a random 16-byte AES-128 key and 32-char lowercase hex IV."""
    key_bytes = secrets.token_bytes(HLS_KEY_LENGTH_BYTES)
    iv_hex = secrets.token_bytes(HLS_IV_LENGTH_BYTES).hex()
    return key_bytes, iv_hex


def write_hls_key_info(
    key_workspace_dir: Path,
    *,
    material_id: int,
    key_bytes: bytes,
    iv_hex: str,
) -> tuple[Path, Path]:
    """Write temporary AES-128 key file and 3-line FFmpeg key.info outside HLS_DIR.

    key.info lines:
      1. /api/hls/keys/{material_id}
      2. path to 16-byte binary key file
      3. 32-char hex IV
    """
    if len(key_bytes) != HLS_KEY_LENGTH_BYTES:
        raise ValueError(f"AES-128 key must be {HLS_KEY_LENGTH_BYTES} bytes")
    if not _HEX_KEY_RE.match(iv_hex.lower()):
        raise ValueError("AES-128 IV must be a 32-character hex string")

    key_workspace_dir.mkdir(parents=True, exist_ok=True)
    key_file = key_workspace_dir / "enc.key"
    key_info_file = key_workspace_dir / "key.info"

    with key_file.open("wb") as handle:
        handle.write(key_bytes)
        handle.flush()

    key_uri = f"{HLS_KEY_URL_PREFIX}/{material_id}"
    key_info_content = f"{key_uri}\n{key_file.as_posix()}\n{iv_hex.lower()}\n"
    with key_info_file.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(key_info_content)
        handle.flush()

    if os.name != "nt":
        for path in (key_file, key_info_file):
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass

    return key_file, key_info_file


def build_hls_transcode_command(
    src_path: Path,
    output_dir: Path,
    key_info_path: Path,
    *,
    ffmpeg_dir: Path | None = None,
) -> list[str]:
    """Build the exact T-10 two-rendition AES-128 HLS FFmpeg command as an argument list."""
    ffmpeg_bin = resolve_ffmpeg_path(ffmpeg_dir)
    filter_complex = (
        "[0:v]split=2[a][b];"
        "[a]scale=1280:720:force_original_aspect_ratio=decrease,"
        "pad=1280:720:(ow-iw)/2:(oh-ih)/2,setsar=1[v7];"
        "[b]scale=960:540:force_original_aspect_ratio=decrease,"
        "pad=960:540:(ow-iw)/2:(oh-ih)/2,setsar=1[v5]"
    )
    seg_720 = str(output_dir / "720p" / "%05d.ts")
    m3u8_720 = str(output_dir / "720p" / HLS_PLAYLIST_FILENAME)
    seg_540 = str(output_dir / "540p" / "%05d.ts")
    m3u8_540 = str(output_dir / "540p" / HLS_PLAYLIST_FILENAME)
    key_info_str = str(key_info_path)

    return [
        ffmpeg_bin,
        "-v",
        "error",
        "-y",
        "-i",
        str(src_path),
        "-filter_complex",
        filter_complex,
        "-map",
        "[v7]",
        "-map",
        "0:a:0?",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-profile:v",
        "high",
        "-pix_fmt",
        "yuv420p",
        "-b:v",
        "1200k",
        "-maxrate",
        "1320k",
        "-bufsize",
        "2400k",
        "-force_key_frames",
        "expr:gte(t,n_forced*6)",
        "-c:a",
        "aac",
        "-b:a",
        "64k",
        "-ac",
        "2",
        "-f",
        "hls",
        "-hls_time",
        "6",
        "-hls_playlist_type",
        "vod",
        "-hls_key_info_file",
        key_info_str,
        "-hls_segment_filename",
        seg_720,
        m3u8_720,
        "-map",
        "[v5]",
        "-map",
        "0:a:0?",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-profile:v",
        "high",
        "-pix_fmt",
        "yuv420p",
        "-b:v",
        "800k",
        "-maxrate",
        "880k",
        "-bufsize",
        "1600k",
        "-force_key_frames",
        "expr:gte(t,n_forced*6)",
        "-c:a",
        "aac",
        "-b:a",
        "64k",
        "-ac",
        "2",
        "-f",
        "hls",
        "-hls_time",
        "6",
        "-hls_playlist_type",
        "vod",
        "-hls_key_info_file",
        key_info_str,
        "-hls_segment_filename",
        seg_540,
        m3u8_540,
    ]


def _lower_posix_priority() -> None:
    try:
        os.nice(10)
    except OSError:
        pass


def build_low_priority_popen_args(
    cmd: Sequence[str],
    *,
    platform_name: str | None = None,
) -> tuple[list[str], dict[str, Any]]:
    """Wrap command and Popen kwargs for below-normal CPU priority (R-15, T-10).

    - Windows (nt): BELOW_NORMAL_PRIORITY_CLASS (0x00004000) | CREATE_NO_WINDOW.
    - POSIX: prepends `nice -n 10` (thread-safe, avoids preexec_fn fork hazards)
      with os.nice(10) fallback if `nice` executable is absent.
    """
    effective_os = platform_name if platform_name is not None else os.name
    args = list(cmd)
    if effective_os == "nt":
        flags = _BELOW_NORMAL_PRIORITY_CLASS | _CREATE_NO_WINDOW
        return args, {"creationflags": flags}

    nice_bin = shutil.which("nice")
    if nice_bin:
        return [nice_bin, "-n", "10", *args], {}
    return args, {"preexec_fn": _lower_posix_priority}


def parse_m3u8_playlist(
    playlist_path: Path,
    *,
    material_id: int,
    forbidden_secrets: Sequence[str] = (),
) -> tuple[Decimal, list[str]]:
    """Validate a single VOD AES-128 HLS playlist and return (total_duration_sec, segment_names)."""
    if not playlist_path.is_file():
        raise TranscodeVerificationError(f"缺少播放列表: {playlist_path.name}")

    content = playlist_path.read_text(encoding="utf-8", errors="strict")
    lowered_content = content.lower()
    for secret in forbidden_secrets:
        if secret and secret.lower() in lowered_content:
            raise TranscodeVerificationError("播放列表不得包含明文密钥")

    lines = [line.strip() for line in content.splitlines() if line.strip()]
    if not lines or lines[0] != "#EXTM3U":
        raise TranscodeVerificationError(f"{playlist_path} 缺少 #EXTM3U 文件头")

    expected_uri_token = f'URI="{HLS_KEY_URL_PREFIX}/{material_id}"'
    has_key_line = False
    has_endlist = False
    total_duration = Decimal("0")
    segments: list[str] = []

    for line in lines:
        if line.startswith("#EXT-X-KEY:"):
            if "METHOD=AES-128" in line and expected_uri_token in line:
                has_key_line = True
        elif line == "#EXT-X-ENDLIST":
            has_endlist = True
        elif line.startswith("#EXTINF:"):
            match = _EXTINF_RE.match(line)
            if not match:
                raise TranscodeVerificationError(f"无法解析 #EXTINF 行: {line}")
            total_duration += Decimal(match.group(1))
        elif not line.startswith("#"):
            segments.append(line)

    if not has_key_line:
        raise TranscodeVerificationError(
            f"{playlist_path} 缺少有效的 AES-128 #EXT-X-KEY 标签（期望 {expected_uri_token}）"
        )
    if not has_endlist:
        raise TranscodeVerificationError(f"{playlist_path} 缺少 #EXT-X-ENDLIST")
    if not segments:
        raise TranscodeVerificationError(f"{playlist_path} 未包含任何 ts 分片")
    if total_duration <= Decimal("0"):
        raise TranscodeVerificationError(f"{playlist_path} 总时长无效")

    return total_duration, segments


def verify_hls_output(
    output_dir: Path,
    *,
    expected_duration_sec: Decimal,
    material_id: int,
    tolerance_sec: Decimal = HLS_DURATION_TOLERANCE_SEC,
    forbidden_secrets: Sequence[str] = (),
) -> dict[str, Decimal]:
    """Verify both 720p and 540p HLS outputs before atomic finalization (T-10 #5).

    Ensures:
    - No plaintext key or key.info files exist anywhere under output_dir.
    - Both 720p/index.m3u8 and 540p/index.m3u8 exist with AES-128 #EXT-X-KEY tags.
    - Every referenced .ts segment exists and is non-empty.
    - Total playlist duration for each rendition is within `tolerance_sec` (1.0s) of source duration.
    """
    if not output_dir.is_dir():
        raise TranscodeVerificationError("HLS 输出目录不存在")

    for path in output_dir.rglob("*"):
        if path.is_file():
            lower_name = path.name.lower()
            if lower_name.endswith(".key") or lower_name == "key.info":
                raise TranscodeVerificationError(f"HLS 输出目录不得包含密钥文件: {path.name}")

    durations: dict[str, Decimal] = {}
    for rendition in HLS_RENDITIONS:
        rendition_dir = output_dir / rendition
        playlist_path = rendition_dir / HLS_PLAYLIST_FILENAME
        total_dur, segments = parse_m3u8_playlist(
            playlist_path,
            material_id=material_id,
            forbidden_secrets=forbidden_secrets,
        )

        for seg_name in segments:
            if "/" in seg_name or "\\" in seg_name or ".." in seg_name:
                raise TranscodeVerificationError(f"{rendition} 分片路径非法: {seg_name}")
            seg_path = rendition_dir / seg_name
            if not seg_path.is_file() or seg_path.stat().st_size <= 0:
                raise TranscodeVerificationError(f"{rendition} 缺少有效分片文件: {seg_name}")

        diff = abs(total_dur - expected_duration_sec)
        if diff > tolerance_sec:
            raise TranscodeVerificationError(
                f"{rendition} 转码时长偏差过大: 实际 {total_dur}s，原片 {expected_duration_sec}s（允许 ±{tolerance_sec}s）"
            )
        durations[rendition] = total_dur

    return durations


def hls_renditions_exist(hls_root: Path, hls_dir: str | None) -> bool:
    """Return True iff both 720p/index.m3u8 and 540p/index.m3u8 exist on disk."""
    if not hls_dir:
        return False
    base = hls_root / hls_dir.strip("/")
    return all((base / rendition / HLS_PLAYLIST_FILENAME).is_file() for rendition in HLS_RENDITIONS)


def sanitize_transcode_error(
    raw_error: str,
    *,
    secrets_to_redact: Sequence[str] = (),
    max_len: int = 1000,
) -> str:
    """Redact any secret strings/paths and truncate transcode error text before DB/log writes."""
    cleaned = raw_error.strip()
    for secret in secrets_to_redact:
        if secret:
            cleaned = cleaned.replace(secret, "[REDACTED]")
            cleaned = cleaned.replace(secret.lower(), "[REDACTED]")
            cleaned = cleaned.replace(secret.upper(), "[REDACTED]")
    if len(cleaned) > max_len:
        return cleaned[: max_len - 3] + "..."
    return cleaned or "转码失败"


def retry_failed_material_transcode(
    db: Session,
    *,
    material_id: int,
    now: datetime,
    commit: bool = True,
) -> tuple[Material, TranscodeJob]:
    """Retry a failed video material by transitioning failed -> queued with a NEW TranscodeJob.

    Follows states.md §3:
      failed -> queued (creates a new transcode_jobs row with attempt=0, status='queued').
    """
    material = db.scalar(
        select(Material)
        .where(Material.id == material_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if material is None:
        raise AppError(ErrorCode.NOT_FOUND, "资料不存在")

    if material.type != "video" or material.status != "failed":
        raise AppError(ErrorCode.INVALID_STATE, "只有转码失败的视频资料可以重试")

    if not material.source_path:
        raise AppError(ErrorCode.INVALID_STATE, "原片路径缺失，无法重新转码")

    existing_active_job = db.scalar(
        select(TranscodeJob.id).where(
            TranscodeJob.material_id == material.id,
            TranscodeJob.status.in_(("queued", "running")),
        )
    )
    if existing_active_job is not None:
        raise AppError(ErrorCode.INVALID_STATE, "该资料已有正在排队或转码中的任务")

    material.status = "queued"
    material.updated_at = now

    new_job = TranscodeJob(
        material_id=material.id,
        status="queued",
        attempt=0,
        error=None,
        queued_at=now,
    )
    db.add(new_job)
    db.flush()

    if commit:
        db.commit()
        db.refresh(material)
        db.refresh(new_job)

    return material, new_job
