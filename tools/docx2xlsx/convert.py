"""Offline one-time converter: two Word (.docx) theory exam papers -> standard Excel (.xlsx) + report.md.

Ticket: T-14
Rules: R-25, R-26, R-28, D-01, D-03; api.md Section 6 (14-column question bank Excel template).

Usage:
    python tools/docx2xlsx/convert.py <input_dir> <output_dir>
"""

from __future__ import annotations

import argparse
import collections
import re
import sys
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Sequence

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
W = f"{{{W_NS}}}"

SNOWBOARD_FILENAME = "单板理论考试试卷-Queenie-20251023.docx"
SKI_FILENAME = "双板理论考试试卷.docx"

SNOWBOARD_OUTPUT_NAME = "单板题库.xlsx"
SKI_OUTPUT_NAME = "双板题库.xlsx"
REPORT_OUTPUT_NAME = "report.md"

DEFAULT_SNOWBOARD_COURSE = "单板理论"
DEFAULT_SKI_COURSE = "双板理论"
DEFAULT_CATEGORY = "教学理论"  # D-03

QUESTIONS_SHEET_NAME = "题库"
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
OPTION_KEYS: tuple[str, ...] = ("A", "B", "C", "D", "E", "F")
RED_COLOR_HEX = "FF0000"
SUSPICIOUS_RED_NOTE = "红字跨选项，请核对"

EXPECTED_REAL_COUNTS: dict[tuple[str, str], int] = {
    ("单板", "单选"): 17,
    ("单板", "多选"): 19,
    ("双板", "单选"): 18,
    ("双板", "多选"): 17,
}

_FULLWIDTH_ASCII_TRANS = str.maketrans(
    "ＡＢＣＤＥＦａｂｃｄｅｆ０１２３４５６７８９",
    "ABCDEFabcdef0123456789",
)

# Section headings
_SECTION_NUM_PREFIX_RE = re.compile(
    r"^\s*(?:[一二三四五六七八九十]+[\s、.．:：]|"
    r"[（(][一二三四五六七八九十]+[）)]|"
    r"第[一二三四五六七八九十\d]+[部分节大]?题?|"
    r"Part\s*\d+)",
    re.IGNORECASE,
)
_STANDALONE_SECTION_RE = re.compile(
    r"^\s*(?:单项选择|单选|多项选择|多选|不定项选择|不定项|判断|是非)题?"
    r"(?:\s*[（(][^）)]*[）)])?\s*[:：]?\s*$"
)
_PURE_NOTE_LINE_RE = re.compile(
    r"^\s*(?:[（(][^）)]{1,40}[）)]|(?:注|说明|提示|每题)\s*[:：]?.*)\s*$"
)

# Question number at start of line: e.g. "1. ", "1、", "1）", "（1）", "12．"
# Avoid matching decimals like "1.5"
_QUESTION_NUM_RE = re.compile(
    r"^\s*(?:[（(](\d{1,3})[）)]|(\d{1,3})\s*(?:[、．\)）]|\.(?!\d)|。(?!\d)))\s*(.*)$"
)

# Option label at start of line
_OPT_START_PUNCT_RE = re.compile(
    r"^(\s*(?:[（(]\s*([A-Fa-fＡ-Ｆ])\s*[）)]|([A-Fa-fＡ-Ｆ])\s*[\.。、．\)）:：])\s*)"
)
_OPT_START_SPACE_RE = re.compile(r"^(\s*([A-Fa-fＡ-Ｆ])(?:\t+|\s+))")

# Inline option label anywhere on a line (not preceded by ASCII letter/digit)
_OPT_INLINE_PUNCT_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:[（(]\s*([A-Fa-fＡ-Ｆ])\s*[）)]|([A-Fa-fＡ-Ｆ])\s*[\.．、\)）](?!\d))\s*"
)
_OPT_INLINE_SPACE_RE = re.compile(r"(?:\t|\s{2,})([A-Fa-fＡ-Ｆ])(?:\s+)")

# Analysis line (optional)
_ANALYSIS_LINE_RE = re.compile(r"^\s*(?:解析|答案解析)\s*[:：]\s*(.+)$")

# Snowboard trailing answer patterns
# Priority 1: trailing uppercase A-F letters (possibly with spaces/commas/顿号)
# preceded by punctuation or whitespace (and not glued to an ASCII identifier).
_SB_TRAILING_ANS_RE = re.compile(
    r"(?:(?<=[？?）)。：:】\]”\"…_—])|(?<=\s))"
    r"\s*((?:[A-FＡ-Ｆ](?:[\s、,，]*[A-FＡ-Ｆ])*))\s*$"
)
# Priority 2: answer letters inside trailing parentheses, e.g. "属于（A BD）？"
_SB_PAREN_ANS_RE = re.compile(
    r"([（(])\s*([A-FＡ-Ｆ](?:[\s、,，]*[A-FＡ-Ｆ])*)\s*([）)])\s*([？?。：:]?)\s*$"
)
# Priority 3: fallback when trailing A-F letters directly follow a CJK character with no space
_SB_CJK_TRAILING_ANS_RE = re.compile(
    r"(?<=[\u4e00-\u9fff])([A-FＡ-Ｆ]{1,6})\s*$"
)
# Stem completeness indicator
_STEM_END_RE = re.compile(r"[？?：:）)。」”\"_—]\s*$")
_STEM_BLANK_RE = re.compile(r"(?:[（(]\s*[）)]|_{2,})")


@dataclass(frozen=True)
class LineSpan:
    """One logical line extracted from a Word paragraph (split on <w:br/> / <w:cr/>)."""

    para_idx: int
    line_in_para: int
    start_in_para: int
    text: str
    red_flags: tuple[bool, ...]
    has_num_pr: bool
    para_red_intervals: tuple[tuple[int, int], ...]

    @property
    def stripped(self) -> str:
        return self.text.strip()


@dataclass(frozen=True)
class TextSlice:
    """A slice of a LineSpan mapping back to exact paragraph character positions."""

    para_idx: int
    start_in_para: int
    text: str
    red_flags: tuple[bool, ...]
    para_red_intervals: tuple[tuple[int, int], ...]


@dataclass
class RawOption:
    """One option collected during parsing, preserving prefix/body character spans."""

    explicit_label: str | None
    prefix_slices: list[TextSlice] = field(default_factory=list)
    body_slices: list[TextSlice] = field(default_factory=list)
    key: str = ""
    text: str = ""
    original_text: str = ""
    missing_label: bool = False
    is_red: bool = False
    is_partial_red: bool = False
    body_nonws: int = 0
    body_red: int = 0
    prefix_nonws: int = 0
    prefix_red: int = 0

    def finalize_text(self) -> str:
        parts = [s.text.strip() for s in self.body_slices if s.text.strip()]
        joined = _smart_join(parts)
        self.text = joined
        self.original_text = joined
        return joined

    def compute_red_stats(self) -> None:
        p_nonws = 0
        p_red = 0
        for sl in self.prefix_slices:
            for ch, flag in zip(sl.text, sl.red_flags):
                if not ch.isspace():
                    p_nonws += 1
                    if flag:
                        p_red += 1
        b_nonws = 0
        b_red = 0
        for sl in self.body_slices:
            for ch, flag in zip(sl.text, sl.red_flags):
                if not ch.isspace():
                    b_nonws += 1
                    if flag:
                        b_red += 1
        self.prefix_nonws = p_nonws
        self.prefix_red = p_red
        self.body_nonws = b_nonws
        self.body_red = b_red
        self.is_red = (p_red + b_red) > 0
        self.is_partial_red = self.is_red and (
            (b_nonws > 0 and b_red < b_nonws)
            or (p_nonws > 0 and 0 < p_red < p_nonws)
        )

    def nonws_positions(self) -> list[tuple[int, int]]:
        """Return (para_idx, pos_in_para) for all non-whitespace chars in full option."""
        positions: list[tuple[int, int]] = []
        for sl in (*self.prefix_slices, *self.body_slices):
            for offset, ch in enumerate(sl.text):
                if not ch.isspace():
                    positions.append((sl.para_idx, sl.start_in_para + offset))
        return positions

    def red_text_summary(self) -> str:
        """Human-readable representation showing [红:...] segments for report.md."""
        out: list[str] = []
        for sl in (*self.prefix_slices, *self.body_slices):
            if not sl.text:
                continue
            cur_red = sl.red_flags[0]
            buf: list[str] = []
            for ch, flag in zip(sl.text, sl.red_flags):
                if flag == cur_red:
                    buf.append(ch)
                else:
                    seg = "".join(buf)
                    out.append(f"[红:{seg}]" if cur_red else seg)
                    buf = [ch]
                    cur_red = flag
            if buf:
                seg = "".join(buf)
                out.append(f"[红:{seg}]" if cur_red else seg)
        return "".join(out).strip()


