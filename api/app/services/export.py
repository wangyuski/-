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
