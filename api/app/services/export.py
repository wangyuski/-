"""Unified in-memory Excel (.xlsx) export builder with formula-injection protection (api.md §6).

All Excel exports across the application MUST use this module so that:
- Workbooks are generated strictly in memory (never written to disk).
- Row 1 always records exporter, export timestamp (Asia/Shanghai), and scope.
- String cells are stored as explicit text, and any text starting with formula-trigger
  characters (=, +, -, @, tab, CR — even after leading whitespace) is neutralized with
  text data_type='s', number_format='@', and quotePrefix=True so Excel/Calc never
  evaluates it as a formula.
"""

from __future__ import annotations

import io
import re
from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from urllib.parse import quote

import openpyxl
from fastapi import Response
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE, Cell
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.errors import AppError, ErrorCode
from app.models import AdminUser, Course
from app.services.audit import write_audit
from app.services.crypto import decrypt_phone, mask_encrypted_phone, mask_phone
from app.services.exam_finish import POINTS_PER_QUESTION
from app.services.exam_void import AdminExamFilters, build_admin_exams_query
from app.services.roster import compute_coach_login_state, is_valid_phone
from app.services.scope import format_scope_label
from app.services.stats import (
    AdminCoachFilters,
    UnqualifiedFilters,
    build_admin_coaches_query,
    build_unqualified_query,
)

XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
SHANGHAI_TZ = timezone(timedelta(hours=8))

_FORMULA_PREFIX_CHARS = ("=", "+", "-", "@")
_FORMULA_LEADING_CTRL = ("\t", "\r")
_INVALID_SHEET_CHARS_RE = re.compile(r"[:\\/?*\[\]]")
_INVALID_FILENAME_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')


