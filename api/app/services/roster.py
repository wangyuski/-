"""Roster Excel precheck, encrypted batch storage, and transactional commit service (R-03, R-09..R-12)."""

from __future__ import annotations

import io
import json
import math
import re
from collections.abc import Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from zipfile import BadZipFile

import openpyxl
from openpyxl.utils.exceptions import InvalidFileException
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import Settings
from app.errors import AppError, ErrorCode
from app.models import AuthSession, Coach, ImportBatch
from app.services.audit import write_audit
from app.services.crypto import (
    compute_phone_hmac,
    decrypt_bytes,
    encrypt_bytes,
    encrypt_phone,
)

ROSTER_SHEET_NAME = "教练花名册"
MAX_ROSTER_FILE_BYTES = 10 * 1024 * 1024  # 10 MB (api.md §6)
IMPORT_BATCH_TTL = timedelta(hours=24)

PHONE_RE = re.compile(r"^1[3-9]\d{9}$")
_PARENS_CONTENT_RE = re.compile(r"\([^)]*\)")

# Canonical roster columns required by R-10 (ID card column is explicitly excluded)
REQUIRED_COLUMNS: tuple[tuple[str, str], ...] = (
    ("staff_no", "编号"),
    ("name", "姓名"),
    ("board_raw", "板型"),
    ("grade", "计提等级"),
    ("branch", "分校"),
    ("team", "队伍"),
    ("duty", "职务"),
    ("phone", "电话"),
    ("status", "状态"),
)

STATUS_VALUE_MAP: dict[str, str] = {
    "在岗可约": "active",
    "请假": "leave",
    "停用": "disabled",
}

VALID_COACH_STATUSES = frozenset({"active", "leave", "disabled"})
VALID_COACH_BOARDS = frozenset({"snowboard", "ski", "both"})
VALID_LOGIN_STATES = frozenset({"ok", "no_phone", "disabled", "no_pin"})
VALID_IMPORT_MODES = frozenset({"replace", "update"})


def normalize_header(raw: object) -> str:
    """Trim whitespace and normalize full-width/half-width parentheses identically."""
    if raw is None:
        return ""
    text = str(raw).strip()
    return text.replace("（", "(").replace("）", ")")


def _header_base_name(normalized_header: str) -> str:
    return _PARENS_CONTENT_RE.sub("", normalized_header).strip()


def _is_forbidden_id_card_header(normalized_header: str) -> bool:
    return "身份证" in normalized_header


def normalize_cell_text(val: object) -> str:
    """Convert an Excel cell value to a trimmed string."""
    if val is None:
        return ""
    if isinstance(val, bool):
        return str(val).strip()
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        if math.isnan(val) or math.isinf(val):
            return ""
        if val.is_integer():
            return str(int(val))
        return str(val).strip()
    if isinstance(val, Decimal):
        if val.is_nan() or val.is_infinite():
            return ""
        if val == val.to_integral_value():
            return str(int(val))
        return str(val).strip()
    return str(val).strip()


def normalize_phone_cell(val: object) -> str:
    """Normalize a phone cell supporting both text and numeric Excel cells."""
    return normalize_cell_text(val)


def is_valid_phone(phone: str) -> bool:
    """Return True if phone is a valid 11-digit mainland China mobile number."""
    return bool(PHONE_RE.fullmatch(phone))


def is_test_coach_name(name: str) -> bool:
    """R-11: names containing 验收 or 测试 are suspected test accounts."""
    return "验收" in name or "测试" in name


def map_status(raw: str) -> str | None:
    """Map Chinese status label to DB status enum (api.md §6)."""
    return STATUS_VALUE_MAP.get(raw)


def map_board(raw: str) -> str | None:
    """Map Chinese board text to normalized enum without guessing (api.md §6).

    - Contains 「双修」, or contains both 「单」 and 「双板」 -> 'both'
    - Contains only 「单」 (and not 「双」) -> 'snowboard'
    - Contains only 「双」 (and not 「单」) -> 'ski'
    - Otherwise -> None (triggers BOARD_UNKNOWN warning)
    """
    if not raw:
        return None
    if "双修" in raw or ("单" in raw and "双板" in raw):
        return "both"
    has_single = "单" in raw
    has_double = "双" in raw
    if has_single and not has_double:
        return "snowboard"
    if has_double and not has_single:
        return "ski"
    return None


