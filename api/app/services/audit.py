"""Transactional audit logging with automatic PII/secret sanitization (R-09, api.md §7)."""

from __future__ import annotations

import ipaddress
import re
import uuid
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy.orm import Session

from app.models import AuditLog

VALID_ACTOR_TYPES = frozenset({"admin", "coach", "system"})

# Regex for 11-digit Chinese mainland mobile numbers and 18-digit ID card numbers
_MOBILE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_ID_CARD_RE = re.compile(
    r"(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)"
)
_REDACTED = "[REDACTED]"

# Normalized key tokens that always indicate sensitive data
_SENSITIVE_KEY_TOKENS = frozenset(
    {
        "phone",
        "mobile",
        "tel",
        "telephone",
        "cellphone",
        "pin",
        "password",
        "passwd",
        "pwd",
        "token",
        "secret",
        "apikey",
        "cookie",
        "authorization",
        "credential",
        "credentials",
        "idcard",
        "passcode",
        "privatekey",
        "key",
    }
)

# Substrings that always mark a key as sensitive unless explicitly allowlisted below
_SENSITIVE_KEY_SUBSTRINGS = (
    "phone",
    "mobile",
    "password",
    "passwd",
    "token",
    "secret",
    "id_card",
    "idcard",
    "cookie",
    "authorization",
)

# Narrow allowlist for non-sensitive boolean/masked metadata keys used in api.md §7
_SAFE_BOOL_KEYS = frozenset({"full_phone", "include_phone", "has_phone", "must_change_password"})
_SAFE_MASKED_KEYS = frozenset({"phone_masked"})

_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9]+")
_CAMEL_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])")


def _key_tokens(key: str) -> list[str]:
    snake = _CAMEL_BOUNDARY_RE.sub(r"\1_\2", key).lower()
    return [part for part in _TOKEN_SPLIT_RE.split(snake) if part]


def _is_sensitive_key(key: str, value: Any) -> bool:
    lowered = key.strip().lower()
    if lowered in _SAFE_BOOL_KEYS and isinstance(value, bool):
        return False
    if lowered in _SAFE_MASKED_KEYS and isinstance(value, str):
        return False

    tokens = _key_tokens(key)
    if any(token in _SENSITIVE_KEY_TOKENS for token in tokens):
        return True
    if any(sub in lowered for sub in _SENSITIVE_KEY_SUBSTRINGS):
        return True
    return False


def _scrub_string(text: str) -> str:
    scrubbed = _MOBILE_RE.sub(_REDACTED, text)
    scrubbed = _ID_CARD_RE.sub(_REDACTED, scrubbed)
    return scrubbed


def _sanitize_value(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _scrub_string(value)
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return _REDACTED
    if isinstance(value, Mapping):
        sanitized: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if _is_sensitive_key(key_str, v):
                continue
            sanitized[key_str] = _sanitize_value(v)
        return sanitized
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_sanitize_value(item) for item in value]
    if isinstance(value, Sequence):
        return [_sanitize_value(item) for item in value]
    return _scrub_string(str(value))


def sanitize_audit_detail(detail: Mapping[str, Any] | None) -> dict[str, Any]:
    """Recursively remove sensitive keys and scrub phone/ID patterns from audit details."""
    if detail is None:
        return {}
    cleaned = _sanitize_value(dict(detail))
    return cleaned if isinstance(cleaned, dict) else {}


def _normalize_optional_ip(ip: str | None) -> str | None:
    if not ip:
        return None
    stripped = ip.strip()
    if not stripped:
        return None
    try:
        return str(ipaddress.ip_address(stripped))
    except ValueError:
        return "127.0.0.1"


def write_audit(
    db: Session,
    *,
    actor_type: str,
    actor_id: int | None,
    action: str,
    target_type: str | None = None,
    target_id: str | int | uuid.UUID | None = None,
    detail: Mapping[str, Any] | None = None,
    ip: str | None = None,
    at: datetime | None = None,
) -> AuditLog:
    """Append an audit log entry inside the caller's active database transaction.

    Does NOT commit; the caller must commit so audit logging stays atomic with the business write.
    """
    if actor_type not in VALID_ACTOR_TYPES:
        raise ValueError(f"Unsupported actor_type: {actor_type}")
    clean_action = action.strip()
    if not clean_action:
        raise ValueError("audit action must not be empty")

    kwargs: dict[str, Any] = {
        "actor_type": actor_type,
        "actor_id": actor_id,
        "action": clean_action,
        "target_type": target_type,
        "target_id": str(target_id) if target_id is not None else None,
        "detail": sanitize_audit_detail(detail),
        "ip": _normalize_optional_ip(ip),
    }
    if at is not None:
        kwargs["at"] = at

    entry = AuditLog(**kwargs)
    db.add(entry)
    return entry