def format_export_timestamp(dt: datetime) -> str:
    """Format a datetime as Asia/Shanghai local time (YYYY-MM-DD HH:MM:SS)."""
    if dt.tzinfo is None:
        aware = dt.replace(tzinfo=timezone.utc)
    else:
        aware = dt
    return aware.astimezone(SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M:%S")


def sanitize_excel_text(text: str) -> str:
    """Strip XML 1.0 illegal control characters that openpyxl cannot serialize."""
    if not text:
        return ""
    return ILLEGAL_CHARACTERS_RE.sub("", text)


def is_formula_injection_risk(text: str) -> bool:
    """Return True if text could be interpreted as a spreadsheet formula (api.md §6)."""
    if not text:
        return False
    if text[0] in _FORMULA_PREFIX_CHARS or text[0] in _FORMULA_LEADING_CTRL:
        return True
    stripped = text.lstrip(" \t\r\n")
    return bool(stripped) and stripped[0] in _FORMULA_PREFIX_CHARS


def _sanitize_sheet_name(name: str) -> str:
    cleaned = _INVALID_SHEET_CHARS_RE.sub("_", (name or "").strip())
    cleaned = cleaned[:31].strip()
    return cleaned or "导出"


def _estimate_display_width(value: Any) -> int:
    if value is None:
        return 0
    text = str(value)
    width = 0
    for ch in text:
        width += 2 if ord(ch) > 127 else 1
    return width


def _write_safe_cell(cell: Cell, value: Any) -> int:
    """Write a value safely to an openpyxl cell and return its estimated display width."""
    if value is None:
        cell.value = None
        return 0

    if isinstance(value, bool):
        text = "是" if value else "否"
        cell.value = text
        cell.data_type = "s"
        cell.number_format = "@"
        return _estimate_display_width(text)

    if isinstance(value, (int, float, Decimal)):
        cell.value = value
        return _estimate_display_width(value)

    if isinstance(value, datetime):
        text = format_export_timestamp(value)
        cell.value = text
        cell.data_type = "s"
        cell.number_format = "@"
        return _estimate_display_width(text)

    text = sanitize_excel_text(str(value))
    cell.value = text
    # Force explicit pure-text storage so strings starting with '=' are NEVER
    # stored as OOXML formula cells (<f>), and leading zeros (e.g. PINs, last4)
    # are preserved verbatim.
    cell.data_type = "s"
    cell.number_format = "@"
    if is_formula_injection_risk(text):
        cell.quotePrefix = True
    return _estimate_display_width(text)


def format_export_info_line(
    *,
    exporter: str,
    exported_at: datetime,
    scope: str,
    extra_info: str | None = None,
) -> str:
    """Build the standardized Row 1 metadata string required by api.md §6."""
    clean_exporter = sanitize_excel_text(exporter.strip()) or "系统"
    clean_scope = sanitize_excel_text(scope.strip()) or "全校"
    time_str = format_export_timestamp(exported_at)
    parts = [
        f"导出人：{clean_exporter}",
        f"导出时间：{time_str}",
        f"范围：{clean_scope}",
    ]
    if extra_info and extra_info.strip():
        parts.append(sanitize_excel_text(extra_info.strip()))
    return " | ".join(parts)


def build_xlsx(
    *,
    sheet_name: str,
    headers: Sequence[str],
    rows: Iterable[Sequence[Any]],
    exporter: str,
    exported_at: datetime,
    scope: str,
    extra_info: str | None = None,
) -> bytes:
    """Build an .xlsx workbook strictly in memory and return raw bytes.

    Layout:
      - Row 1: Export metadata (导出人、导出时间、范围) merged across table columns.
      - Row 2: Column headers.
      - Row 3+: Data rows, with formula-injection neutralization on all string cells.
    """
    if not headers:
        raise ValueError("headers must not be empty")

    wb = openpyxl.Workbook()
    bio = io.BytesIO()
    try:
        ws = wb.active
        assert ws is not None
        ws.title = _sanitize_sheet_name(sheet_name)

        col_count = len(headers)
        col_widths = [10] * col_count

        # Row 1: Export info metadata line (api.md §6)
        info_text = format_export_info_line(
            exporter=exporter,
            exported_at=exported_at,
            scope=scope,
            extra_info=extra_info,
        )
        info_cell = ws.cell(row=1, column=1)
        _write_safe_cell(info_cell, info_text)
        info_cell.font = Font(size=10, color="4B5563")
        info_cell.alignment = Alignment(vertical="center")
        if col_count > 1:
            ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=col_count)
        ws.row_dimensions[1].height = 22

        # Row 2: Table column headers
        header_font = Font(bold=True, size=11, color="111827")
        header_fill = PatternFill(start_color="F3F4F6", end_color="F3F4F6", fill_type="solid")
        header_align = Alignment(vertical="center")
        for col_idx, header in enumerate(headers, start=1):
            cell = ws.cell(row=2, column=col_idx)
            w = _write_safe_cell(cell, header)
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = header_align
            col_widths[col_idx - 1] = max(col_widths[col_idx - 1], w + 4)
        ws.row_dimensions[2].height = 22

        # Row 3+: Data rows
        for row_idx, row_values in enumerate(rows, start=3):
            for col_idx in range(1, col_count + 1):
                val = row_values[col_idx - 1] if (col_idx - 1) < len(row_values) else None
                cell = ws.cell(row=row_idx, column=col_idx)
                w = _write_safe_cell(cell, val)
                col_widths[col_idx - 1] = max(col_widths[col_idx - 1], w + 3)

        for col_idx, width in enumerate(col_widths, start=1):
            ws.column_dimensions[get_column_letter(col_idx)].width = min(max(width, 10), 50)

        ws.freeze_panes = "A3"
        wb.save(bio)
        return bio.getvalue()
    finally:
        wb.close()
        bio.close()


def sanitize_download_filename(filename: str, fallback: str = "export.xlsx") -> str:
    """Clean a download filename so it contains no path separators or control characters."""
    cleaned = _INVALID_FILENAME_CHARS_RE.sub("-", (filename or "").strip()).strip(" .")
    if not cleaned:
        return fallback
    if not cleaned.lower().endswith(".xlsx"):
        cleaned = f"{cleaned}.xlsx"
    return cleaned


def build_xlsx_response(
    content: bytes,
    *,
    filename: str,
    ascii_fallback: str = "export.xlsx",
) -> Response:
    """Return an HTTP response streaming in-memory .xlsx bytes with no-store headers."""
    safe_utf8 = sanitize_download_filename(filename, fallback=ascii_fallback)
    safe_ascii = sanitize_download_filename(ascii_fallback, fallback="export.xlsx")
    # Ensure ascii fallback contains only safe ASCII characters for legacy clients
    safe_ascii = "".join(ch if 32 < ord(ch) < 127 and ch not in {'"', ";"} else "_" for ch in safe_ascii)
    if not safe_ascii.lower().endswith(".xlsx"):
        safe_ascii = "export.xlsx"

    encoded_utf8 = quote(safe_utf8, safe="")
    content_disposition = f'attachment; filename="{safe_ascii}"; filename*=UTF-8\'\'{encoded_utf8}'

    return Response(
        content=content,
        media_type=XLSX_MEDIA_TYPE,
        headers={
            "Content-Disposition": content_disposition,
            "Cache-Control": "no-store",
            "Pragma": "no-cache",
            "X-Content-Type-Options": "nosniff",
        },
    )