@dataclass
class ParsedQuestion:
    """Normalized question ready for conflict handling, reporting, and Excel export."""

    paper: str  # "单板" or "双板"
    course_name: str
    q_type: str  # "单选" | "多选" | "判断"
    stem: str
    original_stem: str
    options: list[RawOption]
    answer: str
    original_answer: str
    category: str = DEFAULT_CATEGORY
    analysis: str = ""
    source_ref: str = ""
    notes: list[str] = field(default_factory=list)
    raw_number: int | None = None
    renumbered_reason: str | None = None
    missing_option_labels: list[str] = field(default_factory=list)
    spanning_red_groups: list[list[str]] = field(default_factory=list)
    partial_red_keys: list[str] = field(default_factory=list)
    suspicious_reasons: list[str] = field(default_factory=list)
    para_indices: list[int] = field(default_factory=list)

    def add_note(self, text: str) -> None:
        if text and text not in self.notes:
            self.notes.append(text)

    @property
    def note_text(self) -> str:
        return "；".join(self.notes)

    def option_map(self) -> dict[str, str]:
        return {opt.key: opt.text for opt in self.options}


@dataclass
class UnparsedItem:
    para_idx: int
    text: str
    reason: str


@dataclass
class PaperParseResult:
    paper: str
    source_path: Path
    course_name: str
    questions: list[ParsedQuestion] = field(default_factory=list)
    unparsed: list[UnparsedItem] = field(default_factory=list)
    ignored_headers: list[str] = field(default_factory=list)


@dataclass
class D01MatchReport:
    rule_id: str
    title: str
    expected_sb_ans: str
    expected_ski_ans: str
    sb_question: ParsedQuestion | None = None
    ski_question: ParsedQuestion | None = None
    applied_answer_sync: bool = False
    applied_option_c_norm: bool = False
    status_note: str = ""


@dataclass
class ConversionResult:
    snowboard: PaperParseResult
    ski: PaperParseResult
    d01_matches: list[D01MatchReport] = field(default_factory=list)
    other_conflicts: list[tuple[ParsedQuestion, ParsedQuestion]] = field(
        default_factory=list
    )


def _smart_join(parts: Sequence[str]) -> str:
    """Join multi-line Chinese/ASCII text cleanly without spurious CJK spaces."""
    if not parts:
        return ""
    out = parts[0]
    for nxt in parts[1:]:
        if not nxt:
            continue
        if out and out[-1].isascii() and out[-1].isalnum() and nxt[0].isascii() and nxt[0].isalnum():
            out += " " + nxt
        else:
            out += nxt
    return out


def normalize_stem(stem: str) -> str:
    """Normalize stem for cross-paper comparison (matches T-13 api/app/services/questions.py)."""
    chars: list[str] = []
    for ch in stem:
        if ch.isspace():
            continue
        cat = unicodedata.category(ch)
        if cat.startswith("P") or cat.startswith("Z"):
            continue
        chars.append(ch)
    return "".join(chars).casefold()


def _normalize_color_val(val: str | None) -> str | None:
    if val is None:
        return None
    cleaned = val.strip().lstrip("#").upper()
    return cleaned if cleaned else None


def _parse_styles_colors(zf: zipfile.ZipFile) -> dict[str, str | None]:
    """Resolve effective w:color values for styleIds from word/styles.xml."""
    if "word/styles.xml" not in zf.namelist():
        return {}
    raw_color: dict[str, str | None] = {}
    based_on: dict[str, str] = {}
    root = ET.fromstring(zf.read("word/styles.xml"))
    for st in root.findall(f".//{W}style"):
        style_id = st.attrib.get(f"{W}styleId")
        if not style_id:
            continue
        bo = st.find(f"{W}basedOn")
        if bo is not None and f"{W}val" in bo.attrib:
            based_on[style_id] = bo.attrib[f"{W}val"]
        color_el = st.find(f"{W}rPr/{W}color")
        if color_el is not None:
            raw_color[style_id] = _normalize_color_val(color_el.attrib.get(f"{W}val"))

    resolved: dict[str, str | None] = {}
    for sid in set(raw_color.keys()) | set(based_on.keys()):
        cur: str | None = sid
        seen: set[str] = set()
        val: str | None = None
        while cur and cur not in seen:
            seen.add(cur)
            if cur in raw_color:
                val = raw_color[cur]
                break
            cur = based_on.get(cur)
        resolved[sid] = val
    return resolved


def _iter_body_paragraphs(elem: ET.Element) -> list[ET.Element]:
    """Yield <w:p> elements in document order, including inside tables and SDTs."""
    result: list[ET.Element] = []
    for child in elem:
        tag = child.tag
        if tag == f"{W}p":
            result.append(child)
        elif tag in (f"{W}tbl", f"{W}tr", f"{W}tc", f"{W}sdt", f"{W}sdtContent", f"{W}body"):
            result.extend(_iter_body_paragraphs(child))
    return result


def _iter_paragraph_runs(elem: ET.Element) -> list[ET.Element]:
    """Collect <w:r> elements inside a paragraph, skipping <w:del> tracked deletions."""
    runs: list[ET.Element] = []
    for child in elem:
        tag = child.tag
        if tag == f"{W}r":
            runs.append(child)
        elif tag in (f"{W}hyperlink", f"{W}ins", f"{W}smartTag", f"{W}sdt", f"{W}sdtContent"):
            runs.extend(_iter_paragraph_runs(child))
        # Explicitly skip <w:del>, <w:pPr>, <w:rPr>, <w:bookmarkStart>, etc.
    return runs


def _compute_red_intervals(red_flags: Sequence[bool]) -> tuple[tuple[int, int], ...]:
    """Find maximal contiguous [start, end) intervals where red_flags[i] is True."""
    intervals: list[tuple[int, int]] = []
    start: int | None = None
    for idx, flag in enumerate(red_flags):
        if flag and start is None:
            start = idx
        elif not flag and start is not None:
            intervals.append((start, idx))
            start = None
    if start is not None:
        intervals.append((start, len(red_flags)))
    return tuple(intervals)


