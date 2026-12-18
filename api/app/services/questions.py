"""Question bank Excel template, precheck/import service, and R-25..R-29/R-45 validation."""

from __future__ import annotations

import io
import json
import re
import unicodedata
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any
from zipfile import BadZipFile

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.utils.exceptions import InvalidFileException
from openpyxl.worksheet.datavalidation import DataValidation
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import Settings
from app.errors import AppError, ErrorCode
from app.models import Course, CourseCategory, ImportBatch, Question
from app.services.audit import write_audit
from app.services.course_rules import (
    enforce_published_course_rules,
    get_or_create_app_settings,
)
from app.services.crypto import decrypt_bytes, encrypt_bytes
from app.services.roster import (
    expire_stale_import_batches,
    normalize_cell_text,
)

QUESTIONS_SHEET_NAME = "题库"
_REF_SHEET_NAME = "选项参考"
MAX_QUESTIONS_FILE_BYTES = 10 * 1024 * 1024  # 10 MB

OPTION_KEYS: tuple[str, ...] = ("A", "B", "C", "D", "E", "F")
OPTION_KEY_SET = frozenset(OPTION_KEYS)
VALID_QUESTION_TYPES = frozenset({"single", "multiple", "judge"})
VALID_QUESTION_STATUSES = frozenset({"pending_review", "active", "inactive"})

TYPE_LABEL_TO_CODE: dict[str, str] = {
    "单选": "single",
    "多选": "multiple",
    "判断": "judge",
}
TYPE_CODE_TO_LABEL: dict[str, str] = {v: k for k, v in TYPE_LABEL_TO_CODE.items()}

JUDGE_ANSWER_MAP: dict[str, str] = {
    "对": "A",
    "错": "B",
}

JUDGE_FIXED_OPTIONS: list[dict[str, str]] = [
    {"key": "A", "text": "对"},
    {"key": "B", "text": "错"},
]

TEMPLATE_HEADERS: tuple[str, ...] = (
    "课程名称",
    "题型",
    "题干",
    "选项A",
    "选项B",
    "选项C",
    "选项D",
    "选项E",
    "选项F",
    "答案",
    "类别",
    "解析",
    "来源题号",
    "备注",
)

REQUIRED_TEMPLATE_HEADERS: tuple[str, ...] = (
    "课程名称",
    "题型",
    "题干",
    "选项A",
    "选项B",
    "答案",
    "类别",
)

_OPTION_HEADER_MAP: dict[str, str] = {
    f"选项{key}": f"opt_{key.lower()}" for key in OPTION_KEYS
}

_HEADER_TO_FIELD: dict[str, str] = {
    "课程名称": "course_name",
    "题型": "type",
    "题干": "stem",
    **_OPTION_HEADER_MAP,
    "答案": "answer",
    "类别": "category_name",
    "解析": "analysis",
    "来源题号": "source_ref",
    "备注": "note",
}

_FULLWIDTH_LETTER_TRANS = str.maketrans("ＡＢＣＤＥＦａｂｃｄｅｆ", "ABCDEFabcdef")
_OPTION_HEADER_RE = re.compile(r"^选项\s*([A-Fa-f])$")
_WORD_EXTENSIONS = frozenset({".doc", ".docx"})


def _sanitize_filename(filename: str | None) -> str:
    if not filename:
        return "questions.xlsx"
    clean = Path(filename.replace("\\", "/")).name.strip()
    return clean if clean else "questions.xlsx"


def _normalize_question_header(raw: object) -> str:
    if raw is None:
        return ""
    text = str(raw).strip().translate(_FULLWIDTH_LETTER_TRANS)
    m = _OPTION_HEADER_RE.match(text)
    if m:
        return f"选项{m.group(1).upper()}"
    return text


def normalize_stem(stem: str) -> str:
    """Normalize question stem for conflict/duplicate comparison (R-27).

    Strips all whitespace and all Unicode punctuation, then casefolds.
    """
    chars: list[str] = []
    for ch in stem:
        if ch.isspace():
            continue
        cat = unicodedata.category(ch)
        if cat.startswith("P") or cat.startswith("Z"):
            continue
        chars.append(ch)
    return "".join(chars).casefold()


def answer_option_texts(
    options: Sequence[Mapping[str, Any]],
    answer: Sequence[str],
) -> frozenset[str]:
    """Return the set of stripped option texts corresponding to the answer keys (R-27)."""
    opt_map = {str(o["key"]).strip().upper(): str(o["text"]).strip() for o in options}
    return frozenset(opt_map.get(str(k).strip().upper(), "") for k in answer)


def format_answer_description(
    options: Sequence[Mapping[str, Any]],
    answer: Sequence[str],
) -> str:
    """Format answer keys along with their option texts for human-readable conflict reports."""
    opt_map = {str(o["key"]).strip().upper(): str(o["text"]).strip() for o in options}
    parts: list[str] = []
    for key in sorted(str(k).strip().upper() for k in answer):
        text = opt_map.get(key, "")
        parts.append(f"{key}({text})" if text else key)
    return "、".join(parts)


