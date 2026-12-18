"""Unit tests for tools/docx2xlsx/convert.py (T-14)."""

from __future__ import annotations

import collections
import hashlib
import sys
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape

import openpyxl
import pytest

# Allow running pytest from either repo root or tools/docx2xlsx
_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

import convert  # noqa: E402

_CONTENT_TYPES_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
  <Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>
</Types>
"""

_RELS_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
</Relationships>
"""


def _run_xml(
    text: str,
    *,
    color: str | None = None,
    r_style: str | None = None,
    br_after: bool = False,
    tab_after: bool = False,
) -> str:
    rpr_parts: list[str] = []
    if r_style:
        rpr_parts.append(f'<w:rStyle w:val="{escape(r_style)}"/>')
    if color:
        rpr_parts.append(f'<w:color w:val="{escape(color)}"/>')
    rpr = f"<w:rPr>{''.join(rpr_parts)}</w:rPr>" if rpr_parts else ""

    inner: list[str] = []
    if text:
        inner.append(f'<w:t xml:space="preserve">{escape(text)}</w:t>')
    if tab_after:
        inner.append("<w:tab/>")
    if br_after:
        inner.append("<w:br/>")
    return f"<w:r>{rpr}{''.join(inner)}</w:r>"


def _para_xml(
    runs: list[str] | str,
    *,
    num_pr: bool = False,
    extra_xml: str = "",
) -> str:
    ppr = "<w:pPr><w:numPr><w:ilvl w:val=\"0\"/><w:numId w:val=\"1\"/></w:numPr></w:pPr>" if num_pr else ""
    body = _run_xml(runs) if isinstance(runs, str) else "".join(runs)
    return f"<w:p>{ppr}{body}{extra_xml}</w:p>"


def _write_docx(path: Path, paragraphs_xml: list[str], styles_xml: str | None = None) -> Path:
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body>"
        + "".join(paragraphs_xml)
        + "</w:body></w:document>"
    )
    default_styles = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "</w:styles>"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", _CONTENT_TYPES_XML)
        zf.writestr("_rels/.rels", _RELS_XML)
        zf.writestr("word/document.xml", doc_xml)
        zf.writestr("word/styles.xml", styles_xml or default_styles)
    return path


def test_snowboard_trailing_answers_with_spaces_and_acronym_safety(tmp_path: Path) -> None:
    """Cover T-14 required case: trailing answer letters with spaces ('？ C', '？A BD', '） AC')."""
    sb_docx = _write_docx(
        tmp_path / convert.SNOWBOARD_FILENAME,
        [
            _para_xml("单板理论考试试卷"),
            _para_xml("一、单选题"),
            _para_xml("1. 关于 PSIA 体系的核心理念是什么？ C"),
            _para_xml("A. 速度第一   B. 难度第一   C. 安全与乐趣   D. 装备第一"),
            _para_xml("2. 滑行前的热身属于（ ） A"),
            _para_xml("A. 安全准备"),
            _para_xml("B. 结束阶段"),
            _para_xml("二、多选题"),
            _para_xml("1. 以下哪些属于有效指导原则？A BD"),
            _para_xml("A. 简洁清晰  B. 因材施教  C. 随意示范  D. 及时反馈"),
            _para_xml("2. 教学安全注意事项包括哪些（ ）　Ｄ　Ｂ"),
            _para_xml("A. 忽略地形  B. 控制速度  C. 逆行滑行  D. 观察雪道"),
            _para_xml("3. 关于板刃控制应注意（C A）？"),
            _para_xml("A. 重心稳定  B. 身体僵硬  C. 循序渐进"),
        ],
    )
    res = convert.parse_paper(sb_docx, paper="单板", course_name="单板理论")
    assert len(res.questions) == 5
    assert res.unparsed == []

    q1, q2, q3, q4, q5 = res.questions
    assert q1.source_ref == "单板-单选-1"
    assert q1.stem == "关于 PSIA 体系的核心理念是什么？"
    assert q1.answer == "C"
    assert [o.text for o in q1.options] == ["速度第一", "难度第一", "安全与乐趣", "装备第一"]

    assert q2.source_ref == "单板-单选-2"
    assert q2.stem == "滑行前的热身属于（ ）"
    assert q2.answer == "A"

    assert q3.source_ref == "单板-多选-1"
    assert q3.stem == "以下哪些属于有效指导原则？"
    assert q3.answer == "ABD"

    assert q4.source_ref == "单板-多选-2"
    assert q4.stem == "教学安全注意事项包括哪些（ ）"
    assert q4.answer == "BD"

    assert q5.source_ref == "单板-多选-3"
    assert q5.stem == "关于板刃控制应注意（ ）？"
    assert q5.answer == "AC"