def read_docx_lines(docx_path: Path) -> list[LineSpan]:
    """Read a .docx file strictly read-only into LineSpan entries with exact red-run spans."""
    with zipfile.ZipFile(docx_path, "r") as zf:
        style_colors = _parse_styles_colors(zf)
        doc_root = ET.fromstring(zf.read("word/document.xml"))

    body = doc_root.find(f"{W}body")
    if body is None:
        return []

    lines: list[LineSpan] = []
    paragraphs = _iter_body_paragraphs(body)

    for para_idx, p_el in enumerate(paragraphs):
        p_pr = p_el.find(f"{W}pPr")
        has_num_pr = False
        p_style_color: str | None = None
        if p_pr is not None:
            has_num_pr = p_pr.find(f"{W}numPr") is not None
            p_style_el = p_pr.find(f"{W}pStyle")
            if p_style_el is not None:
                p_style_color = style_colors.get(p_style_el.attrib.get(f"{W}val", ""))

        chars: list[str] = []
        flags: list[bool] = []

        for r_el in _iter_paragraph_runs(p_el):
            r_pr = r_el.find(f"{W}rPr")
            eff_color: str | None = p_style_color
            if r_pr is not None:
                r_style_el = r_pr.find(f"{W}rStyle")
                if r_style_el is not None:
                    rs_val = r_style_el.attrib.get(f"{W}val", "")
                    if rs_val in style_colors and style_colors[rs_val] is not None:
                        eff_color = style_colors[rs_val]
                color_el = r_pr.find(f"{W}color")
                if color_el is not None:
                    eff_color = _normalize_color_val(color_el.attrib.get(f"{W}val"))

            is_red = eff_color == RED_COLOR_HEX

            for child in r_el:
                ctag = child.tag
                if ctag == f"{W}t":
                    txt = child.text or ""
                    if txt:
                        chars.extend(txt)
                        flags.extend([is_red] * len(txt))
                elif ctag == f"{W}tab":
                    chars.append("\t")
                    flags.append(is_red)
                elif ctag in (f"{W}br", f"{W}cr"):
                    chars.append("\n")
                    flags.append(is_red)
                elif ctag == f"{W}noBreakHyphen":
                    chars.append("-")
                    flags.append(is_red)

        full_text = "".join(chars)
        if not full_text.strip():
            continue

        para_red_intervals = _compute_red_intervals(flags)

        # Split paragraph into logical lines on "\n" (<w:br/> / <w:cr/>)
        line_start = 0
        line_no = 0
        for idx, ch in enumerate(full_text):
            if ch == "\n":
                seg_text = full_text[line_start:idx]
                if seg_text.strip():
                    lines.append(
                        LineSpan(
                            para_idx=para_idx,
                            line_in_para=line_no,
                            start_in_para=line_start,
                            text=seg_text,
                            red_flags=tuple(flags[line_start:idx]),
                            has_num_pr=has_num_pr,
                            para_red_intervals=para_red_intervals,
                        )
                    )
                    line_no += 1
                line_start = idx + 1

        tail_text = full_text[line_start:]
        if tail_text.strip():
            lines.append(
                LineSpan(
                    para_idx=para_idx,
                    line_in_para=line_no,
                    start_in_para=line_start,
                    text=tail_text,
                    red_flags=tuple(flags[line_start:]),
                    has_num_pr=has_num_pr,
                    para_red_intervals=para_red_intervals,
                )
            )

    return lines


def _detect_section_type(text: str) -> str | None:
    """Detect section heading (单选 / 多选 / 判断), avoiding false hits on question stems."""
    s = text.strip()
    if not s or len(s) > 60:
        return None
    if s.endswith(("？", "?")):
        return None
    # Do not confuse an option line like "A. 判断标准" with a section heading
    if _OPT_START_PUNCT_RE.match(s):
        return None
    # Do not confuse numbered question stems like "12. 教练如何判断..." with section headings
    if _QUESTION_NUM_RE.match(s) and not _SECTION_NUM_PREFIX_RE.match(s):
        return None

    is_heading_shape = bool(
        _SECTION_NUM_PREFIX_RE.match(s) or _STANDALONE_SECTION_RE.match(s)
    )
    if not is_heading_shape:
        return None

    if "多项选择" in s or "多选" in s or "不定项" in s:
        return "多选"
    if "单项选择" in s or "单选" in s:
        return "单选"
    if "判断" in s or "是非" in s:
        return "判断"
    return None


def _normalize_letter(ch: str) -> str:
    return ch.translate(_FULLWIDTH_ASCII_TRANS).upper()


def _leading_option_label(text: str) -> tuple[str, int] | None:
    """If line starts with an option label A-F, return (LETTER, prefix_end_index)."""
    m = _OPT_START_PUNCT_RE.match(text)
    if m:
        letter = _normalize_letter(m.group(2) or m.group(3))
        return letter, m.end(1)
    m2 = _OPT_START_SPACE_RE.match(text)
    if m2:
        letter = _normalize_letter(m2.group(2))
        # Ensure there is actual option text after the space
        if text[m2.end(1) :].strip():
            return letter, m2.end(1)
    return None


def _make_slice(line: LineSpan, start: int, end: int) -> TextSlice:
    return TextSlice(
        para_idx=line.para_idx,
        start_in_para=line.start_in_para + start,
        text=line.text[start:end],
        red_flags=line.red_flags[start:end],
        para_red_intervals=line.para_red_intervals,
    )


def _split_inline_options(
    line: LineSpan,
    existing_opt_count: int,
    last_explicit_label: str | None,
) -> list[RawOption] | None:
    """Split a line containing one or more option labels (including missing-first inline A).

    Returns a list of RawOption if the line contains explicit option label(s), else None.
    """
    text = line.text
    # Collect candidate label matches: (match_start, prefix_end, letter)
    candidates: list[tuple[int, int, str]] = []

    leading = _leading_option_label(text)
    if leading is not None:
        candidates.append((0, leading[1], leading[0]))

    # Scan for inline matches with punctuation
    for m in _OPT_INLINE_PUNCT_RE.finditer(text):
        start = m.start()
        if candidates and start < candidates[0][1]:
            continue
        letter = _normalize_letter(m.group(1) or m.group(2))
        # Must be after leading whitespace if at start, or preceded by space/tab/CJK/punct
        if start > 0 and text[start - 1].isascii() and text[start - 1].isalnum():
            continue
        candidates.append((start, m.end(), letter))

    # Also scan for whitespace-separated options (e.g. "A 苹果   B 香蕉")
    for m in _OPT_INLINE_SPACE_RE.finditer(text):
        # The actual letter starts where group(1) starts
        letter_start = m.start(1)
        if any(c[0] <= letter_start < c[1] for c in candidates):
            continue
        letter = _normalize_letter(m.group(1))
        candidates.append((letter_start, m.end(), letter))

    if not candidates:
        return None

    # Sort by position and deduplicate overlapping spans
    candidates.sort(key=lambda item: (item[0], -item[1]))
    deduped: list[tuple[int, int, str]] = []
    for cand in candidates:
        if deduped and cand[0] < deduped[-1][1]:
            continue
        deduped.append(cand)

    # Filter to a valid strictly ascending sequence of option letters
    # Determine minimum acceptable first letter
    if leading is not None:
        # Line explicitly starts with an option label
        seq = [deduped[0]]
        for cand in deduped[1:]:
            if ord(cand[2]) > ord(seq[-1][2]):
                seq.append(cand)
        options: list[RawOption] = []
        for idx, (m_start, p_end, letter) in enumerate(seq):
            next_start = seq[idx + 1][0] if idx + 1 < len(seq) else len(text)
            opt = RawOption(
                explicit_label=letter,
                prefix_slices=[_make_slice(line, m_start, p_end)],
                body_slices=[_make_slice(line, p_end, next_start)],
            )
            options.append(opt)
        return options

    # No leading option label: check for missing-first inline option (e.g. "苹果  B. 香蕉  C. 橘子")
    # Valid only when the text before the first inline label is non-empty AND
    # the first inline label is >= 'B' (or > last_explicit_label).
    min_expected_ord = ord("B") if existing_opt_count == 0 else (
        ord(last_explicit_label) + 1 if last_explicit_label else ord("A") + existing_opt_count
    )
    filtered = [c for c in deduped if ord(c[2]) >= min_expected_ord]
    if not filtered:
        return None

    # Keep strictly increasing sequence starting from the first valid match
    seq = [filtered[0]]
    for cand in filtered[1:]:
        if ord(cand[2]) > ord(seq[-1][2]):
            seq.append(cand)

    prefix_text_before = text[: seq[0][0]]
    if not prefix_text_before.strip():
        return None

    # Avoid false inline split inside a question stem or prose sentence unless
    # the inline labels look like real options (either >= 2 sequential labels like B., C.
    # or first label is B. when existing_opt_count == 0 and text before isn't a question stem).
    if existing_opt_count == 0 and text.strip().endswith(("？", "?")):
        return None
    if len(seq) == 1 and seq[0][2] != chr(min_expected_ord):
        return None

    options = [
        RawOption(
            explicit_label=None,
            prefix_slices=[],
            body_slices=[_make_slice(line, 0, seq[0][0])],
            missing_label=True,
        )
    ]
    for idx, (m_start, p_end, letter) in enumerate(seq):
        next_start = seq[idx + 1][0] if idx + 1 < len(seq) else len(text)
        options.append(
            RawOption(
                explicit_label=letter,
                prefix_slices=[_make_slice(line, m_start, p_end)],
                body_slices=[_make_slice(line, p_end, next_start)],
            )
        )
    return options