def validate_question_content(
    *,
    q_type: str,
    stem: str,
    options: Sequence[Mapping[str, Any]],
    answer: Sequence[str],
) -> tuple[str, str, list[dict[str, str]], list[str]]:
    """Validate and normalize question fields per R-25 and DB check constraints.

    Raises 400 VALIDATION_FAILED with structured field reasons on any violation.
    """
    fields_err: list[dict[str, str]] = []

    clean_type = q_type.strip() if isinstance(q_type, str) else ""
    if clean_type not in VALID_QUESTION_TYPES:
        fields_err.append(
            {"field": "type", "reason": "题型必须为 single、multiple 或 judge"}
        )

    clean_stem = stem.strip() if isinstance(stem, str) else ""
    if not clean_stem:
        fields_err.append({"field": "stem", "reason": "题干不能为空"})

    if fields_err:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "题目字段校验失败",
            details={"fields": fields_err},
        )

    # Validate options
    normalized_options: list[dict[str, str]] = []
    if clean_type == "judge":
        if len(options) != 2:
            fields_err.append(
                {"field": "options", "reason": "判断题选项固定为 A=对、B=错"}
            )
        else:
            parsed_judge: list[dict[str, str]] = []
            for item in options:
                k = str(item.get("key", "")).strip().upper()
                t = str(item.get("text", "")).strip()
                parsed_judge.append({"key": k, "text": t})
            if parsed_judge != JUDGE_FIXED_OPTIONS:
                fields_err.append(
                    {"field": "options", "reason": "判断题选项固定为 A=对、B=错"}
                )
            else:
                normalized_options = [dict(o) for o in JUDGE_FIXED_OPTIONS]
    else:
        if not (2 <= len(options) <= 6):
            fields_err.append(
                {"field": "options", "reason": "选项数量必须在 2 到 6 个之间"}
            )
        else:
            expected_keys = list(OPTION_KEYS[: len(options)])
            seen_keys: list[str] = []
            for idx, item in enumerate(options):
                k = str(item.get("key", "")).strip().upper()
                t = str(item.get("text", "")).strip()
                seen_keys.append(k)
                if not t:
                    fields_err.append(
                        {"field": f"options.{idx}.text", "reason": f"选项 {k or idx + 1} 内容不能为空"}
                    )
                normalized_options.append({"key": k, "text": t})
            if seen_keys != expected_keys:
                fields_err.append(
                    {
                        "field": "options",
                        "reason": f"选项键必须从 A 起连续排列（期望 {','.join(expected_keys)}）",
                    }
                )

    # Validate answer
    normalized_answer: list[str] = []
    if not isinstance(answer, (list, tuple)) or len(answer) == 0:
        fields_err.append({"field": "answer", "reason": "答案不能为空"})
    else:
        seen_ans: set[str] = set()
        raw_ans: list[str] = []
        has_dup = False
        has_invalid_key = False
        for raw_k in answer:
            if not isinstance(raw_k, str):
                has_invalid_key = True
                continue
            k = raw_k.strip().upper()
            if k not in OPTION_KEY_SET:
                has_invalid_key = True
                continue
            if k in seen_ans:
                has_dup = True
            seen_ans.add(k)
            raw_ans.append(k)

        if has_invalid_key:
            fields_err.append({"field": "answer", "reason": "答案只能包含 A-F 选项键"})
        elif has_dup:
            fields_err.append({"field": "answer", "reason": "答案不能包含重复选项"})
        else:
            normalized_answer = sorted(raw_ans)
            if clean_type == "single" and len(normalized_answer) != 1:
                fields_err.append({"field": "answer", "reason": "单选题必须且只能有 1 个答案"})
            elif clean_type == "multiple" and len(normalized_answer) < 2:
                fields_err.append({"field": "answer", "reason": "多选题至少需要 2 个答案"})
            elif clean_type == "judge" and (
                len(normalized_answer) != 1 or normalized_answer[0] not in ("A", "B")
            ):
                fields_err.append({"field": "answer", "reason": "判断题答案必须为 A（对）或 B（错）"})

            if normalized_options and not fields_err:
                valid_opt_keys = {o["key"] for o in normalized_options}
                missing_keys = [k for k in normalized_answer if k not in valid_opt_keys]
                if missing_keys:
                    fields_err.append(
                        {
                            "field": "answer",
                            "reason": f"答案必须在现有选项之内，无效项：{','.join(missing_keys)}",
                        }
                    )

    if fields_err:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            fields_err[0]["reason"],
            details={"fields": fields_err},
        )

    return clean_type, clean_stem, normalized_options, normalized_answer


