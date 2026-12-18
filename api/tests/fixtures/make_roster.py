"""Generate a synthetic 18-column, 422-row roster .xlsx fixture for T-06 testing.

Usage:
    python api/tests/fixtures/make_roster.py <output.xlsx>

All rows use strictly fictional data (staff_no F0001..F0422, synthetic phones
19900000001..19900000422, fictional names). Exact structure:
- Single sheet named 「教练花名册」, row 1 header, 18 columns
- 422 data rows
- 12 rows without phone (NO_PHONE=12)
- 9 suspected test rows containing 「验收」 or 「测试」 (TEST_ROW=9)
- 38 rows without team (队伍 empty)
- 0 blocking errors, 413 default importable rows
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import openpyxl

ROSTER_SHEET_NAME = "教练花名册"

ROSTER_HEADERS: tuple[str, ...] = (
    "编号",         # A (1)
    "姓名",         # B (2)
    "性别",         # C (3)
    "身份证号",     # D (4) - synthetic placeholder only; system must NEVER read/store/log
    "板型",         # E (5)
    "计提等级",     # F (6)
    "入职日期",     # G (7)
    "合同类型",     # H (8)
    "资质证书",     # I (9)
    "教学年限",     # J (10)
    "分校",         # K (11)
    "队伍",         # L (12)
    "电话",         # M (13)
    "紧急联系人",   # N (14)
    "职务",         # O (15)
    "状态",         # P (16)
    "宿舍",         # Q (17)
    "备注",         # R (18)
)

TOTAL_ROWS = 422
NO_PHONE_COUNT = 12
TEST_ROW_COUNT = 9
NO_TEAM_COUNT = 38


def build_synthetic_roster_rows() -> list[list[Any]]:
    """Build deterministic synthetic 422-row roster data."""
    branches_with_team = ("一分校", "二分校", "三分校")
    branches_no_team = ("办公室", "巡逻队", "培训中心")
    teams = ("1队", "2队", "3队", "4队")
    boards = ("单板", "双板", "双修")
    grades = ("一级", "二级", "三级", "高级")
    duties = ("教练", "资深教练", "副队长", "助教")

    rows: list[list[Any]] = []
    first_test_index = TOTAL_ROWS - TEST_ROW_COUNT + 1  # 414..422 => 9 rows

    for idx in range(1, TOTAL_ROWS + 1):
        staff_no = f"F{idx:04d}"

        if idx >= first_test_index:
            test_seq = idx - first_test_index + 1
            if test_seq <= 4:
                name = f"验收账号{test_seq:03d}"
            else:
                name = f"测试账号{test_seq:03d}"
        else:
            name = f"虚构教练{idx:03d}"

        gender = "男" if idx % 2 == 1 else "女"
        # Purely fictional non-real placeholder (never read by roster service)
        synthetic_id = f"SYNTH-ID-{idx:04d}"
        board = boards[idx % len(boards)]
        grade = grades[idx % len(grades)]
        hire_date = f"2025-11-{(idx % 28) + 1:02d}"
        contract = "全职" if idx % 5 != 0 else "兼职"
        cert = "国职五级" if idx % 3 == 0 else "校内认证"
        years = (idx % 6) + 1

        if idx <= NO_TEAM_COUNT:
            branch = branches_no_team[idx % len(branches_no_team)]
            team: str | None = ""
        else:
            branch = branches_with_team[idx % len(branches_with_team)]
            team = teams[idx % len(teams)]

        if idx <= NO_PHONE_COUNT:
            phone: str | int | None = None
        else:
            phone_num = 19900000000 + idx
            # Alternate between text and numeric Excel cells to cover both formats
            phone = phone_num if idx % 2 == 0 else str(phone_num)

        emergency = f"虚构联系人{idx:03d}"
        duty = duties[idx % len(duties)]

        if idx % 37 == 0:
            status = "请假"
        elif idx % 53 == 0:
            status = "停用"
        else:
            status = "在岗可约"

        dorm = f"A{(idx % 5) + 1}-{idx:03d}"
        remark = ""

        rows.append(
            [
                staff_no,
                name,
                gender,
                synthetic_id,
                board,
                grade,
                hire_date,
                contract,
                cert,
                years,
                branch,
                team,
                phone,
                emergency,
                duty,
                status,
                dorm,
                remark,
            ]
        )

    return rows


def write_roster_xlsx(output_path: str | Path) -> Path:
    """Write the synthetic 18-column, 422-row workbook to output_path."""
    dest = Path(output_path)
    dest.parent.mkdir(parents=True, exist_ok=True)

    wb = openpyxl.Workbook()
    try:
        ws = wb.active
        assert ws is not None
        ws.title = ROSTER_SHEET_NAME
        ws.append(list(ROSTER_HEADERS))
        for row in build_synthetic_roster_rows():
            ws.append(row)
        wb.save(dest)
    finally:
        wb.close()

    return dest


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if len(args) != 1 or not args[0].strip():
        print("Usage: python api/tests/fixtures/make_roster.py <output.xlsx>", file=sys.stderr)
        return 2
    out = write_roster_xlsx(args[0])
    print(f"Generated synthetic roster: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