def test_ski_red_text_spanning_and_partial_detection(tmp_path: Path) -> None:
    """Cover T-14 required case: red text spanning two options, partial red, and non-whitespace counting."""
    styles_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        '<w:style w:type="character" w:styleId="RedChar">'
        '<w:rPr><w:color w:val="ff0000"/></w:rPr>'
        "</w:style>"
        "</w:styles>"
    )
    ski_docx = _write_docx(
        tmp_path / convert.SKI_FILENAME,
        [
            _para_xml("一、单选题"),
            # Q1: clean single red option (black prefix + 100% red body, plus red spaces only before C)
            _para_xml("1. 干净的单选红字题？"),
            _para_xml(
                [
                    _run_xml("A. 选项一  "),
                    _run_xml("B. "),
                    _run_xml("正确内容", color="FF0000"),
                    _run_xml("   ", color="FF0000"),
                    _run_xml("C. 选项三"),
                ]
            ),
            # Q2: partial red on one option -> must flag 红字跨选项，请核对
            _para_xml("2. 选项只有部分红字？"),
            _para_xml(
                [
                    _run_xml("A. 选项一  "),
                    _run_xml("B. 正确", color="ff0000"),
                    _run_xml("后半段"),
                ]
            ),
            # Q3: style-inherited red + tracked deletion ignored
            _para_xml("3. 样式红字与修订删除？"),
            _para_xml(
                [_run_xml("A. 保留答案", r_style="RedChar")],
                extra_xml='<w:del><w:r><w:delText>已删除文字</w:delText></w:r></w:del>',
            ),
            _para_xml("B. 错误选项"),
            _para_xml("二、多选题"),
            # Q4: single continuous red run spanning B and C -> must flag 红字跨选项，请核对
            _para_xml("1. 连续红字跨越两个选项？"),
            _para_xml(
                [
                    _run_xml("A. 选项一  "),
                    _run_xml("B. 选项二  C. 选项三", color="FF0000"),
                    _run_xml("  D. 选项四"),
                ]
            ),
            # Q5: two separate red runs separated by BLACK spaces -> clean BC, NO warning
            _para_xml("2. 两个独立红字选项中间是黑字空格？"),
            _para_xml(
                [
                    _run_xml("A. 选项一  "),
                    _run_xml("B. 选项二", color="FF0000"),
                    _run_xml("  "),
                    _run_xml("C. 选项三", color="FF0000"),
                    _run_xml("  D. 选项四"),
                ]
            ),
            # Q6: continuous red run across <w:br/> inside one paragraph -> must flag 红字跨选项，请核对
            _para_xml("3. 同一段内软回车红字跨选项？"),
            _para_xml(
                [
                    _run_xml("A. 选项一", br_after=True),
                    _run_xml("B. 选项二", color="FF0000", br_after=True),
                    _run_xml("C. 选项三", color="FF0000"),
                ]
            ),
        ],
        styles_xml=styles_xml,
    )

    res = convert.parse_paper(ski_docx, paper="双板", course_name="双板理论")
    assert len(res.questions) == 6
    q1, q2, q3, q4, q5, q6 = res.questions

    # Q1: clean B (red spaces before C do NOT select C, black prefix 'B.' is not partial)
    assert q1.answer == "B"
    assert convert.SUSPICIOUS_RED_NOTE not in q1.note_text

    # Q2: partial red -> B + suspicious note
    assert q2.answer == "B"
    assert convert.SUSPICIOUS_RED_NOTE in q2.note_text
    assert q2.partial_red_keys == ["B"]

    # Q3: style-inherited red, <w:del> ignored
    assert q3.answer == "A"
    assert q3.options[0].text == "保留答案"
    assert convert.SUSPICIOUS_RED_NOTE not in q3.note_text

    # Q4: single continuous red run spanning B and C
    assert q4.answer == "BC"
    assert convert.SUSPICIOUS_RED_NOTE in q4.note_text
    assert q4.spanning_red_groups == [["B", "C"]]

    # Q5: two separate red runs separated by non-red spaces -> clean
    assert q5.answer == "BC"
    assert convert.SUSPICIOUS_RED_NOTE not in q5.note_text
    assert q5.spanning_red_groups == []

    # Q6: single continuous red run across <w:br/> spanning B and C
    assert q6.answer == "BC"
    assert convert.SUSPICIOUS_RED_NOTE in q6.note_text
    assert q6.spanning_red_groups == [["B", "C"]]