def extract_snowboard_answer(stem: str) -> tuple[str, str]:
    """Extract trailing answer letters from snowboard stem and remove them from stem.

    Handles spaces/separators such as '？ C', '？A BD', '） AC', and '(A BD)' fallback.
    Returns (cleaned_stem, sorted_answer_letters).
    """
    raw = stem.strip()
    if not raw:
        return "", ""

    # Priority 1: trailing uppercase A-F letters after punctuation or whitespace
    m = _SB_TRAILING_ANS_RE.search(raw)
    if m:
        ans_raw = m.group(1).translate(_FULLWIDTH_ASCII_TRANS)
        letters = sorted(set(re.findall(r"[A-F]", ans_raw)))
        if letters:
            cleaned = raw[: m.start()].rstrip()
            return cleaned, "".join(letters)

    # Priority 2: answer letters inside trailing parentheses e.g. "属于（A BD）？"
    m2 = _SB_PAREN_ANS_RE.search(raw)
    if m2:
        ans_raw = m2.group(2).translate(_FULLWIDTH_ASCII_TRANS)
        letters = sorted(set(re.findall(r"[A-F]", ans_raw)))
        if letters:
            open_p, _, close_p, tail_punct = m2.group(1), m2.group(2), m2.group(3), m2.group(4)
            cleaned = (raw[: m2.start()] + open_p + " " + close_p + tail_punct).strip()
            return cleaned, "".join(letters)

    # Priority 3: fallback for A-F directly attached after CJK character with no space
    m3 = _SB_CJK_TRAILING_ANS_RE.search(raw)
    if m3:
        ans_raw = m3.group(1).translate(_FULLWIDTH_ASCII_TRANS)
        letters = sorted(set(re.findall(r"[A-F]", ans_raw)))
        if letters:
            cleaned = raw[: m3.start()].rstrip()
            return cleaned, "".join(letters)

    return raw, ""


def _looks_like_snowboard_stem(text: str) -> bool:
    s = text.strip()
    if not s:
        return False
    _, ans = extract_snowboard_answer(s)
    if ans:
        return True
    return bool(_STEM_END_RE.search(s) or _STEM_BLANK_RE.search(s))


def _looks_like_stem_complete(text: str, paper: str) -> bool:
    s = text.strip()
    if not s:
        return False
    if paper == "单板":
        _, ans = extract_snowboard_answer(s)
        if ans:
            return True
    return bool(_STEM_END_RE.search(s) or _STEM_BLANK_RE.search(s))


@dataclass
class _DraftQuestion:
    q_type: str | None
    raw_number: int | None
    stem_lines: list[LineSpan] = field(default_factory=list)
    options: list[RawOption] = field(default_factory=list)
    analysis_lines: list[str] = field(default_factory=list)
    para_indices: list[int] = field(default_factory=list)

    @property
    def last_explicit_label(self) -> str | None:
        for opt in reversed(self.options):
            if opt.explicit_label is not None:
                return opt.explicit_label
        return None


def _finalize_draft(
    draft: _DraftQuestion,
    paper: str,
    course_name: str,
    unparsed: list[UnparsedItem],
) -> ParsedQuestion | None:
    """Convert a _DraftQuestion into a ParsedQuestion or record it as unparsed."""
    stem_parts: list[str] = []
    for idx, sl in enumerate(draft.stem_lines):
        txt = sl.stripped
        if idx == 0:
            m = _QUESTION_NUM_RE.match(txt)
            if m:
                txt = m.group(3).strip()
        if txt:
            stem_parts.append(txt)
    original_stem = _smart_join(stem_parts).strip()

    # Determine question type
    q_type = draft.q_type

    # Finalize option texts and assign sequential keys A..F
    missing_labels: list[str] = []
    for idx, opt in enumerate(draft.options):
        opt.finalize_text()
        if idx < len(OPTION_KEYS):
            opt.key = OPTION_KEYS[idx]
        else:
            opt.key = chr(ord("A") + idx)
        if opt.missing_label or opt.explicit_label is None:
            missing_labels.append(opt.key)

    # Judge questions may have 0 options; single/multiple require >= 2 options
    if q_type != "判断" and len(draft.options) < 2:
        raw_dump = " / ".join(
            [sl.stripped for sl in draft.stem_lines]
            + [opt.text for opt in draft.options if opt.text]
        )
        first_para = draft.para_indices[0] if draft.para_indices else -1
        unparsed.append(
            UnparsedItem(
                para_idx=first_para,
                text=raw_dump,
                reason=f"未能切分出至少 2 个选项（仅识别到 {len(draft.options)} 个选项）",
            )
        )
        return None

    clean_stem = original_stem
    answer = ""
    spanning_groups: list[list[str]] = []
    partial_keys: list[str] = []
    suspicious: list[str] = []
    notes: list[str] = []

    if paper == "单板":
        if q_type == "判断":
            m_j = re.search(r"[（(\s]*(对|错|√|×|T|F)\s*[）)]?\s*$", original_stem)
            if m_j:
                tok = m_j.group(1)
                answer = "对" if tok in ("对", "√", "T") else "错"
                clean_stem = original_stem[: m_j.start()].strip()
        else:
            clean_stem, answer = extract_snowboard_answer(original_stem)
    else:
        # Ski paper: detect red text per option (non-whitespace overlap)
        for opt in draft.options:
            opt.compute_red_stats()
            if opt.is_partial_red:
                partial_keys.append(opt.key)

        answer = "".join(sorted(opt.key for opt in draft.options if opt.is_red))

        # Check continuous red runs spanning >= 2 distinct options within the same paragraph
        para_intervals_map: dict[int, tuple[tuple[int, int], ...]] = {}
        opt_positions: dict[str, set[tuple[int, int]]] = {}
        for opt in draft.options:
            pos_set = set(opt.nonws_positions())
            opt_positions[opt.key] = pos_set
            for sl in (*opt.prefix_slices, *opt.body_slices):
                para_intervals_map[sl.para_idx] = sl.para_red_intervals

        for p_idx, intervals in sorted(para_intervals_map.items()):
            for r_start, r_end in intervals:
                touched: list[str] = []
                for opt in draft.options:
                    for pos_p, pos_offset in opt_positions[opt.key]:
                        if pos_p == p_idx and r_start <= pos_offset < r_end:
                            touched.append(opt.key)
                            break
                if len(touched) >= 2:
                    touched_sorted = sorted(touched)
                    if touched_sorted not in spanning_groups:
                        spanning_groups.append(touched_sorted)

        if partial_keys or spanning_groups:
            notes.append(SUSPICIOUS_RED_NOTE)
            if spanning_groups:
                groups_str = "、".join("".join(g) for g in spanning_groups)
                suspicious.append(f"连续红字跨越多个选项：{groups_str}")
            if partial_keys:
                suspicious.append(f"选项仅部分文字为红：{','.join(partial_keys)}")

    # Infer type if no section heading existed
    if q_type is None:
        q_type = "多选" if len(answer) >= 2 else "单选"
        suspicious.append(f"所在段落无题型标题，按答案长度推断为「{q_type}」")

    # Validate answer & option count
    if not answer:
        suspicious.append("未识别到答案，请人工核对")
        notes.append("未识别到答案，请人工核对")
    else:
        if q_type == "单选" and len(answer) != 1:
            suspicious.append(f"单选题识别到 {len(answer)} 个答案（{answer}），请核对")
            notes.append(f"单选题识别到多答案({answer})，请核对")
        elif q_type == "多选" and len(answer) < 2:
            suspicious.append(f"多选题仅识别到 1 个答案（{answer}），请核对")
            notes.append(f"多选题仅识别到单答案({answer})，请核对")
        valid_keys = {opt.key for opt in draft.options}
        invalid_ans = [k for k in answer if q_type != "判断" and k not in valid_keys]
        if invalid_ans:
            suspicious.append(f"答案包含不存在的选项：{','.join(invalid_ans)}")
            notes.append(f"答案超出选项范围({','.join(invalid_ans)})，请核对")

    if q_type != "判断" and len(draft.options) > 6:
        suspicious.append(f"选项数量为 {len(draft.options)} 个，超过模板上限 6 个")
        notes.append("选项数超过6个，请核对")

    q = ParsedQuestion(
        paper=paper,
        course_name=course_name,
        q_type=q_type,
        stem=clean_stem,
        original_stem=original_stem,
        options=draft.options if q_type != "判断" else [],
        answer=answer,
        original_answer=answer,
        category=DEFAULT_CATEGORY,
        analysis=_smart_join(draft.analysis_lines),
        notes=notes,
        raw_number=draft.raw_number,
        missing_option_labels=missing_labels,
        spanning_red_groups=spanning_groups,
        partial_red_keys=partial_keys,
        suspicious_reasons=suspicious,
        para_indices=list(draft.para_indices),
    )
    return q


