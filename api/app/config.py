"""Application configuration loaded strictly from environment variables."""

from __future__ import annotations

import base64
import binascii
import ipaddress
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_APP_VERSION = "0.1.0"
VALID_APP_ENVS = frozenset({"dev", "prod", "test"})

IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


class ConfigError(RuntimeError):
    """Raised when required configuration is missing or invalid."""


def _load_dotenv_files() -> None:
    """Load .env from repository root (or api/.env fallback) without overriding OS env vars."""
    root_env = REPO_ROOT / ".env"
    if root_env.is_file():
        load_dotenv(dotenv_path=root_env, override=False)
        return
    api_env = REPO_ROOT / "api" / ".env"
    if api_env.is_file():
        load_dotenv(dotenv_path=api_env, override=False)


def _resolve_path(raw: str) -> Path:
    path = Path(raw)
    if path.is_absolute():
        return path
    return (REPO_ROOT / path).resolve()


def _parse_bool(raw: str, name: str) -> bool:
    lowered = raw.strip().lower()
    if lowered in {"true", "1", "yes"}:
        return True
    if lowered in {"false", "0", "no"}:
        return False
    raise ConfigError(f"{name} 必须为 true 或 false，当前值无效")


def _parse_data_enc_key(raw: str) -> bytes:
    try:
        decoded = base64.b64decode(raw.strip(), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ConfigError("DATA_ENC_KEY 必须是合法的 base64 编码") from exc
    if len(decoded) != 32:
        raise ConfigError(f"DATA_ENC_KEY 解码后必须为 32 字节，当前为 {len(decoded)} 字节")
    return decoded


def _parse_lan_cidrs(raw: str) -> tuple[IPNetwork, ...]:
    parts = [item.strip() for item in raw.split(",") if item.strip()]
    if not parts:
        raise ConfigError("LAN_CIDRS 不能为空")
    networks: list[IPNetwork] = []
    for item in parts:
        try:
            networks.append(ipaddress.ip_network(item, strict=False))
        except ValueError as exc:
            raise ConfigError(f"LAN_CIDRS 包含非法网段: {item}") from exc
    return tuple(networks)


def _parse_min_free_gb(raw: str) -> int:
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ConfigError("MIN_FREE_GB 必须为非负整数") from exc
    if value < 0:
        raise ConfigError("MIN_FREE_GB 必须为非负整数")
    return value


def normalize_sqlalchemy_url(database_url: str) -> str:
    """Translate standard libpq postgresql:// URLs to SQLAlchemy psycopg 3 dialect."""
    if database_url.startswith("postgresql://"):
        return "postgresql+psycopg://" + database_url[len("postgresql://") :]
    if database_url.startswith("postgres://"):
        return "postgresql+psycopg://" + database_url[len("postgres://") :]
    return database_url


@dataclass(frozen=True)
class Settings:
    app_env: str
    database_url: str
    phone_hmac_key: str = field(repr=False)
    data_enc_key: str = field(repr=False)
    data_enc_key_bytes: bytes = field(repr=False)
    pin_pepper: str = field(repr=False)
    cookie_secure: bool = False
    lan_cidrs: tuple[IPNetwork, ...] = ()
    upload_dir: Path = field(default_factory=lambda: REPO_ROOT / "data" / "uploads")
    hls_dir: Path = field(default_factory=lambda: REPO_ROOT / "data" / "hls")
    image_dir: Path = field(default_factory=lambda: REPO_ROOT / "data" / "images")
    ffmpeg_dir: Path = field(default_factory=lambda: Path("/usr/bin"))
    min_free_gb: int = 15
    app_version: str = DEFAULT_APP_VERSION

    @property
    def sqlalchemy_database_url(self) -> str:
        return normalize_sqlalchemy_url(self.database_url)


REQUIRED_ENV_KEYS = (
    "APP_ENV",
    "DATABASE_URL",
    "PHONE_HMAC_KEY",
    "DATA_ENC_KEY",
    "PIN_PEPPER",
    "COOKIE_SECURE",
    "LAN_CIDRS",
    "UPLOAD_DIR",
    "HLS_DIR",
    "IMAGE_DIR",
    "FFMPEG_DIR",
)


def load_settings(
    env: Mapping[str, str] | None = None,
    *,
    load_dotenv_file: bool = True,
) -> Settings:
    """Load and validate application settings from environment variables."""
    if env is None:
        if load_dotenv_file:
            _load_dotenv_files()
        source: Mapping[str, str] = os.environ
    else:
        source = env

    missing = [key for key in REQUIRED_ENV_KEYS if not (source.get(key) or "").strip()]
    if missing:
        raise ConfigError(f"缺少必填环境变量: {', '.join(missing)}")

    app_env = source["APP_ENV"].strip().lower()
    if app_env not in VALID_APP_ENVS:
        raise ConfigError(f"APP_ENV 必须为 {', '.join(sorted(VALID_APP_ENVS))} 之一")

    database_url = source["DATABASE_URL"].strip()
    phone_hmac_key = source["PHONE_HMAC_KEY"].strip()
    data_enc_key = source["DATA_ENC_KEY"].strip()
    data_enc_key_bytes = _parse_data_enc_key(data_enc_key)
    pin_pepper = source["PIN_PEPPER"].strip()
    cookie_secure = _parse_bool(source["COOKIE_SECURE"], "COOKIE_SECURE")
    lan_cidrs = _parse_lan_cidrs(source["LAN_CIDRS"])

    upload_dir = _resolve_path(source["UPLOAD_DIR"].strip())
    hls_dir = _resolve_path(source["HLS_DIR"].strip())
    image_dir = _resolve_path(source["IMAGE_DIR"].strip())
    ffmpeg_dir = _resolve_path(source["FFMPEG_DIR"].strip())

    min_free_raw = (source.get("MIN_FREE_GB") or "").strip()
    min_free_gb = _parse_min_free_gb(min_free_raw) if min_free_raw else 15

    app_version = (source.get("APP_VERSION") or "").strip() or DEFAULT_APP_VERSION

    return Settings(
        app_env=app_env,
        database_url=database_url,
        phone_hmac_key=phone_hmac_key,
        data_enc_key=data_enc_key,
        data_enc_key_bytes=data_enc_key_bytes,
        pin_pepper=pin_pepper,
        cookie_secure=cookie_secure,
        lan_cidrs=lan_cidrs,
        upload_dir=upload_dir,
        hls_dir=hls_dir,
        image_dir=image_dir,
        ffmpeg_dir=ffmpeg_dir,
        min_free_gb=min_free_gb,
        app_version=app_version,
    )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached application settings loaded from process environment + .env."""
    return load_settings()


def clear_settings_cache() -> None:
    """Clear cached settings (useful in tests)."""
    get_settings.cache_clear()