def test_missing_option_letters_and_non_contiguous_question_numbers(tmp_path: Path) -> None:
    """Cover T-14 required case: missing first option letter + missing/non-contiguous question numbers."""
    sb_docx = _write_docx(
        tmp_path / convert.SNOWBOARD_FILENAME,
        [
            _para_xml("一、单选题"),
            # Question 1: first option missing letter on its own paragraph
            _para_xml("1. 首选项漏写字母（独立段落）？ A"),
            _para_xml("这是漏了A的首选项"),
            _para_xml("B. 第二个选项"),
            _para_xml("C. 第三个选项"),
            _para_xml("D. 第四个选项"),
            # Question 2: non-contiguous number (jumps to 5) + inline missing first option letter
            _para_xml("5. 首选项漏写字母（同行内联）？ B"),
            _para_xml("漏写A的内容   B. 正确选项   C. 干扰项"),
            # Question 3: missing question number entirely + missing middle option B
            _para_xml("没有题号的新题目，请问选哪项？ C"),
            _para_xml("A. 第一项"),
            _para_xml("漏了B的第二项"),
            _para_xml("C. 第三项"),
            _para_xml("D. 第四项"),
            # Question 4: all options auto-numbered via Word <w:numPr> (no literal A/B/C/D)
            _para_xml("9. Word自动编号无字母选项？ D"),
            _para_xml("自动项一", num_pr=True),
            _para_xml("自动项二", num_pr=True),
            _para_xml("自动项三", num_pr=True),
            _para_xml("自动项四", num_pr=True),
        ],
    )

    res = convert.parse_paper(sb_docx, paper="单板", course_name="单板理论")
    assert len(res.questions) == 4
    q1, q2, q3, q4 = res.questions

    assert [q.source_ref for q in res.questions] == [
        "单板-单选-1",
        "单板-单选-2",
        "单板-单选-3",
        "单板-单选-4",
    ]

    assert [(o.key, o.text) for o in q1.options] == [
        ("A", "这是漏了A的首选项"),
        ("B", "第二个选项"),
        ("C", "第三个选项"),
        ("D", "第四个选项"),
    ]
    assert q1.missing_option_labels == ["A"]
    assert q1.answer == "A"

    assert [(o.key, o.text) for o in q2.options] == [
        ("A", "漏写A的内容"),
        ("B", "正确选项"),
        ("C", "干扰项"),
    ]
    assert q2.missing_option_labels == ["A"]
    assert q2.renumbered_reason is not None

    assert [(o.key, o.text) for o in q3.options] == [
        ("A", "第一项"),
        ("B", "漏了B的第二项"),
        ("C", "第三项"),
        ("D", "第四项"),
    ]
    assert q3.missing_option_labels == ["B"]
    assert q3.raw_number is None
    assert q3.renumbered_reason is not None

    assert [(o.key, o.text) for o in q4.options] == [
        ("A", "自动项一"),
        ("B", "自动项二"),
        ("C", "自动项三"),
        ("D", "自动项四"),
    ]
    assert q4.answer == "D"