def build_questions_template_xlsx(db: Session) -> bytes:
    """Build the standard question bank Excel template strictly in memory (api.md §6)."""
    courses = list(
        db.scalars(select(Course).order_by(Course.sort.asc(), Course.id.asc())).all()
    )
    active_categories = list(
        db.scalars(
            select(CourseCategory)
            .where(CourseCategory.active.is_(True))
            .order_by(CourseCategory.sort.asc(), CourseCategory.id.asc())
        ).all()
    )

    course_names = [c.name for c in courses]
    cat_names_unique: list[str] = []
    seen_cats: set[str] = set()
    for cat in active_categories:
        if cat.name not in seen_cats:
            seen_cats.add(cat.name)
            cat_names_unique.append(cat.name)
    if not cat_names_unique:
        cat_names_unique = ["教学理论", "滑行技术", "安全规范"]

    example_course = course_names[0] if course_names else "演示课"
    example_category = "安全规范"
    if courses:
        first_course_cats = [c.name for c in active_categories if c.course_id == courses[0].id]
        if first_course_cats:
            example_category = first_course_cats[0]
    elif cat_names_unique:
        example_category = cat_names_unique[0]

    wb = openpyxl.Workbook()
    bio = io.BytesIO()
    try:
        ws = wb.active
        assert ws is not None
        ws.title = QUESTIONS_SHEET_NAME

        header_font = Font(bold=True, size=11, color="111827")
        header_fill = PatternFill(start_color="E5E7EB", end_color="E5E7EB", fill_type="solid")
        header_align = Alignment(vertical="center", horizontal="center")

        col_widths = [16, 10, 42, 22, 22, 22, 22, 16, 16, 12, 14, 32, 18, 22]

        for col_idx, header in enumerate(TEMPLATE_HEADERS, start=1):
            cell = ws.cell(row=1, column=col_idx, value=header)
            cell.data_type = "s"
            cell.number_format = "@"
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = header_align
            ws.column_dimensions[get_column_letter(col_idx)].width = col_widths[col_idx - 1]
        ws.row_dimensions[1].height = 24

        # One example row matching api.md §6 schema
        example_row = [
            example_course,
            "单选",
            "（示例题）教学过程中集合讲解时，最安全的停靠位置是？",
            "雪道边缘、视野开阔且上方可见处",
            "陡坡坡顶正下方的视觉盲区",
            "两条雪道交汇处中央",
            "魔毯出口正前方",
            "",
            "",
            "A",
            example_category,
            "集合停靠应避开盲区与交汇口，选在雪道一侧视野良好处。",
            "示例-单选-1",
            "导入前可修改或删除此示例行",
        ]
        for col_idx, val in enumerate(example_row, start=1):
            cell = ws.cell(row=2, column=col_idx, value=val)
            cell.data_type = "s"
            cell.number_format = "@"

        # DataValidation dropdown for 题型 (column B)
        dv_type = DataValidation(
            type="list",
            formula1='"单选,多选,判断"',
            allow_blank=True,
        )
        dv_type.errorStyle = "stop"
        dv_type.errorTitle = "题型无效"
        dv_type.error = "请从下拉列表选择：单选、多选、判断"
        dv_type.promptTitle = "题型"
        dv_type.prompt = "请选择：单选、多选、判断"
        ws.add_data_validation(dv_type)
        dv_type.add("B2:B2000")

        # Hidden reference sheet for 课程名称 (column A) and 类别 (column K) dropdowns
        ref_ws = wb.create_sheet(title=_REF_SHEET_NAME)
        ref_ws.sheet_state = "hidden"
        ref_ws.cell(row=1, column=1, value="课程名称")
        ref_ws.cell(row=1, column=2, value="类别")

        ref_courses = course_names if course_names else [example_course]
        for idx, cname in enumerate(ref_courses, start=2):
            c = ref_ws.cell(row=idx, column=1, value=cname)
            c.data_type = "s"
        for idx, cat_name in enumerate(cat_names_unique, start=2):
            c = ref_ws.cell(row=idx, column=2, value=cat_name)
            c.data_type = "s"

        dv_course = DataValidation(
            type="list",
            formula1=f"='{_REF_SHEET_NAME}'!$A$2:$A${len(ref_courses) + 1}",
            allow_blank=True,
        )
        dv_course.errorStyle = "warning"
        dv_course.promptTitle = "课程名称"
        dv_course.prompt = "需与后台已有课程名称完全一致"
        ws.add_data_validation(dv_course)
        dv_course.add("A2:A2000")

        dv_category = DataValidation(
            type="list",
            formula1=f"='{_REF_SHEET_NAME}'!$B$2:$B${len(cat_names_unique) + 1}",
            allow_blank=True,
        )
        dv_category.errorStyle = "warning"
        dv_category.promptTitle = "类别"
        dv_category.prompt = "需为该课程已有且启用的类别"
        ws.add_data_validation(dv_category)
        dv_category.add("K2:K2000")

        ws.freeze_panes = "A2"
        wb.save(bio)
        return bio.getvalue()
    finally:
        wb.close()
        bio.close()


def _resolve_question_headers(
    header_row: tuple[object, ...],
) -> tuple[dict[str, int], list[str]]:
    col_map: dict[str, int] = {}
    for idx, raw_cell in enumerate(header_row):
        norm = _normalize_question_header(raw_cell)
        if not norm:
            continue
        field_key = _HEADER_TO_FIELD.get(norm)
        if field_key is not None and field_key not in col_map:
            col_map[field_key] = idx

    missing = [
        hdr
        for hdr in REQUIRED_TEMPLATE_HEADERS
        if _HEADER_TO_FIELD[hdr] not in col_map
    ]
    return col_map, missing