# ========== T-18 Domain Excel Exports (R-08, R-09, api.md §6-7) ==========

COACHES_EXPORT_SHEET_NAME = "教练名单"
COACHES_EXPORT_HEADERS: tuple[str, ...] = (
    "编号",
    "姓名",
    "手机号",
    "分校",
    "队伍",
    "板型",
    "计提等级",
    "职务",
    "状态",
    "登录状态",
)

EXAMS_EXPORT_SHEET_NAME = "考试成绩"
EXAMS_EXPORT_HEADERS: tuple[str, ...] = (
    "考试ID",
    "课程",
    "编号",
    "姓名",
    "手机号",
    "分校",
    "队伍",
    "轮次",
    "考试次数",
    "答对题数",
    "总题数",
    "得分",
    "满分",
    "正确率(%)",
    "及格线(%)",
    "是否及格",
    "交卷方式",
    "切屏次数",
    "交卷时间",
    "是否作废",
    "作废原因",
)

UNQUALIFIED_EXPORT_SHEET_NAME = "未达标名单"
UNQUALIFIED_EXPORT_HEADERS: tuple[str, ...] = (
    "编号",
    "姓名",
    "手机号",
    "分校",
    "队伍",
    "当前状态",
    "最高分(%)",
    "已考次数",
)

_BOARD_LABELS: dict[str, str] = {
    "snowboard": "单板",
    "ski": "双板",
    "both": "双修",
}

_STATUS_LABELS: dict[str, str] = {
    "active": "在岗可约",
    "leave": "请假",
    "disabled": "停用",
}

_LOGIN_STATE_LABELS: dict[str, str] = {
    "ok": "正常",
    "no_phone": "待补全·不可登录",
    "disabled": "已停用",
    "no_pin": "待发PIN",
}

_STAGE_LABELS: dict[str, str] = {
    "learning": "学习中",
    "exam_ready": "可以考试",
    "in_exam": "考试中",
    "relearning": "需要重学",
}

_SUBMIT_REASON_LABELS: dict[str, str] = {
    "manual": "手动交卷",
    "timeout": "超时自动交卷",
    "switch": "切屏自动交卷",
}


def enforce_full_phone_permission(admin: AdminUser, full_phone: bool) -> None:
    """Enforce R-09: only top-level admin may export unmasked phone numbers (never silently downgrade)."""
    if full_phone and admin.role != "admin":
        raise AppError(ErrorCode.FORBIDDEN, "只有管理员可以导出完整手机号")


def format_export_phone(
    phone_enc: bytes | None,
    *,
    full_phone: bool,
    data_enc_key_bytes: bytes,
) -> str:
    """Format an encrypted coach phone number as full (admin only) or R-09 masked text."""
    if phone_enc is None:
        return ""
    if full_phone:
        return decrypt_phone(phone_enc, data_enc_key_bytes)
    return mask_encrypted_phone(phone_enc, data_enc_key_bytes) or ""


def exporter_label(admin: AdminUser) -> str:
    """Format exporter identity for Row 1 metadata."""
    display = (admin.display_name or "").strip()
    if display and display != admin.username:
        return f"{display}（{admin.username}）"
    return display or admin.username


def _sanitize_filter_q(q: str | None) -> str | None:
    if q is None:
        return None
    cleaned = q.strip()
    if not cleaned:
        return None
    if is_valid_phone(cleaned):
        return mask_phone(cleaned)
    return cleaned


def _format_filename_parts(scope_label: str, now: datetime) -> tuple[str, str]:
    ts_part = now.astimezone(SHANGHAI_TZ).strftime("%Y%m%d-%H%M%S")
    scope_part = scope_label.replace(" / ", "-").replace("/", "-")
    return scope_part, ts_part