def test_options_split_across_multiple_paragraphs(tmp_path: Path) -> None:
    """Cover T-14 required case: options split across multiple paragraphs (both clean red & partial red)."""
    ski_docx = _write_docx(
        tmp_path / convert.SKI_FILENAME,
        [
            _para_xml("一、单选题"),
            _para_xml("1. 单个选项拆成两段且全红？"),
            _para_xml([_run_xml("A. 第一段红字内容", color="FF0000")]),
            _para_xml([_run_xml("第二段续接红字内容", color="FF0000")]),
            _para_xml("B. 第二选项第一段"),
            _para_xml("第二选项第二段"),
            _para_xml("2. 单个选项拆成两段但只有第一段标红？"),
            _para_xml([_run_xml("A. 第一段标红", color="FF0000")]),
            _para_xml("第二段忘了标红"),
            _para_xml("B. 干扰项"),
        ],
    )

    res = convert.parse_paper(ski_docx, paper="双板", course_name="双板理论")
    assert len(res.questions) == 2
    q1, q2 = res.questions

    assert q1.options[0].text == "第一段红字内容第二段续接红字内容"
    assert q1.options[1].text == "第二选项第一段第二选项第二段"
    assert q1.answer == "A"
    assert convert.SUSPICIOUS_RED_NOTE not in q1.note_text

    assert q2.options[0].text == "第一段标红第二段忘了标红"
    assert q2.answer == "A"
    assert convert.SUSPICIOUS_RED_NOTE in q2.note_text
    assert q2.partial_red_keys == ["A"]