def _parse_row_options(
    q_type: str,
    raw_option_texts: list[str],
) -> tuple[list[dict[str, str]] | None, str | None]:
    """Validate and construct options list for a single Excel row.

    Returns (options_or_none, error_message_or_none).
    """
    if q_type == "judge":
        if any(text != "" for text in raw_option_texts):
            return None, "判断题的选项A至选项F必须留空（系统固定为 A=对、B=错）"
        return [dict(o) for o in JUDGE_FIXED_OPTIONS], None

    # Single / multiple: must be contiguous from A with 2..6 options
    seen_empty = False
    filled: list[dict[str, str]] = []
    for idx, text in enumerate(raw_option_texts):
        if text == "":
            seen_empty = True
        else:
            if seen_empty:
                return None, "选项必须从选项A起连续填写，中间不能跳空"
            filled.append({"key": OPTION_KEYS[idx], "text": text})

    if len(filled) < 2:
        return None, "单选和多选题至少需要从选项A起连续填写 2 个选项"

    return filled, None


def _parse_row_answer(
    q_type: str,
    raw_answer: str,
    options: list[dict[str, str]] | None,
) -> tuple[list[str] | None, str | None]:
    """Validate and normalize answer text for a single Excel row.

    Returns (sorted_answer_keys_or_none, error_message_or_none).
    """
    cleaned = raw_answer.strip()
    if q_type == "judge":
        mapped = JUDGE_ANSWER_MAP.get(cleaned)
        if mapped is None:
            return None, "判断题答案只能填「对」或「错」"
        return [mapped], None

    upper_ans = cleaned.translate(_FULLWIDTH_LETTER_TRANS).upper()
    if not upper_ans:
        return None, "答案不能为空"

    # Every character must be A-F with no duplicates
    keys: list[str] = []
    seen: set[str] = set()
    for ch in upper_ans:
        if ch not in OPTION_KEY_SET:
            return None, f"答案格式无效：{raw_answer}（只能包含选项字母 A-F）"
        if ch in seen:
            return None, f"答案包含重复选项：{raw_answer}"
        seen.add(ch)
        keys.append(ch)

    if q_type == "single" and len(keys) != 1:
        return None, f"单选题答案必须为 1 个选项字母，当前为：{raw_answer}"

    if q_type == "multiple" and len(keys) < 2:
        return None, f"多选题答案至少需要 2 个选项字母，当前为：{raw_answer}"

    sorted_keys = sorted(keys)
    if options is not None:
        valid_keys = {o["key"] for o in options}
        missing = [k for k in sorted_keys if k not in valid_keys]
        if missing:
            return None, f"答案超出本行已填选项范围：{''.join(missing)}"

    return sorted_keys, None


def _question_content_matches(
    existing: Question,
    *,
    category_id: int,
    q_type: str,
    stem: str,
    options: list[dict[str, str]],
    answer: list[str],
    analysis: str | None,
    note: str | None,
) -> bool:
    return (
        existing.category_id == category_id
        and existing.type == q_type
        and existing.stem == stem
        and existing.options == options
        and list(existing.answer) == answer
        and existing.analysis == analysis
        and existing.note == note
    )