def compute_coach_login_state(coach: Coach) -> str:
    """Compute coach login_state: disabled | no_phone | no_pin | ok (R-03, api.md §6)."""
    if coach.status == "disabled":
        return "disabled"
    if coach.phone_hmac is None:
        return "no_phone"
    if coach.pin_hash is None:
        return "no_pin"
    return "ok"


def revoke_coach_sessions(
    db: Session,
    *,
    coach_ids: Sequence[int],
    reason: str,
    now: datetime,
) -> None:
    """Immediately revoke all active sessions for the given coaches (R-07)."""
    if not coach_ids:
        return
    db.execute(
        update(AuthSession)
        .where(
            AuthSession.coach_id.in_(coach_ids),
            AuthSession.revoked_at.is_(None),
        )
        .values(revoked_at=now, revoke_reason=reason)
    )


def _sanitize_filename(filename: str | None) -> str:
    if not filename:
        return "roster.xlsx"
    clean = Path(filename.replace("\\", "/")).name.strip()
    return clean if clean else "roster.xlsx"


def _resolve_header_map(header_row: tuple[object, ...]) -> tuple[dict[str, int], list[str]]:
    """Map canonical roster column keys to 0-based column indices.

    Full-width and half-width parentheses are treated identically. Any column
    referring to an ID card (身份证) is strictly ignored and never indexed.
    """
    normalized_headers: list[tuple[int, str]] = []
    for idx, raw_cell in enumerate(header_row):
        norm = normalize_header(raw_cell)
        if not norm or _is_forbidden_id_card_header(norm):
            continue
        normalized_headers.append((idx, norm))

    col_map: dict[str, int] = {}

    # Pass 1: exact normalized header match
    for field_key, canonical_name in REQUIRED_COLUMNS:
        for idx, norm in normalized_headers:
            if norm == canonical_name:
                col_map[field_key] = idx
                break

    # Pass 2: match after stripping parenthetical annotations, e.g. 电话(手机) / 电话（手机）
    for field_key, canonical_name in REQUIRED_COLUMNS:
        if field_key in col_map:
            continue
        for idx, norm in normalized_headers:
            if idx in col_map.values():
                continue
            if _header_base_name(norm) == canonical_name:
                col_map[field_key] = idx
                break

    missing = [
        canonical_name
        for field_key, canonical_name in REQUIRED_COLUMNS
        if field_key not in col_map
    ]
    return col_map, missing