def test_d01_conflicts_unparsed_and_excel_roundtrip(tmp_path: Path) -> None:
    """End-to-end test: D-01 3 conflict questions, non-D-01 conflict untouched, unparsed report, 14-col xlsx."""
    in_dir = tmp_path / "input"
    out_dir = tmp_path / "output"

    sb_path = _write_docx(
        in_dir / convert.SNOWBOARD_FILENAME,
        [
            _para_xml("单板理论考试试卷"),
            _para_xml("一、单选题"),
            _para_xml("1. 单板站姿原则（含公式符号测试）？ A"),
            _para_xml("A. =平衡站姿"),
            _para_xml("B. +前倾过度"),
            _para_xml("2. 普通跨卷不一致题（非D-01，不得改答案）？ A"),
            _para_xml("A. 选项甲  B. 选项乙  C. 选项丙"),
            _para_xml("二、多选题"),
            _para_xml("1. 关于儿童教学法的说法正确的是？ AD"),
            _para_xml("A. 寓教于乐  B. 纯理论灌输  C. 适度分组  D. 安全第一"),
            _para_xml("2. 教学循环「实践」环节应包含哪些？ AB"),
            _para_xml("A. 充分练习  B. 及时纠偏  C. 自主探索  D. 跳过热身"),
            _para_xml("3. 张三喜欢自己动手试滑，他的学习偏好可能是？ AC"),
            _para_xml("A. 体验型  B. 思考型  C. 模仿型  D. 观察型"),
            # Unparseable malformed question (only 1 option) -> must be reported, not fabricated
            _para_xml("4. 残缺题目测试没有足够选项？ A"),
            _para_xml("A. 只有一个选项"),
        ],
    )

    ski_path = _write_docx(
        in_dir / convert.SKI_FILENAME,
        [
            _para_xml("双板理论考试试卷"),
            _para_xml("一、单选题"),
            _para_xml("1. 普通跨卷不一致题（非D-01，不得改答案）？"),
            _para_xml(
                [
                    _run_xml("A. 选项甲  "),
                    _run_xml("B. 选项乙", color="FF0000"),
                    _run_xml("  C. 选项丙"),
                ]
            ),
            _para_xml("二、多选题"),
            _para_xml("1. 关于儿童教学法的说法正确的是？"),
            _para_xml(
                [
                    _run_xml("A. 寓教于乐", color="FF0000"),
                    _run_xml("  B. 纯理论灌输  "),
                    _run_xml("C. 适度分组  D. 安全第一", color="FF0000"),
                ]
            ),
            _para_xml("2. 教学循环「实践」环节应包含哪些？"),
            _para_xml([_run_xml("A. 充分练习", color="FF0000")]),
            _para_xml([_run_xml("B. 及时纠偏", color="FF0000")]),
            _para_xml([_run_xml("C. 自主探索", color="FF0000")]),
            _para_xml("D. 跳过热身"),
            _para_xml("3. 张三喜欢自己动手试滑，他的学习偏好可能是？"),
            _para_xml([_run_xml("A. 体验型", color="FF0000")]),
            _para_xml([_run_xml("B. 思考型", color="FF0000")]),
            _para_xml([_run_xml("C. 实践型", color="FF0000")]),
            _para_xml("D. 观察型"),
        ],
    )

    sb_hash_before = hashlib.sha256(sb_path.read_bytes()).hexdigest()
    ski_hash_before = hashlib.sha256(ski_path.read_bytes()).hexdigest()

    exit_code = convert.main([str(in_dir), str(out_dir)])
    assert exit_code == 0

    # Verify input files were opened read-only and never modified
    assert hashlib.sha256(sb_path.read_bytes()).hexdigest() == sb_hash_before
    assert hashlib.sha256(ski_path.read_bytes()).hexdigest() == ski_hash_before

    sb_xlsx = out_dir / convert.SNOWBOARD_OUTPUT_NAME
    ski_xlsx = out_dir / convert.SKI_OUTPUT_NAME
    report_md = out_dir / convert.REPORT_OUTPUT_NAME
    assert sb_xlsx.is_file()
    assert ski_xlsx.is_file()
    assert report_md.is_file()

    # Check exact 14-column headers & T-13 compatibility on both workbooks
    counts = collections.Counter()
    sb_rows: list[dict[str, str]] = []
    ski_rows: list[dict[str, str]] = []

    for xlsx_path, bucket in ((sb_xlsx, sb_rows), (ski_xlsx, ski_rows)):
        wb = openpyxl.load_workbook(xlsx_path)
        try:
            assert convert.QUESTIONS_SHEET_NAME in wb.sheetnames
            ws = wb[convert.QUESTIONS_SHEET_NAME]
            headers = tuple(cell.value for cell in ws[1])
            assert headers == convert.TEMPLATE_HEADERS
            assert len(headers) == 14

            for row_idx in range(2, ws.max_row + 1):
                row_vals = [ws.cell(row=row_idx, column=c).value for c in range(1, 15)]
                # Formula-injection check on option cells
                if row_idx == 2 and xlsx_path == sb_xlsx:
                    assert ws.cell(row=2, column=4).data_type == "s"
                    assert ws.cell(row=2, column=4).value == "=平衡站姿"
                    assert ws.cell(row=2, column=5).data_type == "s"
                    assert ws.cell(row=2, column=5).value == "+前倾过度"
                rec = dict(zip(headers, row_vals))
                assert rec["类别"] == "教学理论"
                assert rec["答案"]
                counts[(str(rec["来源题号"]).split("-")[0], rec["题型"])] += 1
                bucket.append(rec)
        finally:
            wb.close()

    assert dict(counts) == {
        ("单板", "单选"): 2,
        ("单板", "多选"): 3,
        ("双板", "单选"): 1,
        ("双板", "多选"): 3,
    }

    sb_by_ref = {r["来源题号"]: r for r in sb_rows}
    ski_by_ref = {r["来源题号"]: r for r in ski_rows}

    # Non-D-01 conflict: answers MUST NOT be modified on either side, only noted
    assert sb_by_ref["单板-单选-2"]["答案"] == "A"
    assert ski_by_ref["双板-单选-1"]["答案"] == "B"
    assert "非D-01跨卷答案不一致" in sb_by_ref["单板-单选-2"]["备注"]
    assert "非D-01跨卷答案不一致" in ski_by_ref["双板-单选-1"]["备注"]

    # D-01 #1: 儿童教学法 (AD -> ACD)
    assert sb_by_ref["单板-多选-1"]["答案"] == "ACD"
    assert "单板原答案AD" in sb_by_ref["单板-多选-1"]["备注"]
    assert "双板答案ACD" in sb_by_ref["单板-多选-1"]["备注"]
    # Ski copy also flagged for continuous red spanning C & D
    assert ski_by_ref["双板-多选-1"]["答案"] == "ACD"
    assert convert.SUSPICIOUS_RED_NOTE in ski_by_ref["双板-多选-1"]["备注"]

    # D-01 #2: 教学循环「实践」 (AB -> ABC)
    assert sb_by_ref["单板-多选-2"]["答案"] == "ABC"
    assert "单板原答案AB" in sb_by_ref["单板-多选-2"]["备注"]
    assert "双板答案ABC" in sb_by_ref["单板-多选-2"]["备注"]

    # D-01 #3: 张三学习偏好 (AC -> ABC, option C 模仿型 -> 实践型)
    assert sb_by_ref["单板-多选-3"]["答案"] == "ABC"
    assert sb_by_ref["单板-多选-3"]["选项C"] == "实践型"
    assert "单板原答案AC" in sb_by_ref["单板-多选-3"]["备注"]
    assert "模仿型" in sb_by_ref["单板-多选-3"]["备注"]

    # Check report.md content
    report_text = report_md.read_text(encoding="utf-8")
    assert "儿童教学法" in report_text
    assert "教学循环「实践」" in report_text
    assert "张三学习偏好" in report_text
    assert "模仿型" in report_text
    assert "实践型" in report_text
    assert "残缺题目测试没有足够选项" in report_text
    assert "连续红字跨越多个选项" in report_text