def _line_starts_with_option_letter(line: LineSpan) -> str | None:
    lead = _leading_option_label(line.text)
    return lead[0] if lead is not None else None


def _is_question_boundary_ahead(line: LineSpan) -> bool:
    s = line.stripped
    return bool(_detect_section_type(s) or _QUESTION_NUM_RE.match(s))


def _unlabelled_lines_before_next_boundary(
    lines: Sequence[LineSpan], start_idx: int
) -> tuple[int, bool]:
    """Count consecutive non-boundary lines starting at start_idx, and whether any has an explicit option label."""
    count = 0
    has_explicit_opt = False
    for j in range(start_idx, len(lines)):
        ln = lines[j]
        if _is_question_boundary_ahead(ln):
            break
        if _ANALYSIS_LINE_RE.match(ln.stripped):
            break
        if _line_starts_with_option_letter(ln) is not None:
            has_explicit_opt = True
        count += 1
    return count, has_explicit_opt


def parse_paper(docx_path: Path, paper: str, course_name: str) -> PaperParseResult:
    """Parse one .docx exam paper into structured questions + unparsed paragraphs."""
    lines = read_docx_lines(docx_path)
    result = PaperParseResult(paper=paper, source_path=docx_path, course_name=course_name)

    current_section: str | None = None
    in_content = False
    draft: _DraftQuestion | None = None

    def flush_draft() -> None:
        nonlocal draft
        if draft is not None:
            q = _finalize_draft(draft, paper, course_name, result.unparsed)
            if q is not None:
                result.questions.append(q)
            draft = None

    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        s = line.stripped

        # 1. Section heading
        sec_type = _detect_section_type(s)
        if sec_type is not None:
            flush_draft()
            current_section = sec_type
            in_content = True
            i += 1
            continue

        # 2. Optional analysis line
        m_ana = _ANALYSIS_LINE_RE.match(s)
        if m_ana and draft is not None:
            draft.analysis_lines.append(m_ana.group(1).strip())
            draft.para_indices.append(line.para_idx)
            i += 1
            continue

        # 3. Explicit numbered question start
        m_qnum = _QUESTION_NUM_RE.match(s)
        if m_qnum:
            num_val = int(m_qnum.group(1) or m_qnum.group(2))
            flush_draft()
            in_content = True
            draft = _DraftQuestion(
                q_type=current_section,
                raw_number=num_val,
                stem_lines=[line],
                para_indices=[line.para_idx],
            )
            i += 1
            continue

        # 4. Lines before the first section or first numbered question -> paper title / metadata
        if not in_content:
            result.ignored_headers.append(s)
            i += 1
            continue

        # 5. Inside a section, but no active draft yet
        if draft is None:
            # Skip short parenthetical score/instruction notes directly under a section header
            if _PURE_NOTE_LINE_RE.match(s) and (
                i + 1 < n and _QUESTION_NUM_RE.match(lines[i + 1].stripped)
            ):
                result.ignored_headers.append(s)
                i += 1
                continue

            # Start an unnumbered question if followed by options or looks like a stem
            next_opt = _line_starts_with_option_letter(lines[i + 1]) if i + 1 < n else None
            if (
                next_opt in ("A", "B")
                or _looks_like_stem_complete(s, paper)
                or current_section == "判断"
            ):
                draft = _DraftQuestion(
                    q_type=current_section,
                    raw_number=None,
                    stem_lines=[line],
                    para_indices=[line.para_idx],
                )
            else:
                result.unparsed.append(
                    UnparsedItem(
                        para_idx=line.para_idx,
                        text=s,
                        reason="章节内未能归属到任何题目的孤立段落",
                    )
                )
            i += 1
            continue

        # 6. We have an active draft question!
        # Check if this line starts with or contains explicit option label(s).
        inline_opts = _split_inline_options(
            line,
            existing_opt_count=len(draft.options),
            last_explicit_label=draft.last_explicit_label,
        )
        if inline_opts is not None:
            # Guard: if draft already has >= 2 options and this line starts with 'A',
            # that would mean a new question's options started without a stem — rare,
            # but we only attach if letter doesn't restart an already-populated question
            # unless draft has 0 options.
            if (
                len(draft.options) >= 2
                and inline_opts[0].explicit_label == "A"
                and any(o.explicit_label == "A" for o in draft.options)
            ):
                # Unparsable stem-less option block
                flush_draft()
                result.unparsed.append(
                    UnparsedItem(
                        para_idx=line.para_idx,
                        text=s,
                        reason="出现重复的选项A但前方缺少题干",
                    )
                )
                i += 1
                continue
            draft.options.extend(inline_opts)
            draft.para_indices.append(line.para_idx)
            i += 1
            continue

        # 7. Unlabelled line while inside an active draft question.
        # Disambiguate carefully using lookahead!
        next_line = lines[i + 1] if i + 1 < n else None
        next_opt_letter = (
            _line_starts_with_option_letter(next_line) if next_line is not None else None
        )
        next2_opt_letter = (
            _line_starts_with_option_letter(lines[i + 2]) if i + 2 < n else None
        )

        # Case 7a: Draft already has >= 2 options -> check if THIS line is a new UNNUMBERED question!
        if len(draft.options) >= 2:
            is_new_unnumbered_q = False
            if next_opt_letter == "A":
                is_new_unnumbered_q = True
            elif next_opt_letter is None and next2_opt_letter == "B" and _looks_like_stem_complete(s, paper):
                is_new_unnumbered_q = True
            elif (
                (paper == "单板" and _looks_like_snowboard_stem(s))
                or (s.endswith(("？", "?")) and (next_line is None or not _is_question_boundary_ahead(next_line)))
            ):
                # Only treat as new question if there are lines after it (for options)
                if next_line is not None and not _is_question_boundary_ahead(next_line):
                    is_new_unnumbered_q = True

            if is_new_unnumbered_q:
                flush_draft()
                draft = _DraftQuestion(
                    q_type=current_section,
                    raw_number=None,
                    stem_lines=[line],
                    para_indices=[line.para_idx],
                )
                i += 1
                continue

        # Case 7b: Draft has 0 options so far -> either missing option A, all-unlabelled options, or stem continuation
        if len(draft.options) == 0:
            if next_opt_letter == "B":
                # Immediately followed by B. -> this line is missing option A!
                draft.options.append(
                    RawOption(
                        explicit_label=None,
                        prefix_slices=[],
                        body_slices=[_make_slice(line, 0, len(line.text))],
                        missing_label=True,
                    )
                )
                draft.para_indices.append(line.para_idx)
                i += 1
                continue

            if next_opt_letter == "A":
                # Followed by A. -> this line is a continuation of the stem!
                draft.stem_lines.append(line)
                draft.para_indices.append(line.para_idx)
                i += 1
                continue

            # Check if ALL remaining lines before the next question lack explicit option labels
            # (e.g. Word auto-numbered options <w:numPr> or all-missing labels)
            rem_count, has_explicit = _unlabelled_lines_before_next_boundary(lines, i)
            stem_so_far = _smart_join([sl.stripped for sl in draft.stem_lines])
            if (
                not has_explicit
                and rem_count >= 2
                and (line.has_num_pr or _looks_like_stem_complete(stem_so_far, paper))
            ):
                draft.options.append(
                    RawOption(
                        explicit_label=None,
                        prefix_slices=[],
                        body_slices=[_make_slice(line, 0, len(line.text))],
                        missing_label=True,
                    )
                )
                draft.para_indices.append(line.para_idx)
                i += 1
                continue

            # Otherwise treat as multi-paragraph stem continuation
            draft.stem_lines.append(line)
            draft.para_indices.append(line.para_idx)
            i += 1
            continue

        # Case 7c: Draft already has >= 1 option(s) -> check if this line is:
        #   (i) a missing option when all options are unlabelled (e.g. Word list numbering),
        #   (ii) a missing middle option (e.g. after A, before C -> missing B), OR
        #   (iii) a continuation paragraph of the previous option!
        last_opt = draft.options[-1]

        # (i) All options so far are unlabelled (e.g. Word auto-list) and no explicit label ahead
        all_unlabelled = all(o.missing_label for o in draft.options)
        if all_unlabelled and (line.has_num_pr or next_opt_letter is None):
            _, has_explicit = _unlabelled_lines_before_next_boundary(lines, i)
            if not has_explicit:
                draft.options.append(
                    RawOption(
                        explicit_label=None,
                        prefix_slices=[],
                        body_slices=[_make_slice(line, 0, len(line.text))],
                        missing_label=True,
                    )
                )
                draft.para_indices.append(line.para_idx)
                i += 1
                continue

        # (ii) Missing middle option: previous explicit label is X and next line is X+2 (e.g. A -> unlabelled -> C)
        if (
            last_opt.explicit_label is not None
            and next_opt_letter is not None
            and ord(next_opt_letter) == ord(last_opt.explicit_label) + 2
        ):
            draft.options.append(
                RawOption(
                    explicit_label=None,
                    prefix_slices=[],
                    body_slices=[_make_slice(line, 0, len(line.text))],
                    missing_label=True,
                )
            )
            draft.para_indices.append(line.para_idx)
            i += 1
            continue

        # (iii) Multi-paragraph continuation of the current (last) option
        last_opt.body_slices.append(_make_slice(line, 0, len(line.text)))
        draft.para_indices.append(line.para_idx)
        i += 1

    flush_draft()

    # Assign sequential source_ref per section type and record numbering anomalies
    seq_counter: dict[str, int] = collections.Counter()
    last_raw_num_by_type: dict[str, int | None] = {}
    for q in result.questions:
        seq_counter[q.q_type] += 1
        seq = seq_counter[q.q_type]
        q.source_ref = f"{paper}-{q.q_type}-{seq}"

        prev_raw = last_raw_num_by_type.get(q.q_type)
        if q.raw_number is None:
            q.renumbered_reason = f"原题号缺失，已重编为 {q.source_ref}"
        elif prev_raw is None and q.raw_number != 1:
            q.renumbered_reason = f"原首题题号为 {q.raw_number}（非 1），已重编为 {q.source_ref}"
        elif prev_raw is not None and q.raw_number != prev_raw + 1:
            q.renumbered_reason = (
                f"原题号不连续（前题 {prev_raw} -> 本题 {q.raw_number}），已重编为 {q.source_ref}"
            )
        if q.raw_number is not None:
            last_raw_num_by_type[q.q_type] = q.raw_number

    return result