def _record_export_audit(
    db: Session,
    *,
    admin: AdminUser,
    export_kind: str,
    scope_label: str,
    filters: dict[str, Any],
    row_count: int,
    full_phone: bool,
    client_ip: str,
    now: datetime,
) -> None:
    """Write mandatory `export.download` audit entry (R-09, api.md §7)."""
    write_audit(
        db,
        actor_type="admin",
        actor_id=admin.id,
        action="export.download",
        target_type="export",
        target_id=export_kind,
        detail={
            "export_kind": export_kind,
            "scope": scope_label,
            "filters": filters,
            "row_count": row_count,
            "full_phone": bool(full_phone),
        },
        ip=client_ip,
        at=now,
    )


def export_coaches_xlsx(
    db: Session,
    *,
    settings: Settings,
    admin: AdminUser,
    filters: AdminCoachFilters,
    full_phone: bool,
    client_ip: str,
    now: datetime,
) -> tuple[bytes, str]:
    """Export filtered, R-08 scoped coach list as in-memory .xlsx and audit `export.download`."""
    enforce_full_phone_permission(admin, full_phone)

    _, list_stmt = build_admin_coaches_query(
        admin,
        filters=filters,
        phone_hmac_key=settings.phone_hmac_key,
    )
    coaches = list(db.scalars(list_stmt).all())

    rows: list[tuple[Any, ...]] = []
    for coach in coaches:
        board_text = _BOARD_LABELS.get(coach.board, "") if coach.board else (coach.board_raw or "")
        login_state = compute_coach_login_state(coach)
        rows.append(
            (
                coach.staff_no or "",
                coach.name,
                format_export_phone(
                    coach.phone_enc,
                    full_phone=full_phone,
                    data_enc_key_bytes=settings.data_enc_key_bytes,
                ),
                coach.branch,
                coach.team or "",
                board_text,
                coach.grade or "",
                coach.duty or "",
                _STATUS_LABELS.get(coach.status, coach.status),
                _LOGIN_STATE_LABELS.get(login_state, login_state),
            )
        )

    scope_label = format_scope_label(admin, req_branch=filters.branch, req_team=filters.team)
    extra_parts = [f"共 {len(rows)} 条"]
    if full_phone:
        extra_parts.append("含完整手机号")

    xlsx_bytes = build_xlsx(
        sheet_name=COACHES_EXPORT_SHEET_NAME,
        headers=COACHES_EXPORT_HEADERS,
        rows=rows,
        exporter=exporter_label(admin),
        exported_at=now,
        scope=scope_label,
        extra_info=" | ".join(extra_parts),
    )

    _record_export_audit(
        db,
        admin=admin,
        export_kind="coaches",
        scope_label=scope_label,
        filters={
            "branch": filters.branch,
            "team": filters.team,
            "board": filters.board,
            "status": filters.status,
            "login_state": filters.login_state,
            "q": _sanitize_filter_q(filters.q),
        },
        row_count=len(rows),
        full_phone=full_phone,
        client_ip=client_ip,
        now=now,
    )
    db.commit()

    scope_part, ts_part = _format_filename_parts(scope_label, now)
    return xlsx_bytes, f"教练名单-{scope_part}-{ts_part}.xlsx"