def test_missing_input_files_refuses_cleanly_without_fake_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Never fabricate questions or output fake xlsx/report when original .docx files are missing."""
    in_dir = tmp_path / "empty_in"
    out_dir = tmp_path / "out"
    in_dir.mkdir()

    # Case 1: both missing
    rc = convert.main([str(in_dir), str(out_dir)])
    captured = capsys.readouterr()
    assert rc == 2
    assert convert.SNOWBOARD_FILENAME in captured.err
    assert convert.SKI_FILENAME in captured.err
    assert not out_dir.exists()

    # Case 2: only one present -> still refuses and names the missing file
    _write_docx(in_dir / convert.SNOWBOARD_FILENAME, [_para_xml("一、单选题")])
    rc2 = convert.main([str(in_dir), str(out_dir)])
    captured2 = capsys.readouterr()
    assert rc2 == 2
    assert convert.SKI_FILENAME in captured2.err
    assert convert.SNOWBOARD_FILENAME not in captured2.err
    assert not out_dir.exists()


def test_multiline_stem_prefix_bleed_and_table_paragraphs(tmp_path: Path) -> None:
    """Cover multi-paragraph stems, red overshoot onto next option prefix, and Word table layout."""
    sb_docx = _write_docx(
        tmp_path / convert.SNOWBOARD_FILENAME,
        [
            _para_xml("一、单选题"),
            _para_xml("1. 某学员在初级道练习时出现如下情况："),
            _para_xml("身体后仰导致失控，教练应首先如何处理？ B"),
            "<w:tbl><w:tr><w:tc>"
            + _para_xml("A. 加快滑行速度")
            + "</w:tc><w:tc>"
            + _para_xml("B. 降低坡度并纠正站姿")
            + "</w:tc></w:tr></w:tbl>",
        ],
    )
    sb_res = convert.parse_paper(sb_docx, paper="单板", course_name="单板理论")
    assert len(sb_res.questions) == 1
    assert sb_res.questions[0].stem == "某学员在初级道练习时出现如下情况：身体后仰导致失控，教练应首先如何处理？"
    assert sb_res.questions[0].answer == "B"
    assert [o.text for o in sb_res.questions[0].options] == ["加快滑行速度", "降低坡度并纠正站姿"]

    # Red overshoot onto next option's prefix 'B.' while B's body is black
    ski_docx = _write_docx(
        tmp_path / convert.SKI_FILENAME,
        [
            _para_xml("一、单选题"),
            _para_xml("1. 红字拖过头沾到下一个选项字母？"),
            _para_xml(
                [
                    _run_xml("A. 正确选项  B.", color="FF0000"),
                    _run_xml(" 误沾选项"),
                ]
            ),
        ],
    )
    ski_res = convert.parse_paper(ski_docx, paper="双板", course_name="双板理论")
    assert len(ski_res.questions) == 1
    q = ski_res.questions[0]
    assert convert.SUSPICIOUS_RED_NOTE in q.note_text
    assert q.spanning_red_groups == [["A", "B"]]
    assert q.partial_red_keys == ["B"]


def test_full_71_question_count_acceptance_script_compatibility(tmp_path: Path) -> None:
    """Verify exact T-14 acceptance script logic against synthetic 17+19 snowboard & 18+17 ski papers."""
    in_dir = tmp_path / "in71"
    out_dir = tmp_path / "out71"

    sb_paras = [_para_xml("一、单选题")]
    for idx in range(1, 18):
        sb_paras.append(_para_xml(f"{idx}. 单板单选测试题{idx}？ A"))
        sb_paras.append(_para_xml("A. 选项甲  B. 选项乙  C. 选项丙  D. 选项丁"))
    sb_paras.append(_para_xml("二、多选题"))
    for idx in range(1, 20):
        sb_paras.append(_para_xml(f"{idx}. 单板多选测试题{idx}？ A B"))
        sb_paras.append(_para_xml("A. 选项甲  B. 选项乙  C. 选项丙  D. 选项丁"))

    ski_paras = [_para_xml("一、单选题")]
    for idx in range(1, 19):
        ski_paras.append(_para_xml(f"{idx}. 双板单选测试题{idx}？"))
        ski_paras.append(
            _para_xml([_run_xml("A. 选项甲", color="FF0000"), _run_xml("  B. 选项乙  C. 选项丙")])
        )
    ski_paras.append(_para_xml("二、多选题"))
    for idx in range(1, 18):
        ski_paras.append(_para_xml(f"{idx}. 双板多选测试题{idx}？"))
        ski_paras.append(_para_xml([_run_xml("A. 选项甲", color="FF0000")]))
        ski_paras.append(_para_xml([_run_xml("B. 选项乙", color="FF0000")]))
        ski_paras.append(_para_xml("C. 选项丙"))

    _write_docx(in_dir / convert.SNOWBOARD_FILENAME, sb_paras)
    _write_docx(in_dir / convert.SKI_FILENAME, ski_paras)

    assert convert.main([str(in_dir), str(out_dir)]) == 0

    c = collections.Counter()
    for xlsx_path in sorted(out_dir.glob("*.xlsx")):
        wb = openpyxl.load_workbook(xlsx_path)
        try:
            ws = wb["题库"]
            h = [x.value for x in ws[1]]
            for r in ws.iter_rows(min_row=2, values_only=True):
                d = dict(zip(h, r))
                c[(str(d["来源题号"]).split("-")[0], d["题型"])] += 1
                assert d["答案"] and d["类别"] == "教学理论", d
        finally:
            wb.close()

    exp = {("单板", "单选"): 17, ("单板", "多选"): 19, ("双板", "单选"): 18, ("双板", "多选"): 17}
    assert dict(c) == exp
    report_path = out_dir / convert.REPORT_OUTPUT_NAME
    assert report_path.is_file() and report_path.stat().st_size > 0
    assert "全部一致" in report_path.read_text(encoding="utf-8")