def parse_and_precheck_questions_xlsx(
    db: Session,
    *,
    file_bytes: bytes,
    filename: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Parse and validate a question bank .xlsx file against current DB state (R-25..R-28).

    Returns (parsed_rows, report). Never parses Word (.doc/.docx) files (R-26).
    """
    if filename:
        ext = Path(filename.replace("\\", "/")).suffix.lower()
        if ext in _WORD_EXTENSIONS:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "后台不支持 Word 文件导入，请使用标准 Excel 模板（.xlsx）",
            )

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
        if QUESTIONS_SHEET_NAME not in wb.sheetnames:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                f"工作表「{QUESTIONS_SHEET_NAME}」不存在",
            )

        ws = wb[QUESTIONS_SHEET_NAME]
        row_iter = ws.iter_rows(min_row=1, values_only=True)
        try:
            header_row = next(row_iter)
        except StopIteration:
            header_row = ()

        col_map, missing_headers = _resolve_question_headers(header_row)
        blocking: list[dict[str, Any]] = []
        warnings: list[dict[str, Any]] = []

        if missing_headers:
            for hdr in missing_headers:
                blocking.append(
                    {
                        "row": 1,
                        "code": "HEADER_MISSING",
                        "message": f"缺少必要列：{hdr}",
                    }
                )
            return [], {
                "total": 0,
                "blocking": blocking,
                "warnings": warnings,
                "summary": {
                    "importable": 0,
                    "blocking_count": len(blocking),
                    "warning_count": 0,
                    "STEM_DUPLICATE": 0,
                    "CROSS_COURSE_CONFLICT": 0,
                    "will_create": 0,
                    "will_update": 0,
                    "will_skip": 0,
                },
            }

        # Load DB metadata once for O(1) validation and conflict checks
        courses = list(db.scalars(select(Course)).all())
        course_by_name: dict[str, Course] = {c.name: c for c in courses}
        course_by_id: dict[int, Course] = {c.id: c for c in courses}

        categories = list(db.scalars(select(CourseCategory)).all())
        active_cat_by_course_and_name: dict[tuple[int, str], CourseCategory] = {
            (cat.course_id, cat.name): cat for cat in categories if cat.active
        }

        existing_questions = list(
            db.scalars(select(Question).order_by(Question.id.asc())).all()
        )
        existing_by_source: dict[tuple[int, str], Question] = {}
        existing_stems_by_course: dict[int, dict[str, list[Question]]] = {}
        existing_by_norm_stem: dict[str, list[Question]] = {}

        for eq in existing_questions:
            if eq.source_ref is not None:
                existing_by_source[(eq.course_id, eq.source_ref)] = eq
            norm_s = normalize_stem(eq.stem)
            if norm_s:
                existing_stems_by_course.setdefault(eq.course_id, {}).setdefault(
                    norm_s, []
                ).append(eq)
                if eq.status != "inactive":
                    existing_by_norm_stem.setdefault(norm_s, []).append(eq)

        selected_indices = tuple(col_map.values())

        def _cell(row_tuple: tuple[object, ...], field: str) -> object:
            idx = col_map.get(field)
            if idx is None or idx >= len(row_tuple):
                return None
            return row_tuple[idx]

        parsed_rows: list[dict[str, Any]] = []
        seen_source_refs: dict[tuple[str, str], int] = {}
        seen_file_stems_by_course: dict[int, dict[str, int]] = {}
        seen_file_by_norm_stem: dict[str, list[dict[str, Any]]] = {}

        stem_dup_count = 0
        conflict_count = 0
        will_create = 0
        will_update = 0
        will_skip = 0

        for row_num, raw_row in enumerate(row_iter, start=2):
            if raw_row is None:
                continue
            if all(
                (raw_row[idx] if idx < len(raw_row) else None) is None
                or str(raw_row[idx] if idx < len(raw_row) else "").strip() == ""
                for idx in selected_indices
            ):
                continue

            course_name = normalize_cell_text(_cell(raw_row, "course_name"))
            type_raw = normalize_cell_text(_cell(raw_row, "type"))
            stem = normalize_cell_text(_cell(raw_row, "stem"))
            raw_opt_texts = [
                normalize_cell_text(_cell(raw_row, f"opt_{k.lower()}"))
                for k in OPTION_KEYS
            ]
            answer_raw = normalize_cell_text(_cell(raw_row, "answer"))
            category_name = normalize_cell_text(_cell(raw_row, "category_name"))
            analysis = normalize_cell_text(_cell(raw_row, "analysis")) or None
            source_ref = normalize_cell_text(_cell(raw_row, "source_ref")) or None
            note = normalize_cell_text(_cell(raw_row, "note")) or None

            row_has_blocking = False

            # 1. Required fields (REQUIRED_EMPTY)
            if not course_name:
                row_has_blocking = True
                blocking.append(
                    {"row": row_num, "code": "REQUIRED_EMPTY", "message": "课程名称不能为空"}
                )
            if not type_raw:
                row_has_blocking = True
                blocking.append(
                    {"row": row_num, "code": "REQUIRED_EMPTY", "message": "题型不能为空"}
                )
            if not stem:
                row_has_blocking = True
                blocking.append(
                    {"row": row_num, "code": "REQUIRED_EMPTY", "message": "题干不能为空"}
                )
            if not answer_raw:
                row_has_blocking = True
                blocking.append(
                    {"row": row_num, "code": "REQUIRED_EMPTY", "message": "答案不能为空"}
                )
            if not category_name:
                row_has_blocking = True
                blocking.append(
                    {"row": row_num, "code": "REQUIRED_EMPTY", "message": "类别不能为空"}
                )

            # 2. Course & active category lookup (COURSE_NOT_FOUND, CATEGORY_NOT_FOUND)
            course_obj: Course | None = None
            category_obj: CourseCategory | None = None
            if course_name:
                course_obj = course_by_name.get(course_name)
                if course_obj is None:
                    row_has_blocking = True
                    blocking.append(
                        {
                            "row": row_num,
                            "code": "COURSE_NOT_FOUND",
                            "message": f"课程不存在：{course_name}",
                        }
                    )
                elif category_name:
                    category_obj = active_cat_by_course_and_name.get(
                        (course_obj.id, category_name)
                    )
                    if category_obj is None:
                        row_has_blocking = True
                        blocking.append(
                            {
                                "row": row_num,
                                "code": "CATEGORY_NOT_FOUND",
                                "message": f"课程「{course_name}」中不存在已启用的类别：{category_name}",
                            }
                        )

            # 3. Question type (TYPE_INVALID)
            q_type: str | None = None
            if type_raw:
                q_type = TYPE_LABEL_TO_CODE.get(type_raw)
                if q_type is None:
                    row_has_blocking = True
                    blocking.append(
                        {
                            "row": row_num,
                            "code": "TYPE_INVALID",
                            "message": f"题型无效：{type_raw}（只能为单选、多选、判断）",
                        }
                    )

            # 4. Options & Answer validation (OPTIONS_INVALID, ANSWER_INVALID)
            parsed_options: list[dict[str, str]] | None = None
            parsed_answer: list[str] | None = None
            if q_type is not None:
                parsed_options, opt_err = _parse_row_options(q_type, raw_opt_texts)
                if opt_err is not None:
                    row_has_blocking = True
                    blocking.append(
                        {"row": row_num, "code": "OPTIONS_INVALID", "message": opt_err}
                    )
                if answer_raw:
                    parsed_answer, ans_err = _parse_row_answer(
                        q_type, answer_raw, parsed_options
                    )
                    if ans_err is not None:
                        row_has_blocking = True
                        blocking.append(
                            {"row": row_num, "code": "ANSWER_INVALID", "message": ans_err}
                        )

            # 5. Duplicate source_ref within same course in this file (SOURCE_REF_DUPLICATE)
            if source_ref is not None and course_name:
                sr_key = (course_name, source_ref)
                first_row = seen_source_refs.get(sr_key)
                if first_row is not None:
                    row_has_blocking = True
                    blocking.append(
                        {
                            "row": row_num,
                            "code": "SOURCE_REF_DUPLICATE",
                            "message": f"与第 {first_row} 行同课程来源题号重复：{source_ref}",
                        }
                    )
                else:
                    seen_source_refs[sr_key] = row_num

            # 6. Warnings & action preview (only when course, stem, options, answer are resolved)
            matched_existing: Question | None = None
            if course_obj is not None and source_ref is not None:
                matched_existing = existing_by_source.get((course_obj.id, source_ref))

            norm_s = normalize_stem(stem) if stem else ""

            # 6a. Same-course STEM_DUPLICATE warning (for new inserts / no source_ref)
            if course_obj is not None and norm_s and matched_existing is None:
                dup_in_db = [
                    eq
                    for eq in existing_stems_by_course.get(course_obj.id, {}).get(norm_s, [])
                ]
                dup_in_file_row = seen_file_stems_by_course.get(course_obj.id, {}).get(norm_s)
                if dup_in_db:
                    stem_dup_count += 1
                    warnings.append(
                        {
                            "row": row_num,
                            "code": "STEM_DUPLICATE",
                            "message": f"课程「{course_obj.name}」已存在相同题干的题目（题目 ID {dup_in_db[0].id}）",
                        }
                    )
                elif dup_in_file_row is not None:
                    stem_dup_count += 1
                    warnings.append(
                        {
                            "row": row_num,
                            "code": "STEM_DUPLICATE",
                            "message": f"与本文件第 {dup_in_file_row} 行在课程「{course_obj.name}」中题干重复",
                        }
                    )

            if course_obj is not None and norm_s:
                seen_file_stems_by_course.setdefault(course_obj.id, {}).setdefault(
                    norm_s, row_num
                )

            # 6b. Cross-course conflict detection (R-27)
            if (
                course_obj is not None
                and norm_s
                and parsed_options is not None
                and parsed_answer is not None
            ):
                cur_texts = answer_option_texts(parsed_options, parsed_answer)
                cur_desc = format_answer_description(parsed_options, parsed_answer)
                reported_targets: set[tuple[str, int]] = set()

                # Compare against existing DB questions in OTHER courses
                for other_q in existing_by_norm_stem.get(norm_s, []):
                    if other_q.course_id == course_obj.id:
                        continue
                    other_texts = answer_option_texts(other_q.options, other_q.answer)
                    if other_texts != cur_texts:
                        target_key = ("db", other_q.id)
                        if target_key in reported_targets:
                            continue
                        reported_targets.add(target_key)
                        other_course = course_by_id.get(other_q.course_id)
                        other_course_name = (
                            other_course.name if other_course is not None else str(other_q.course_id)
                        )
                        other_desc = format_answer_description(other_q.options, other_q.answer)
                        conflict_count += 1
                        warnings.append(
                            {
                                "row": row_num,
                                "code": "CROSS_COURSE_CONFLICT",
                                "message": (
                                    f"跨课程答案冲突：当前课程「{course_obj.name}」答案为 {cur_desc}，"
                                    f"课程「{other_course_name}」（题目 ID {other_q.id}）答案为 {other_desc}，"
                                    "系统不会自动覆盖"
                                ),
                                "course": course_obj.name,
                                "answer": parsed_answer,
                                "answer_texts": sorted(cur_texts),
                                "other_course": other_course_name,
                                "other_question_id": other_q.id,
                                "other_answer": list(other_q.answer),
                                "other_answer_texts": sorted(other_texts),
                            }
                        )

                # Compare against earlier rows in OTHER courses within the same file
                for prev in seen_file_by_norm_stem.get(norm_s, []):
                    if prev["course_id"] == course_obj.id:
                        continue
                    prev_texts: frozenset[str] = prev["answer_texts"]
                    if prev_texts != cur_texts:
                        target_key = ("file", prev["row"])
                        if target_key in reported_targets:
                            continue
                        reported_targets.add(target_key)
                        prev_desc = prev["answer_desc"]
                        conflict_count += 1
                        warnings.append(
                            {
                                "row": row_num,
                                "code": "CROSS_COURSE_CONFLICT",
                                "message": (
                                    f"跨课程答案冲突：当前课程「{course_obj.name}」答案为 {cur_desc}，"
                                    f"与本文件第 {prev['row']} 行课程「{prev['course_name']}」答案 {prev_desc} 不一致，"
                                    "系统不会自动覆盖"
                                ),
                                "course": course_obj.name,
                                "answer": parsed_answer,
                                "answer_texts": sorted(cur_texts),
                                "other_course": prev["course_name"],
                                "other_row": prev["row"],
                                "other_answer": prev["answer"],
                                "other_answer_texts": sorted(prev_texts),
                            }
                        )

                seen_file_by_norm_stem.setdefault(norm_s, []).append(
                    {
                        "row": row_num,
                        "course_id": course_obj.id,
                        "course_name": course_obj.name,
                        "answer": parsed_answer,
                        "answer_texts": cur_texts,
                        "answer_desc": cur_desc,
                    }
                )

            # Classify create / update / skip preview counts
            if (
                not row_has_blocking
                and course_obj is not None
                and category_obj is not None
                and q_type is not None
                and parsed_options is not None
                and parsed_answer is not None
            ):
                if matched_existing is None:
                    will_create += 1
                elif _question_content_matches(
                    matched_existing,
                    category_id=category_obj.id,
                    q_type=q_type,
                    stem=stem,
                    options=parsed_options,
                    answer=parsed_answer,
                    analysis=analysis,
                    note=note,
                ):
                    will_skip += 1
                else:
                    will_update += 1

            parsed_rows.append(
                {
                    "row": row_num,
                    "course_id": course_obj.id if course_obj is not None else None,
                    "course_name": course_name,
                    "category_id": category_obj.id if category_obj is not None else None,
                    "category_name": category_name,
                    "type": q_type,
                    "stem": stem,
                    "options": parsed_options,
                    "answer": parsed_answer,
                    "analysis": analysis,
                    "source_ref": source_ref,
                    "note": note,
                }
            )

        total = len(parsed_rows)
        importable = 0 if blocking else total

        report: dict[str, Any] = {
            "total": total,
            "blocking": blocking,
            "warnings": warnings,
            "summary": {
                "importable": importable,
                "blocking_count": len(blocking),
                "warning_count": len(warnings),
                "STEM_DUPLICATE": stem_dup_count,
                "CROSS_COURSE_CONFLICT": conflict_count,
                "will_create": 0 if blocking else will_create,
                "will_update": 0 if blocking else will_update,
                "will_skip": 0 if blocking else will_skip,
            },
        }
        return parsed_rows, report
    finally:
        if wb is not None:
            wb.close()
        bio.close()


def create_questions_preview_batch(
    db: Session,
    *,
    settings: Settings,
    admin_id: int,
    filename: str | None,
    file_bytes: bytes,
    now: datetime,
) -> ImportBatch:
    """Parse question workbook, compute precheck report, and persist encrypted preview batch."""
    if len(file_bytes) > MAX_QUESTIONS_FILE_BYTES:
        raise AppError(ErrorCode.FILE_TOO_LARGE, "题库文件不能超过 10 MB")

    parsed_rows, report = parse_and_precheck_questions_xlsx(
        db,
        file_bytes=file_bytes,
        filename=filename,
    )

    payload_bytes = json.dumps({"rows": parsed_rows}, ensure_ascii=False).encode("utf-8")
    payload_enc = encrypt_bytes(payload_bytes, settings.data_enc_key_bytes)

    expire_stale_import_batches(db, now=now)

    batch = ImportBatch(
        kind="questions",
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


def commit_questions_batch(
    db: Session,
    *,
    settings: Settings,
    batch: ImportBatch,
    admin_id: int,
    client_ip: str,
    now: datetime,
) -> dict[str, int]:
    """Commit a locked, validated questions ImportBatch atomically (R-25..R-29, R-45).

    The caller MUST have locked `batch` with FOR UPDATE and verified it is
    previewed, unexpired, and has no blocking errors.
    """
    if batch.payload_enc is None:
        raise AppError(ErrorCode.INVALID_STATE, "导入批次缺少原始数据，请重新上传预检")

    try:
        raw_payload = decrypt_bytes(batch.payload_enc, settings.data_enc_key_bytes)
        parsed = json.loads(raw_payload.decode("utf-8"))
        rows: list[dict[str, Any]] = parsed["rows"]
    except (ValueError, KeyError, json.JSONDecodeError) as exc:
        raise AppError(ErrorCode.INVALID_STATE, "导入批次数据已损坏，请重新上传预检") from exc

    # Lock courses in canonical lock order: app_settings (FOR SHARE) -> courses (ORDER BY id ASC)
    course_ids = sorted(
        {int(row["course_id"]) for row in rows if row.get("course_id") is not None}
    )
    courses_by_id: dict[int, Course] = {}
    if course_ids:
        get_or_create_app_settings(db, lock_mode="share")
        locked_courses = list(
            db.scalars(
                select(Course)
                .where(Course.id.in_(course_ids))
                .order_by(Course.id.asc())
                .with_for_update()
                .execution_options(populate_existing=True)
            ).all()
        )
        courses_by_id = {c.id: c for c in locked_courses}
        if len(courses_by_id) != len(course_ids):
            db.rollback()
            raise AppError(ErrorCode.IMPORT_BLOCKED, "部分目标课程已不存在，请重新上传预检")

    # Verify all referenced categories still exist and remain active
    active_cats: dict[tuple[int, int], CourseCategory] = {}
    if course_ids:
        cats = list(
            db.scalars(
                select(CourseCategory).where(CourseCategory.course_id.in_(course_ids))
            ).all()
        )
        active_cats = {(cat.course_id, cat.id): cat for cat in cats if cat.active}

    for row in rows:
        cid = row.get("course_id")
        cat_id = row.get("category_id")
        if cid is None or cat_id is None or (int(cid), int(cat_id)) not in active_cats:
            db.rollback()
            raise AppError(
                ErrorCode.IMPORT_BLOCKED,
                "部分课程或类别状态已发生变化，请重新上传预检",
            )

    # Lock existing questions for affected courses in deterministic order
    existing_by_source: dict[tuple[int, str], Question] = {}
    if course_ids:
        existing_questions = list(
            db.scalars(
                select(Question)
                .where(Question.course_id.in_(course_ids))
                .order_by(Question.id.asc())
                .with_for_update()
                .execution_options(populate_existing=True)
            ).all()
        )
        for eq in existing_questions:
            if eq.source_ref is not None:
                existing_by_source[(eq.course_id, eq.source_ref)] = eq

    created_count = 0
    updated_count = 0
    skipped_count = 0
    touched_published_course_ids: set[int] = set()

    for row in rows:
        cid = int(row["course_id"])
        cat_id = int(row["category_id"])
        q_type = str(row["type"])
        stem = str(row["stem"])
        options: list[dict[str, str]] = row["options"]
        answer: list[str] = list(row["answer"])
        analysis: str | None = row.get("analysis")
        source_ref: str | None = row.get("source_ref")
        note: str | None = row.get("note")

        # Defensive re-validation against R-25
        q_type, stem, options, answer = validate_question_content(
            q_type=q_type,
            stem=stem,
            options=options,
            answer=answer,
        )

        existing = existing_by_source.get((cid, source_ref)) if source_ref is not None else None
        if existing is None:
            new_q = Question(
                course_id=cid,
                category_id=cat_id,
                version=1,
                type=q_type,
                stem=stem,
                options=options,
                answer=answer,
                analysis=analysis,
                status="pending_review",
                source_ref=source_ref,
                note=note,
                reviewed_by=None,
                reviewed_at=None,
                created_at=now,
                updated_at=now,
            )
            db.add(new_q)
            if source_ref is not None:
                existing_by_source[(cid, source_ref)] = new_q
            created_count += 1
        else:
            if _question_content_matches(
                existing,
                category_id=cat_id,
                q_type=q_type,
                stem=stem,
                options=options,
                answer=answer,
                analysis=analysis,
                note=note,
            ):
                skipped_count += 1
                continue

            was_active = existing.status == "active"
            existing.category_id = cat_id
            existing.type = q_type
            existing.stem = stem
            existing.options = options
            existing.answer = answer
            existing.analysis = analysis
            existing.note = note
            existing.version += 1
            existing.status = "pending_review"
            existing.reviewed_by = None
            existing.reviewed_at = None
            existing.updated_at = now
            updated_count += 1

            course_obj = courses_by_id.get(cid)
            if was_active and course_obj is not None and course_obj.published:
                touched_published_course_ids.add(cid)

    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise AppError(
            ErrorCode.IMPORT_BLOCKED,
            "题库数据写入冲突，请重新上传预检",
        ) from exc

    # R-45: verify no published course lost required active questions
    for cid in sorted(touched_published_course_ids):
        enforce_published_course_rules(
            db,
            cid,
            message="导入更新将使已发布课程的题目不满足发布条件，整批已中止",
        )

    batch.status = "committed"
    batch.payload_enc = None
    batch.committed_at = now

    course_names = [courses_by_id[cid].name for cid in course_ids if cid in courses_by_id]
    write_audit(
        db,
        actor_type="admin",
        actor_id=admin_id,
        action="import.commit",
        target_type="import_batch",
        target_id=batch.id,
        detail={
            "kind": "questions",
            "filename": batch.filename,
            "course_names": course_names,
            "created": created_count,
            "updated": updated_count,
            "disabled": 0,
            "skipped": skipped_count,
        },
        ip=client_ip,
        at=now,
    )
    db.commit()

    return {
        "created": created_count,
        "updated": updated_count,
        "disabled": 0,
        "skipped": skipped_count,
    }


def lock_courses_and_questions(
    db: Session,
    question_ids: Sequence[int],
) -> tuple[dict[int, Course], dict[int, Question]]:
    """Lock target questions and their courses in canonical order: app_settings -> courses -> questions.

    Returns (courses_by_id, questions_by_id). Raises 404 NOT_FOUND if any ID does not exist.
    """
    unique_ids = list(dict.fromkeys(question_ids))
    if not unique_ids:
        return {}, {}

    rows = list(
        db.execute(
            select(Question.id, Question.course_id).where(Question.id.in_(unique_ids))
        ).all()
    )
    if len(rows) != len(unique_ids):
        raise AppError(ErrorCode.NOT_FOUND, "部分题目不存在")

    course_ids = sorted({int(course_id) for _, course_id in rows})
    get_or_create_app_settings(db, lock_mode="share")

    locked_courses = list(
        db.scalars(
            select(Course)
            .where(Course.id.in_(course_ids))
            .order_by(Course.id.asc())
            .with_for_update()
            .execution_options(populate_existing=True)
        ).all()
    )
    courses_by_id = {c.id: c for c in locked_courses}

    locked_questions = list(
        db.scalars(
            select(Question)
            .where(Question.id.in_(unique_ids))
            .order_by(Question.id.asc())
            .with_for_update()
            .execution_options(populate_existing=True)
        ).all()
    )
    if len(locked_questions) != len(unique_ids):
        db.rollback()
        raise AppError(ErrorCode.NOT_FOUND, "部分题目不存在")

    questions_by_id = {q.id: q for q in locked_questions}
    return courses_by_id, questions_by_id