# ---------------------------------------------------------------------------
# D-01 Cross-Paper Conflict Handling (rules.md D-01, T-14 item 6)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _D01RuleSpec:
    rule_id: str
    title: str
    expected_sb_ans: str
    expected_ski_ans: str
    normalize_option_c_from: str | None = None
    normalize_option_c_to: str | None = None


_D01_RULES: tuple[_D01RuleSpec, ...] = (
    _D01RuleSpec(
        rule_id="D-01-1",
        title="儿童教学法",
        expected_sb_ans="AD",
        expected_ski_ans="ACD",
    ),
    _D01RuleSpec(
        rule_id="D-01-2",
        title="教学循环「实践」",
        expected_sb_ans="AB",
        expected_ski_ans="ABC",
    ),
    _D01RuleSpec(
        rule_id="D-01-3",
        title="张三学习偏好",
        expected_sb_ans="AC",
        expected_ski_ans="ABC",
        normalize_option_c_from="模仿型",
        normalize_option_c_to="实践型",
    ),
)


def _matches_d01_keyword(rule_id: str, q: ParsedQuestion) -> bool:
    stem = q.stem
    if rule_id == "D-01-1":
        return ("儿童教学" in stem) or ("儿童" in stem and "教学" in stem)
    if rule_id == "D-01-2":
        return ("教学循环" in stem and "实践" in stem) or ("实践" in stem)
    if rule_id == "D-01-3":
        if "张三" in stem:
            return True
        if "学习偏好" in stem:
            opt_c = q.option_map().get("C", "")
            return ("模仿" in opt_c) or ("实践" in opt_c)
        return False
    return False


def _pick_d01_pair(
    rule: _D01RuleSpec,
    sb_questions: Sequence[ParsedQuestion],
    ski_questions: Sequence[ParsedQuestion],
    used_sb: set[int],
    used_ski: set[int],
) -> tuple[ParsedQuestion | None, ParsedQuestion | None]:
    sb_cands = [
        q for idx, q in enumerate(sb_questions)
        if idx not in used_sb and _matches_d01_keyword(rule.rule_id, q)
    ]
    ski_cands = [
        q for idx, q in enumerate(ski_questions)
        if idx not in used_ski and _matches_d01_keyword(rule.rule_id, q)
    ]

    # Prefer exact normalized stem match with expected answer conflict pattern
    best_pair: tuple[int, ParsedQuestion, ParsedQuestion] | None = None
    for sb_q in sb_cands:
        sb_norm = normalize_stem(sb_q.stem)
        for ski_q in ski_cands:
            ski_norm = normalize_stem(ski_q.stem)
            score = 0
            if sb_norm == ski_norm:
                score += 10
            if rule.rule_id == "D-01-2" and "教学循环" in sb_q.stem and "教学循环" in ski_q.stem:
                score += 6
            if sb_q.original_answer == rule.expected_sb_ans:
                score += 4
            if ski_q.original_answer == rule.expected_ski_ans:
                score += 4
            if sb_q.original_answer != ski_q.original_answer:
                score += 3
            if rule.rule_id == "D-01-3":
                if "模仿" in sb_q.option_map().get("C", ""):
                    score += 5
                if "实践" in ski_q.option_map().get("C", ""):
                    score += 5
            if best_pair is None or score > best_pair[0]:
                best_pair = (score, sb_q, ski_q)

    if best_pair is not None:
        return best_pair[1], best_pair[2]

    # Fallback: single-side match if only one paper contains the question
    return (sb_cands[0] if len(sb_cands) == 1 else None, ski_cands[0] if len(ski_cands) == 1 else None)