def parse_roster_xlsx(file_bytes: bytes) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Parse and validate a roster .xlsx workbook in memory.

    Returns (parsed_rows, report). The report NEVER contains full phone numbers
    or ID card values.
    """
    if not file_bytes:
        raise AppError(ErrorCode.VALIDATION_FAILED, "上传的文件为空")

    bio = io.BytesIO(file_bytes)
    wb = None
    try:
        wb = openpyxl.load_workbook(bio, read_only=True, data_only=True)
    except (InvalidFileException, BadZipFile, KeyError, ValueError, OSError) as exc:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "无法解析上传的 Excel 文件，请确认格式为有效的 .xlsx",
        ) from exc

    try:
        if ROSTER_SHEET_NAME not in wb.sheetnames:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                f"工作表「{ROSTER_SHEET_NAME}」不存在",
            )

        ws = wb[ROSTER_SHEET_NAME]
        row_iter = ws.iter_rows(min_row=1, values_only=True)
        try:
            header_row = next(row_iter)
        except StopIteration:
            header_row = ()

        col_map, missing_headers = _resolve_header_map(header_row)
        blocking: list[dict[str, Any]] = []
        warnings: list[dict[str, Any]] = []
        board_values: dict[str, int] = {}

        if missing_headers:
            for col_name in missing_headers:
                blocking.append(
                    {
                        "row": 1,
                        "code": "HEADER_MISSING",
                        "message": f"缺少必要列：{col_name}",
                    }
                )
            report: dict[str, Any] = {
                "total": 0,
                "blocking": blocking,
                "warnings": warnings,
                "summary": {
                    "importable": 0,
                    "blocking_count": len(blocking),
                    "warning_count": 0,
                    "NO_PHONE": 0,
                    "TEST_ROW": 0,
                    "BOARD_UNKNOWN": 0,
                    "will_disable_on_replace": 0,
                    "will_disable_on_replace_include_test": 0,
                },
                "will_disable_on_replace": 0,
                "board_values": board_values,
            }
            return [], report

        # Strictly index ONLY the 9 mapped columns; ID card column is never read.
        idx_staff_no = col_map["staff_no"]
        idx_name = col_map["name"]
        idx_board_raw = col_map["board_raw"]
        idx_grade = col_map["grade"]
        idx_branch = col_map["branch"]
        idx_team = col_map["team"]
        idx_duty = col_map["duty"]
        idx_phone = col_map["phone"]
        idx_status = col_map["status"]
        selected_indices = (
            idx_staff_no,
            idx_name,
            idx_board_raw,
            idx_grade,
            idx_branch,
            idx_team,
            idx_duty,
            idx_phone,
            idx_status,
        )

        def _cell(row_tuple: tuple[object, ...], idx: int) -> object:
            return row_tuple[idx] if idx < len(row_tuple) else None

        parsed_rows: list[dict[str, Any]] = []
        seen_phones: dict[str, int] = {}
        no_phone_count = 0
        test_row_count = 0
        board_unknown_count = 0

        for row_num, raw_row in enumerate(row_iter, start=2):
            if raw_row is None:
                continue
            # Check emptiness using only mapped columns (never read unmapped/ID card columns)
            if all(
                _cell(raw_row, idx) is None or str(_cell(raw_row, idx)).strip() == ""
                for idx in selected_indices
            ):
                continue

            staff_no = normalize_cell_text(_cell(raw_row, idx_staff_no)) or None
            name = normalize_cell_text(_cell(raw_row, idx_name))
            board_raw = normalize_cell_text(_cell(raw_row, idx_board_raw))
            grade = normalize_cell_text(_cell(raw_row, idx_grade)) or None
            branch = normalize_cell_text(_cell(raw_row, idx_branch))
            team = normalize_cell_text(_cell(raw_row, idx_team)) or None
            duty = normalize_cell_text(_cell(raw_row, idx_duty)) or None
            phone_str = normalize_phone_cell(_cell(raw_row, idx_phone))
            status_raw = normalize_cell_text(_cell(raw_row, idx_status))

            # Required fields validation
            if not name:
                blocking.append(
                    {"row": row_num, "code": "REQUIRED_EMPTY", "message": "姓名不能为空"}
                )
            if not branch:
                blocking.append(
                    {"row": row_num, "code": "REQUIRED_EMPTY", "message": "分校不能为空"}
                )

            # Status mapping
            mapped_status: str | None = None
            if not status_raw:
                blocking.append(
                    {"row": row_num, "code": "REQUIRED_EMPTY", "message": "状态不能为空"}
                )
            else:
                mapped_status = map_status(status_raw)
                if mapped_status is None:
                    blocking.append(
                        {
                            "row": row_num,
                            "code": "STATUS_UNKNOWN",
                            "message": f"状态值无法识别：{status_raw}",
                        }
                    )

            # Phone validation (never emit full phone number into report messages)
            normalized_phone: str | None = None
            if not phone_str:
                no_phone_count += 1
                warnings.append(
                    {
                        "row": row_num,
                        "code": "NO_PHONE",
                        "message": "无手机号，导入后不可登录",
                    }
                )
            elif not is_valid_phone(phone_str):
                blocking.append(
                    {
                        "row": row_num,
                        "code": "PHONE_INVALID",
                        "message": "手机号格式不正确，需为 11 位中国大陆手机号",
                    }
                )
            else:
                normalized_phone = phone_str
                first_row = seen_phones.get(phone_str)
                if first_row is not None:
                    blocking.append(
                        {
                            "row": row_num,
                            "code": "PHONE_DUPLICATE",
                            "message": f"与第 {first_row} 行手机号重复",
                        }
                    )
                else:
                    seen_phones[phone_str] = row_num

            # Board mapping & statistics (never guess)
            board_values[board_raw] = board_values.get(board_raw, 0) + 1
            mapped_board = map_board(board_raw)
            if mapped_board is None:
                board_unknown_count += 1
                actual_label = board_raw if board_raw else "（空）"
                warnings.append(
                    {
                        "row": row_num,
                        "code": "BOARD_UNKNOWN",
                        "message": f"板型无法识别：{actual_label}",
                    }
                )

            # Suspected test account detection (R-11)
            is_test = bool(name and is_test_coach_name(name))
            if is_test:
                test_row_count += 1
                warnings.append(
                    {
                        "row": row_num,
                        "code": "TEST_ROW",
                        "message": f"疑似测试账号（{name}），默认不导入",
                    }
                )

            parsed_rows.append(
                {
                    "row": row_num,
                    "staff_no": staff_no,
                    "name": name,
                    "phone": normalized_phone,
                    "branch": branch,
                    "team": team,
                    "board_raw": board_raw or None,
                    "board": mapped_board,
                    "grade": grade,
                    "duty": duty,
                    "status": mapped_status,
                    "is_test_row": is_test,
                }
            )

        total = len(parsed_rows)
        importable = 0 if blocking else (total - test_row_count)

        report = {
            "total": total,
            "blocking": blocking,
            "warnings": warnings,
            "summary": {
                "importable": importable,
                "blocking_count": len(blocking),
                "warning_count": len(warnings),
                "NO_PHONE": no_phone_count,
                "TEST_ROW": test_row_count,
                "BOARD_UNKNOWN": board_unknown_count,
                "will_disable_on_replace": 0,
                "will_disable_on_replace_include_test": 0,
            },
            "will_disable_on_replace": 0,
            "board_values": board_values,
        }
        return parsed_rows, report
    finally:
        if wb is not None:
            wb.close()
        bio.close()


def _match_rows_to_existing_coaches(
    rows: Sequence[dict[str, Any]],
    existing_coaches: Sequence[Coach],
    *,
    phone_hmac_key: str,
) -> tuple[dict[int, Coach], set[int]]:
    """Match incoming roster rows to existing coaches per R-11 (two-pass).

    Pass 1: Match by phone_hmac (highest priority).
    Pass 2: Match remaining rows by (staff_no, name) where staff_no is non-empty.
    Returns (row_index -> matched Coach, set of matched Coach IDs).
    """
    by_phone: dict[bytes, Coach] = {}
    by_staff_no_name: dict[tuple[str, str], list[Coach]] = {}

    for coach in existing_coaches:
        if coach.phone_hmac is not None:
            by_phone[coach.phone_hmac] = coach
        if coach.staff_no:
            key = (coach.staff_no, coach.name)
            by_staff_no_name.setdefault(key, []).append(coach)

    matched_by_row: dict[int, Coach] = {}
    matched_ids: set[int] = set()

    # Pass 1: match by phone
    for idx, row in enumerate(rows):
        phone = row.get("phone")
        if not phone:
            continue
        digest = compute_phone_hmac(phone, phone_hmac_key)
        coach = by_phone.get(digest)
        if coach is not None and coach.id not in matched_ids:
            matched_by_row[idx] = coach
            matched_ids.add(coach.id)

    # Pass 2: match by staff_no + name
    for idx, row in enumerate(rows):
        if idx in matched_by_row:
            continue
        staff_no = row.get("staff_no")
        name = row.get("name")
        if not staff_no or not name:
            continue
        candidates = by_staff_no_name.get((staff_no, name))
        if not candidates:
            continue
        available = [c for c in candidates if c.id not in matched_ids]
        if not available:
            continue
        # Prefer a coach without a phone if incoming row has a phone, otherwise lowest id
        chosen = available[0]
        matched_by_row[idx] = chosen
        matched_ids.add(chosen.id)

    return matched_by_row, matched_ids


def _count_will_disable(
    rows: Sequence[dict[str, Any]],
    existing_coaches: Sequence[Coach],
    *,
    phone_hmac_key: str,
) -> int:
    _, matched_ids = _match_rows_to_existing_coaches(
        rows, existing_coaches, phone_hmac_key=phone_hmac_key
    )
    return sum(
        1
        for coach in existing_coaches
        if coach.status != "disabled" and coach.id not in matched_ids
    )


def expire_stale_import_batches(db: Session, *, now: datetime) -> int:
    """Expire previewed import batches older than 24 hours and clear payload_enc."""
    cutoff = now - IMPORT_BATCH_TTL
    result = db.execute(
        update(ImportBatch)
        .where(
            ImportBatch.status == "previewed",
            ImportBatch.created_at <= cutoff,
        )
        .values(status="expired", payload_enc=None)
    )
    return int(result.rowcount or 0)


def create_roster_preview_batch(
    db: Session,
    *,
    settings: Settings,
    admin_id: int,
    filename: str | None,
    file_bytes: bytes,
    now: datetime,
) -> ImportBatch:
    """Parse roster workbook, compute precheck report, and persist encrypted preview batch."""
    if len(file_bytes) > MAX_ROSTER_FILE_BYTES:
        raise AppError(ErrorCode.FILE_TOO_LARGE, "花名册文件不能超过 10 MB")

    parsed_rows, report = parse_roster_xlsx(file_bytes)

    # Calculate how many active/leave coaches would be disabled under mode='replace'
    if parsed_rows:
        existing_coaches = db.scalars(select(Coach).order_by(Coach.id.asc())).all()
        non_test_rows = [row for row in parsed_rows if not row["is_test_row"]]
        will_disable_default = _count_will_disable(
            non_test_rows, existing_coaches, phone_hmac_key=settings.phone_hmac_key
        )
        will_disable_all = _count_will_disable(
            parsed_rows, existing_coaches, phone_hmac_key=settings.phone_hmac_key
        )
        report["summary"]["will_disable_on_replace"] = will_disable_default
        report["summary"]["will_disable_on_replace_include_test"] = will_disable_all
        report["will_disable_on_replace"] = will_disable_default

    payload_bytes = json.dumps({"rows": parsed_rows}, ensure_ascii=False).encode("utf-8")
    payload_enc = encrypt_bytes(payload_bytes, settings.data_enc_key_bytes)

    expire_stale_import_batches(db, now=now)

    batch = ImportBatch(
        kind="roster",
        filename=_sanitize_filename(filename),
        payload_enc=payload_enc,
        report=report,
        status="previewed",
        created_by=admin_id,
        created_at=now,
    )
    db.add(batch)
    db.commit()
    db.refresh(batch)
    return batch


def _is_phone_unique_violation(exc: IntegrityError) -> bool:
    orig = exc.orig
    if orig is None:
        return False
    diag = getattr(orig, "diag", None)
    constraint_name = getattr(diag, "constraint_name", None) or ""
    if "phone_hmac" in constraint_name:
        return True
    return "coaches_phone_hmac_key" in str(orig)


def commit_roster_batch(
    db: Session,
    *,
    settings: Settings,
    batch: ImportBatch,
    mode: str,
    include_test_rows: bool,
    admin_id: int,
    client_ip: str,
    now: datetime,
) -> dict[str, int]:
    """Commit a locked, validated roster ImportBatch inside a single transaction.

    The caller MUST have locked `batch` with FOR UPDATE and verified it is
    previewed, unexpired, and has no blocking errors.
    """
    if mode not in VALID_IMPORT_MODES:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "导入模式必须为 replace 或 update",
            details={"fields": [{"field": "mode", "reason": "必须为 replace 或 update"}]},
        )

    if batch.payload_enc is None:
        raise AppError(ErrorCode.INVALID_STATE, "导入批次缺少原始数据，请重新上传预检")

    try:
        raw_payload = decrypt_bytes(batch.payload_enc, settings.data_enc_key_bytes)
        parsed = json.loads(raw_payload.decode("utf-8"))
        all_rows: list[dict[str, Any]] = parsed["rows"]
    except (ValueError, KeyError, json.JSONDecodeError) as exc:
        raise AppError(ErrorCode.INVALID_STATE, "导入批次数据已损坏，请重新上传预检") from exc

    # Re-validate phone format & uniqueness across payload before writing anything
    seen_payload_phones: set[str] = set()
    for row in all_rows:
        phone = row.get("phone")
        if phone is not None:
            if not isinstance(phone, str) or not is_valid_phone(phone):
                raise AppError(ErrorCode.IMPORT_BLOCKED, "预检数据包含无效手机号，请重新预检")
            if phone in seen_payload_phones:
                raise AppError(ErrorCode.IMPORT_BLOCKED, "预检数据包含重复手机号，请重新预检")
            seen_payload_phones.add(phone)

    rows_to_apply: list[dict[str, Any]] = []
    skipped_test_rows = 0
    for row in all_rows:
        if row.get("is_test_row") and not include_test_rows:
            skipped_test_rows += 1
            continue
        rows_to_apply.append(row)

    # Lock all existing coaches in deterministic id order to serialize concurrent commits
    existing_coaches = db.scalars(
        select(Coach).order_by(Coach.id.asc()).with_for_update()
    ).all()

    matched_by_row, matched_ids = _match_rows_to_existing_coaches(
        rows_to_apply,
        existing_coaches,
        phone_hmac_key=settings.phone_hmac_key,
    )

    # Re-validate DB-level phone uniqueness: no unmatched coach in DB can hold a phone
    # being assigned to a different matched or new coach.
    unmatched_db_phones: set[bytes] = {
        coach.phone_hmac
        for coach in existing_coaches
        if coach.phone_hmac is not None and coach.id not in matched_ids
    }
    target_phones_in_batch: set[bytes] = set()
    for idx, row in enumerate(rows_to_apply):
        phone = row.get("phone")
        if not phone:
            continue
        digest = compute_phone_hmac(phone, settings.phone_hmac_key)
        if digest in target_phones_in_batch or digest in unmatched_db_phones:
            raise AppError(ErrorCode.IMPORT_BLOCKED, "手机号唯一性校验未通过，请重新预检")
        target_phones_in_batch.add(digest)

    created_count = 0
    updated_count = 0
    unchanged_count = 0
    disabled_count = 0
    coach_ids_to_revoke: list[int] = []

    for idx, row in enumerate(rows_to_apply):
        phone: str | None = row.get("phone")
        phone_hmac = (
            compute_phone_hmac(phone, settings.phone_hmac_key) if phone is not None else None
        )
        staff_no: str | None = row.get("staff_no")
        name: str = row["name"]
        branch: str = row["branch"]
        team: str | None = row.get("team")
        board_raw: str | None = row.get("board_raw")
        board: str | None = row.get("board")
        grade: str | None = row.get("grade")
        duty: str | None = row.get("duty")
        status_val: str = row["status"]

        matched = matched_by_row.get(idx)
        if matched is None:
            new_coach = Coach(
                staff_no=staff_no,
                name=name,
                phone_hmac=phone_hmac,
                phone_enc=(
                    encrypt_phone(phone, settings.data_enc_key_bytes)
                    if phone is not None
                    else None
                ),
                phone_last4=phone[-4:] if phone is not None else None,
                branch=branch,
                team=team,
                board_raw=board_raw,
                board=board,
                grade=grade,
                duty=duty,
                status=status_val,
                pin_hash=None,
                pin_must_change=True,
                created_at=now,
                updated_at=now,
            )
            db.add(new_coach)
            created_count += 1
        else:
            changed = False
            if matched.staff_no != staff_no:
                matched.staff_no = staff_no
                changed = True
            if matched.name != name:
                matched.name = name
                changed = True
            # Update phone only if incoming row supplies one; preserve PIN and history
            if phone is not None and matched.phone_hmac != phone_hmac:
                matched.phone_hmac = phone_hmac
                matched.phone_enc = encrypt_phone(phone, settings.data_enc_key_bytes)
                matched.phone_last4 = phone[-4:]
                changed = True
            if matched.branch != branch:
                matched.branch = branch
                changed = True
            if matched.team != team:
                matched.team = team
                changed = True
            if matched.board_raw != board_raw:
                matched.board_raw = board_raw
                changed = True
            if matched.board != board:
                matched.board = board
                changed = True
            if matched.grade != grade:
                matched.grade = grade
                changed = True
            if matched.duty != duty:
                matched.duty = duty
                changed = True
            if matched.status != status_val:
                matched.status = status_val
                changed = True
                if status_val == "disabled":
                    coach_ids_to_revoke.append(matched.id)

            if changed:
                matched.updated_at = now
                updated_count += 1
            else:
                unchanged_count += 1

    # R-11: mode='replace' disables absent coaches (never deletes) and revokes their sessions
    if mode == "replace":
        for coach in existing_coaches:
            if coach.id not in matched_ids:
                if coach.status != "disabled":
                    coach.status = "disabled"
                    coach.updated_at = now
                    disabled_count += 1
                coach_ids_to_revoke.append(coach.id)

    if coach_ids_to_revoke:
        revoke_coach_sessions(
            db,
            coach_ids=coach_ids_to_revoke,
            reason="disabled",
            now=now,
        )

    batch.status = "committed"
    batch.payload_enc = None
    batch.committed_at = now

    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        if _is_phone_unique_violation(exc):
            raise AppError(
                ErrorCode.IMPORT_BLOCKED, "手机号唯一性冲突，导入已中止，请重新预检"
            ) from exc
        raise

    skipped_count = skipped_test_rows + unchanged_count

    write_audit(
        db,
        actor_type="admin",
        actor_id=admin_id,
        action="import.commit",
        target_type="import_batch",
        target_id=batch.id,
        detail={
            "kind": "roster",
            "filename": batch.filename,
            "mode": mode,
            "include_test_rows": include_test_rows,
            "created": created_count,
            "updated": updated_count,
            "disabled": disabled_count,
            "skipped": skipped_count,
        },
        ip=client_ip,
        at=now,
    )
    db.commit()

    return {
        "created": created_count,
        "updated": updated_count,
        "disabled": disabled_count,
        "skipped": skipped_count,
    }