def export_exams_xlsx(
    db: Session,
    *,
    settings: Settings,
    admin: AdminUser,
    filters: AdminExamFilters,
    full_phone: bool,
    client_ip: str,
    now: datetime,
) -> tuple[bytes, str]:
    """Export filtered, R-08 scoped exams list as in-memory .xlsx and audit `export.download`."""
    enforce_full_phone_permission(admin, full_phone)

    _, list_stmt = build_admin_exams_query(
        admin,
        filters=filters,
        phone_hmac_key=settings.phone_hmac_key,
    )
    db_rows = db.execute(list_stmt).all()

    rows: list[tuple[Any, ...]] = []
    for exam, coach, course, _voided_by_name in db_rows:
        correct_count = int(exam.correct_count) if exam.correct_count is not None else None
        total_count = int(exam.total_count)
        points = correct_count * POINTS_PER_QUESTION if correct_count is not None else None
        full_points = total_count * POINTS_PER_QUESTION
        score_pct = float(exam.score_pct) if exam.score_pct is not None else None
        submit_label = (
            _SUBMIT_REASON_LABELS.get(exam.submit_reason, exam.submit_reason)
            if exam.submit_reason is not None
            else ""
        )
        rows.append(
            (
                int(exam.id),
                course.name,
                coach.staff_no or "",
                coach.name,
                format_export_phone(
                    coach.phone_enc,
                    full_phone=full_phone,
                    data_enc_key_bytes=settings.data_enc_key_bytes,
                ),
                coach.branch,
                coach.team or "",
                int(exam.round),
                int(exam.attempt_no),
                correct_count,
                total_count,
                points,
                full_points,
                score_pct,
                int(exam.pass_pct),
                exam.passed,
                submit_label,
                int(exam.leave_count),
                exam.submitted_at,
                exam.voided_at is not None,
                exam.void_reason or "",
            )
        )

    scope_label = format_scope_label(admin, req_branch=filters.branch, req_team=filters.team)
    extra_parts = [f"共 {len(rows)} 条"]
    if full_phone:
        extra_parts.append("含完整手机号")

    xlsx_bytes = build_xlsx(
        sheet_name=EXAMS_EXPORT_SHEET_NAME,
        headers=EXAMS_EXPORT_HEADERS,
        rows=rows,
        exporter=exporter_label(admin),
        exported_at=now,
        scope=scope_label,
        extra_info=" | ".join(extra_parts),
    )

    _record_export_audit(
        db,
        admin=admin,
        export_kind="exams",
        scope_label=scope_label,
        filters={
            "course_id": filters.course_id,
            "branch": filters.branch,
            "team": filters.team,
            "passed": filters.passed,
            "submit_reason": filters.submit_reason,
            "voided": filters.voided,
            "include_voided": filters.include_voided,
            "from": filters.from_at,
            "to": filters.to_at,
            "q": _sanitize_filter_q(filters.q),
        },
        row_count=len(rows),
        full_phone=full_phone,
        client_ip=client_ip,
        now=now,
    )
    db.commit()

    scope_part, ts_part = _format_filename_parts(scope_label, now)
    return xlsx_bytes, f"考试成绩-{scope_part}-{ts_part}.xlsx"


def export_unqualified_xlsx(
    db: Session,
    *,
    settings: Settings,
    admin: AdminUser,
    filters: UnqualifiedFilters,
    full_phone: bool,
    client_ip: str,
    now: datetime,
) -> tuple[bytes, str]:
    """Export R-08 scoped unqualified coaches for a course as in-memory .xlsx and audit."""
    enforce_full_phone_permission(admin, full_phone)

    course = db.scalar(select(Course).where(Course.id == filters.course_id))
    if course is None:
        raise AppError(ErrorCode.NOT_FOUND, "课程不存在")

    _, list_stmt = build_unqualified_query(
        admin,
        filters=filters,
        phone_hmac_key=settings.phone_hmac_key,
    )
    db_rows = db.execute(list_stmt).all()

    rows: list[tuple[Any, ...]] = []
    for coach, stage, best_pct, attempts in db_rows:
        stage_str = str(stage)
        rows.append(
            (
                coach.staff_no or "",
                coach.name,
                format_export_phone(
                    coach.phone_enc,
                    full_phone=full_phone,
                    data_enc_key_bytes=settings.data_enc_key_bytes,
                ),
                coach.branch,
                coach.team or "",
                _STAGE_LABELS.get(stage_str, stage_str),
                float(best_pct) if best_pct is not None else None,
                int(attempts or 0),
            )
        )

    scope_label = format_scope_label(admin, req_branch=filters.branch, req_team=filters.team)
    extra_parts = [f"课程：{course.name}", f"共 {len(rows)} 人"]
    if full_phone:
        extra_parts.append("含完整手机号")

    xlsx_bytes = build_xlsx(
        sheet_name=UNQUALIFIED_EXPORT_SHEET_NAME,
        headers=UNQUALIFIED_EXPORT_HEADERS,
        rows=rows,
        exporter=exporter_label(admin),
        exported_at=now,
        scope=scope_label,
        extra_info=" | ".join(extra_parts),
    )

    _record_export_audit(
        db,
        admin=admin,
        export_kind="unqualified",
        scope_label=scope_label,
        filters={
            "course_id": int(course.id),
            "course_name": course.name,
            "branch": filters.branch,
            "team": filters.team,
            "stage": filters.stage,
            "q": _sanitize_filter_q(filters.q),
        },
        row_count=len(rows),
        full_phone=full_phone,
        client_ip=client_ip,
        now=now,
    )
    db.commit()

    scope_part, ts_part = _format_filename_parts(scope_label, now)
    return xlsx_bytes, f"未达标名单-{course.name}-{scope_part}-{ts_part}.xlsx"