def apply_d01_and_detect_conflicts(
    sb_result: PaperParseResult,
    ski_result: PaperParseResult,
) -> tuple[list[D01MatchReport], list[tuple[ParsedQuestion, ParsedQuestion]]]:
    """Apply D-01 rules to the 3 known conflict questions and report any other conflicts (read-only)."""
    d01_reports: list[D01MatchReport] = []
    used_sb: set[int] = set()
    used_ski: set[int] = set()
    d01_sb_ids: set[int] = set()
    d01_ski_ids: set[int] = set()

    sb_index = {id(q): idx for idx, q in enumerate(sb_result.questions)}
    ski_index = {id(q): idx for idx, q in enumerate(ski_result.questions)}

    for rule in _D01_RULES:
        sb_q, ski_q = _pick_d01_pair(
            rule, sb_result.questions, ski_result.questions, used_sb, used_ski
        )
        rep = D01MatchReport(
            rule_id=rule.rule_id,
            title=rule.title,
            expected_sb_ans=rule.expected_sb_ans,
            expected_ski_ans=rule.expected_ski_ans,
            sb_question=sb_q,
            ski_question=ski_q,
        )

        if sb_q is not None:
            used_sb.add(sb_index[id(sb_q)])
            d01_sb_ids.add(id(sb_q))
        if ski_q is not None:
            used_ski.add(ski_index[id(ski_q)])
            d01_ski_ids.add(id(ski_q))

        if sb_q is not None and ski_q is not None:
            sb_orig_ans = sb_q.original_answer
            ski_orig_ans = ski_q.original_answer

            # Adopt ski answer on snowboard copy per v7 / D-01
            if ski_orig_ans:
                if sb_orig_ans != ski_orig_ans:
                    sb_q.answer = ski_orig_ans
                    rep.applied_answer_sync = True
                    sb_q.add_note(
                        f"D-01跨卷冲突待老师确认：单板原答案{sb_orig_ans or '无'}，"
                        f"双板答案{ski_orig_ans}（暂按双板答案导入，待审核）"
                    )
                    ski_q.add_note(
                        f"D-01跨卷冲突待老师确认：单板原答案{sb_orig_ans or '无'}，"
                        f"双板答案{ski_orig_ans}（待审核）"
                    )
                    rep.status_note = (
                        f"已按 D-01 将单板导入答案由 {sb_orig_ans or '无'} 调整为双板答案 {ski_orig_ans}，已备注两卷原答案"
                    )
                else:
                    sb_q.add_note(
                        f"D-01关注题：两卷当前识别答案一致（{sb_orig_ans}），请老师复核"
                    )
                    ski_q.add_note(
                        f"D-01关注题：两卷当前识别答案一致（{ski_orig_ans}），请老师复核"
                    )
                    rep.status_note = f"两卷识别答案一致（{sb_orig_ans}），无需改答案，已提醒复核"

            # Special D-01-3 rule: normalize snowboard option C from 模仿型 -> 实践型
            if rule.normalize_option_c_from and rule.normalize_option_c_to:
                opt_c = next((o for o in sb_q.options if o.key == "C"), None)
                if opt_c is not None and rule.normalize_option_c_from in opt_c.text:
                    orig_c = opt_c.original_text
                    opt_c.text = opt_c.text.replace(
                        rule.normalize_option_c_from, rule.normalize_option_c_to
                    )
                    rep.applied_option_c_norm = True
                    sb_q.add_note(
                        f"选项C原文「{orig_c}」已按D-01统一为「{opt_c.text}」"
                    )
                    rep.status_note += f"；单板选项C已由「{orig_c}」统一为「{opt_c.text}」"
        else:
            rep.status_note = "未同时在两卷中匹配到该题，请人工核对"

        d01_reports.append(rep)

    # Detect any OTHER cross-paper conflicts (NEVER alter answers outside D-01!)
    other_conflicts: list[tuple[ParsedQuestion, ParsedQuestion]] = []
    ski_by_norm: dict[str, list[ParsedQuestion]] = collections.defaultdict(list)
    for sq in ski_result.questions:
        ski_by_norm[normalize_stem(sq.stem)].append(sq)

    for sb_q in sb_result.questions:
        if id(sb_q) in d01_sb_ids:
            continue
        norm = normalize_stem(sb_q.stem)
        for ski_q in ski_by_norm.get(norm, []):
            if id(ski_q) in d01_ski_ids:
                continue
            sb_ans_texts = {
                sb_q.option_map().get(k, "").strip() for k in sb_q.answer
            }
            ski_ans_texts = {
                ski_q.option_map().get(k, "").strip() for k in ski_q.answer
            }
            if sb_ans_texts != ski_ans_texts or sb_q.answer != ski_q.answer:
                other_conflicts.append((sb_q, ski_q))
                msg = (
                    f"非D-01跨卷答案不一致（未改动答案）："
                    f"单板={sb_q.answer}，双板={ski_q.answer}，请老师核对"
                )
                sb_q.add_note(msg)
                ski_q.add_note(msg)
                sb_q.suspicious_reasons.append(msg)
                ski_q.suspicious_reasons.append(msg)

    return d01_reports, other_conflicts


# ---------------------------------------------------------------------------
# Excel & Report Writers
# ---------------------------------------------------------------------------


def _write_safe_cell(ws: openpyxl.worksheet.worksheet.Worksheet, row: int, col: int, value: str) -> None:
    """Write text safely without Excel formula injection (api.md §6)."""
    cell = ws.cell(row=row, column=col)
    cell.value = value
    if isinstance(value, str):
        cell.data_type = "s"


def write_questions_xlsx(questions: Sequence[ParsedQuestion], output_path: Path) -> None:
    """Write questions to a standard 14-column Excel file matching api.md §6 and T-13."""
    wb = openpyxl.Workbook()
    try:
        ws = wb.active
        ws.title = QUESTIONS_SHEET_NAME
        ws.freeze_panes = "A2"

        header_font = Font(bold=True)
        header_fill = PatternFill(fill_type="solid", start_color="E8F0FE", end_color="E8F0FE")
        for col_idx, header in enumerate(TEMPLATE_HEADERS, start=1):
            cell = ws.cell(row=1, column=col_idx, value=header)
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = Alignment(horizontal="center", vertical="center")

        for row_idx, q in enumerate(questions, start=2):
            opt_map = q.option_map()
            row_values = [
                q.course_name,
                q.q_type,
                q.stem,
                opt_map.get("A", ""),
                opt_map.get("B", ""),
                opt_map.get("C", ""),
                opt_map.get("D", ""),
                opt_map.get("E", ""),
                opt_map.get("F", ""),
                q.answer,
                q.category,
                q.analysis,
                q.source_ref,
                q.note_text,
            ]
            for col_idx, val in enumerate(row_values, start=1):
                _write_safe_cell(ws, row_idx, col_idx, val)

        col_widths = {
            1: 14,
            2: 8,
            3: 48,
            4: 22,
            5: 22,
            6: 22,
            7: 22,
            8: 16,
            9: 16,
            10: 10,
            11: 12,
            12: 24,
            13: 16,
            14: 44,
        }
        for col_idx, width in col_widths.items():
            ws.column_dimensions[openpyxl.utils.get_column_letter(col_idx)].width = width

        output_path.parent.mkdir(parents=True, exist_ok=True)
        wb.save(output_path)
    finally:
        wb.close()


def _format_options_md(q: ParsedQuestion, use_original: bool = True) -> list[str]:
    lines: list[str] = []
    for opt in q.options:
        txt = opt.original_text if use_original else opt.text
        extra = ""
        if q.paper == "双板":
            red_mark = "（红字）" if opt.is_red else ""
            if opt.is_partial_red:
                red_mark = f"（部分红字：{opt.red_text_summary()}）"
            extra = f" {red_mark}" if red_mark else ""
        elif use_original and opt.original_text != opt.text:
            extra = f" （导入统一为：{opt.text}）"
        lines.append(f"  - {opt.key}. {txt}{extra}")
    return lines


def render_report_md(conv: ConversionResult, output_dir: Path) -> str:
    """Render report.md with counts, D-01 side-by-side originals, suspicious items, and unparsed paragraphs."""
    sb = conv.snowboard
    ski = conv.ski

    counts: dict[tuple[str, str], int] = collections.Counter()
    for q in sb.questions:
        counts[("单板", q.q_type)] += 1
    for q in ski.questions:
        counts[("双板", q.q_type)] += 1

    lines: list[str] = [
        "# Word 试卷转标准 Excel 核对报告（T-14）",
        "",
        "## 1. 转换概览",
        "",
        f"- 单板原卷：`{sb.source_path.name}` -> 输出：`{(output_dir / SNOWBOARD_OUTPUT_NAME).name}`（课程名称：`{sb.course_name}`）",
        f"- 双板原卷：`{ski.source_path.name}` -> 输出：`{(output_dir / SKI_OUTPUT_NAME).name}`（课程名称：`{ski.course_name}`）",
        f"- 类别列统一填写：`{DEFAULT_CATEGORY}`（D-03）",
        "- 导入后所有题目默认处于「待审核」，多选题须逐题核对通过（R-28）。",
        "",
        "## 2. 各题型题数统计",
        "",
        "| 试卷 | 题型 | 实际题数 | 预期题数（原卷基准） | 状态 |",
        "|---|---|---:|---:|---|",
    ]

    all_types = sorted(
        set(EXPECTED_REAL_COUNTS.keys()) | set(counts.keys()),
        key=lambda x: (0 if x[0] == "单板" else 1, 0 if x[1] == "单选" else 1 if x[1] == "多选" else 2),
    )
    count_mismatch = False
    for paper_name, q_type in all_types:
        actual = counts.get((paper_name, q_type), 0)
        expected = EXPECTED_REAL_COUNTS.get((paper_name, q_type))
        if expected is None:
            exp_str = "-"
            status = "额外题型"
        elif actual == expected:
            exp_str = str(expected)
            status = "一致"
        else:
            exp_str = str(expected)
            status = f"不一致（差 {actual - expected:+d}）"
            count_mismatch = True
        lines.append(f"| {paper_name} | {q_type} | {actual} | {exp_str} | {status} |")

    lines.append(
        f"| **合计** | 全部 | **{len(sb.questions) + len(ski.questions)}** | **71** | "
        f"{'全部一致' if not count_mismatch else '存在差异，请检查下方无法切分段落'} |"
    )
    lines.append("")

    # Section 3: D-01 conflict questions side-by-side comparison
    lines.extend([
        "## 3. D-01 三道跨卷冲突题原文对照（待出题老师拍板）",
        "",
        "> 规则（D-01）：单板卷暂按双板答案导入并在备注列写明两卷原答案；「张三学习偏好」单板选项 C 统一为「实践型」并在备注保留原文「模仿型」。",
        "",
    ])

    for rep in conv.d01_matches:
        lines.append(f"### {rep.rule_id}：{rep.title}")
        lines.append("")
        lines.append(f"- 处理状态：{rep.status_note}")
        lines.append("")
        lines.append("| 项目 | 单板卷（原文） | 双板卷（原文） |")
        lines.append("|---|---|---|")
        sb_q = rep.sb_question
        ski_q = rep.ski_question
        lines.append(
            f"| 来源题号 | {sb_q.source_ref if sb_q else '未匹配'} | {ski_q.source_ref if ski_q else '未匹配'} |"
        )
        lines.append(
            f"| 题干原文 | {(sb_q.original_stem.replace('|', '｜')) if sb_q else '—'} | "
            f"{(ski_q.original_stem.replace('|', '｜')) if ski_q else '—'} |"
        )
        lines.append(
            f"| 原卷答案 | {sb_q.original_answer if sb_q else '—'} | {ski_q.original_answer if ski_q else '—'} |"
        )
        lines.append(
            f"| 导入答案 | {sb_q.answer if sb_q else '—'} | {ski_q.answer if ski_q else '—'} |"
        )
        lines.append(
            f"| 备注 | {(sb_q.note_text.replace('|', '｜')) if sb_q else '—'} | "
            f"{(ski_q.note_text.replace('|', '｜')) if ski_q else '—'} |"
        )
        lines.append("")
        if sb_q is not None:
            lines.append("**单板卷选项原文：**")
            lines.extend(_format_options_md(sb_q, use_original=True))
            lines.append("")
        if ski_q is not None:
            lines.append("**双板卷选项原文：**")
            lines.extend(_format_options_md(ski_q, use_original=True))
            lines.append("")

    # Section 4: Suspicious items
    lines.extend([
        "## 4. 存疑题目清单（红字多标嫌疑、答案异常、非 D-01 跨卷冲突）",
        "",
    ])

    suspicious_qs = [
        q for q in (*sb.questions, *ski.questions) if q.suspicious_reasons
    ]
    if not suspicious_qs:
        lines.append("无存疑题目。")
        lines.append("")
    else:
        for q in suspicious_qs:
            lines.append(f"- **{q.source_ref}**（{q.q_type}，识别答案：`{q.answer or '空'}`）")
            lines.append(f"  - 题干：{q.stem}")
            lines.append(f"  - 存疑原因：{'；'.join(q.suspicious_reasons)}")
            if q.paper == "双板":
                lines.append("  - 选项与红字分布：")
                for opt in q.options:
                    lines.append(f"    - {opt.key}. {opt.red_text_summary()}")
        lines.append("")

    # Section 5: Option letter & question number repairs
    lines.extend([
        "## 5. 自动补全记录（选项字母缺失 / 题号缺失或不连续）",
        "",
    ])
    repair_lines: list[str] = []
    for q in (*sb.questions, *ski.questions):
        parts: list[str] = []
        if q.renumbered_reason:
            parts.append(q.renumbered_reason)
        if q.missing_option_labels:
            parts.append(f"选项缺字母已按顺序补全：{','.join(q.missing_option_labels)}")
        if parts:
            repair_lines.append(f"- **{q.source_ref}**：{'；'.join(parts)}")
    if not repair_lines:
        lines.append("无补全记录。")
    else:
        lines.extend(repair_lines)
    lines.append("")

    # Section 6: Unparsed paragraphs
    lines.extend([
        "## 6. 无法切分的段落",
        "",
    ])
    all_unparsed: list[tuple[str, UnparsedItem]] = [
        ("单板", u) for u in sb.unparsed
    ] + [("双板", u) for u in ski.unparsed]

    if not all_unparsed:
        lines.append("无无法切分的段落。")
    else:
        for paper_name, item in all_unparsed:
            lines.append(
                f"- [{paper_name} 第 {item.para_idx + 1} 段] {item.reason}：`{item.text}`"
            )
    lines.append("")

    return "\n".join(lines)


def convert_directory(
    input_dir: Path,
    output_dir: Path,
    snowboard_course: str = DEFAULT_SNOWBOARD_COURSE,
    ski_course: str = DEFAULT_SKI_COURSE,
) -> ConversionResult:
    """Validate original .docx inputs (read-only), convert both papers, and write xlsx + report.md."""
    sb_path = input_dir / SNOWBOARD_FILENAME
    ski_path = input_dir / SKI_FILENAME

    missing: list[Path] = []
    if not sb_path.is_file():
        missing.append(sb_path)
    if not ski_path.is_file():
        missing.append(ski_path)

    if missing:
        missing_desc = "\n".join(f"  - {p.name}（期望路径：{p}）" for p in missing)
        raise FileNotFoundError(
            "缺少原始 Word 试卷文件，已拒绝转换（不编造题目、不生成虚假输出）：\n"
            + missing_desc
        )

    sb_res = parse_paper(sb_path, paper="单板", course_name=snowboard_course)
    ski_res = parse_paper(ski_path, paper="双板", course_name=ski_course)

    d01_reports, other_conflicts = apply_d01_and_detect_conflicts(sb_res, ski_res)
    conv = ConversionResult(
        snowboard=sb_res,
        ski=ski_res,
        d01_matches=d01_reports,
        other_conflicts=other_conflicts,
    )

    output_dir.mkdir(parents=True, exist_ok=True)
    write_questions_xlsx(sb_res.questions, output_dir / SNOWBOARD_OUTPUT_NAME)
    write_questions_xlsx(ski_res.questions, output_dir / SKI_OUTPUT_NAME)

    report_text = render_report_md(conv, output_dir)
    (output_dir / REPORT_OUTPUT_NAME).write_text(report_text, encoding="utf-8")

    return conv


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="将单板、双板两份 Word 理论考试试卷一次性转换为标准题库 Excel 与核对报告（T-14）。"
    )
    parser.add_argument("input_dir", type=Path, help="存放两份原卷 .docx 的输入目录（只读）")
    parser.add_argument("output_dir", type=Path, help="输出标准 .xlsx 与 report.md 的目录")
    parser.add_argument(
        "--snowboard-course",
        default=DEFAULT_SNOWBOARD_COURSE,
        help=f"单板题库的「课程名称」列取值（默认：{DEFAULT_SNOWBOARD_COURSE}）",
    )
    parser.add_argument(
        "--ski-course",
        default=DEFAULT_SKI_COURSE,
        help=f"双板题库的「课程名称」列取值（默认：{DEFAULT_SKI_COURSE}）",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    try:
        conv = convert_directory(
            input_dir=args.input_dir,
            output_dir=args.output_dir,
            snowboard_course=args.snowboard_course,
            ski_course=args.ski_course,
        )
    except FileNotFoundError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    except (zipfile.BadZipFile, ET.ParseError, OSError) as exc:
        print(f"错误：读取 Word 文件失败：{exc}", file=sys.stderr)
        return 3

    sb_n = len(conv.snowboard.questions)
    ski_n = len(conv.ski.questions)
    print(
        f"转换完成：单板 {sb_n} 题、双板 {ski_n} 题，已写入 {args.output_dir} "
        f"（{SNOWBOARD_OUTPUT_NAME}、{SKI_OUTPUT_NAME}、{REPORT_OUTPUT_NAME}）"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
