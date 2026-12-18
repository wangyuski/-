"""T-18 tests: dashboard metrics, unqualified list, and R-08/R-09 Excel exports + audit."""

from __future__ import annotations

import io
import json
import re
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import openpyxl
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.main import create_app
from app.migrate import run_migrations
from app.models import (
    AuditLog,
    Coach,
    CoachCourse,
    Course,
    CourseCategory,
    CourseTarget,
    Exam,
    ExamItem,
    Material,
    Progress,
)
from app.seed import (
    DEMO_ADMIN_PASSWORD,
    compute_phone_hmac,
    encrypt_phone,
    hash_pin,
    seed_demo_data,
)

TEST_DB_URL = "postgresql://127.0.0.1/wanlong_test"
CSRF_HEADERS = {"X-Requested-With": "wanlong"}
RAW_PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")


class FakeClock:
    """Mutable UTC clock injected via app.state.clock."""

    def __init__(self, start: datetime | None = None) -> None:
        self.current = start or datetime(2026, 12, 20, 10, 0, 0, tzinfo=timezone.utc)

    def now(self) -> datetime:
        return self.current

    def advance(self, **kwargs: float) -> datetime:
        self.current = self.current + timedelta(**kwargs)
        return self.current


def _test_settings() -> Settings:
    return replace(
        get_settings(),
        app_env="dev",
        database_url=TEST_DB_URL,
        cookie_secure=False,
    )


@pytest.fixture(scope="module")
def migrated_test_db() -> str:
    run_migrations(database_url=TEST_DB_URL)
    return TEST_DB_URL


@pytest.fixture()
def demo_env(migrated_test_db: str):
    settings = _test_settings()
    seed_demo_data(settings, reset=True)
    clock = FakeClock()
    test_app = create_app(settings)
    test_app.state.clock = clock.now
    yield test_app, clock, settings
    test_app.state.engine.dispose()


def _db_session(app) -> Session:
    return app.state.session_factory()


def _admin_login(
    client: TestClient,
    *,
    username: str = "demo_admin",
    password: str = DEMO_ADMIN_PASSWORD,
) -> None:
    res = client.post(
        "/api/auth/admin/login",
        json={"username": username, "password": password},
        headers=CSRF_HEADERS,
    )
    assert res.status_code == 200, res.text


def _coach_login(
    client: TestClient,
    *,
    phone: str = "13800000001",
    name: str = "测试甲",
    pin: str = "246810",
    device_id: str = "dev-t18",
) -> None:
    res = client.post(
        "/api/auth/coach/login",
        json={"phone": phone, "name": name, "pin": pin, "device_id": device_id},
        headers=CSRF_HEADERS,
    )
    assert res.status_code == 200, res.text


def _get_course_id(app, name: str = "演示课") -> int:
    with _db_session(app) as db:
        cid = db.scalar(select(Course.id).where(Course.name == name))
        assert cid is not None
        return int(cid)


def _get_coach_id(app, name: str) -> int:
    with _db_session(app) as db:
        cid = db.scalar(select(Coach.id).where(Coach.name == name))
        assert cid is not None
        return int(cid)


def _complete_required_docs(client: TestClient, clock: FakeClock, course_id: int) -> None:
    r_detail = client.get(f"/api/courses/{course_id}")
    assert r_detail.status_code == 200, r_detail.text
    for mat in r_detail.json()["materials"]:
        if mat["required"] and not mat["completed"] and mat["type"] == "doc":
            r_open = client.post(f"/api/materials/{mat['id']}/open", headers=CSRF_HEADERS)
            assert r_open.status_code == 200, r_open.text
            nonce = r_open.json()["play_nonce"]
            clock.advance(seconds=2)
            r_done = client.post(
                f"/api/materials/{mat['id']}/doc-complete",
                json={"play_nonce": nonce, "reached_bottom": True},
                headers=CSRF_HEADERS,
            )
            assert r_done.status_code == 200, r_done.text
            assert r_done.json()["completed"] is True


def _pick_wrong_choice(snapshot: dict[str, Any]) -> list[str]:
    answer = [str(k) for k in snapshot["answer"]]
    if snapshot["type"] == "multiple":
        return [answer[0]]
    for opt in snapshot["options"]:
        key = str(opt["key"])
        if key not in answer:
            return [key]
    raise AssertionError(f"Could not find wrong choice for snapshot: {snapshot}")


def _take_and_submit_exam(
    app,
    coach_client: TestClient,
    clock: FakeClock,
    *,
    course_id: int,
    pass_exam: bool,
) -> int:
    r_start = coach_client.post(f"/api/courses/{course_id}/exams", headers=CSRF_HEADERS)
    assert r_start.status_code in (200, 201), r_start.text
    exam_id = int(r_start.json()["id"])

    with _db_session(app) as db:
        items = list(
            db.scalars(
                select(ExamItem).where(ExamItem.exam_id == exam_id).order_by(ExamItem.seq.asc())
            ).all()
        )
        choices = [
            (
                int(item.seq),
                [str(k) for k in item.snapshot["answer"]]
                if pass_exam
                else _pick_wrong_choice(item.snapshot),
            )
            for item in items
        ]

    for seq, chosen in choices:
        r_ans = coach_client.put(
            f"/api/exams/{exam_id}/items/{seq}",
            json={"chosen": chosen},
            headers=CSRF_HEADERS,
        )
        assert r_ans.status_code == 200, r_ans.text

    clock.advance(seconds=5)
    r_sub = coach_client.post(f"/api/exams/{exam_id}/submit", headers=CSRF_HEADERS)
    assert r_sub.status_code == 200, r_sub.text
    assert r_sub.json()["passed"] is pass_exam
    return exam_id


def _load_xlsx_rows(content: bytes) -> tuple[str, list[Any], list[list[Any]], openpyxl.Workbook]:
    wb = openpyxl.load_workbook(io.BytesIO(content))
    ws = wb.active
    assert ws is not None
    info_line = str(ws.cell(row=1, column=1).value or "")
    headers = [ws.cell(row=2, column=c).value for c in range(1, ws.max_column + 1)]
    data_rows: list[list[Any]] = []
    for r in range(3, ws.max_row + 1):
        row_vals = [ws.cell(row=r, column=c).value for c in range(1, ws.max_column + 1)]
        if any(v is not None for v in row_vals):
            data_rows.append(row_vals)
    return info_line, headers, data_rows, wb


def _add_coach(
    app,
    settings: Settings,
    *,
    staff_no: str,
    name: str,
    phone: str | None,
    branch: str,
    team: str | None,
    board: str | None,
    board_raw: str | None = None,
    duty: str | None = None,
    status: str = "active",
    pin: str | None = "246810",
    pin_must_change: bool = False,
) -> int:
    with _db_session(app) as db:
        coach = Coach(
            staff_no=staff_no,
            name=name,
            phone_hmac=compute_phone_hmac(phone, settings.phone_hmac_key) if phone else None,
            phone_enc=encrypt_phone(phone, settings.data_enc_key_bytes) if phone else None,
            phone_last4=phone[-4:] if phone else None,
            branch=branch,
            team=team,
            board_raw=board_raw or board,
            board=board,
            duty=duty,
            status=status,
            pin_hash=hash_pin(pin, settings.pin_pepper) if pin else None,
            pin_must_change=pin_must_change,
        )
        db.add(coach)
        db.commit()
        db.refresh(coach)
        return int(coach.id)


# ========== Test 1: Same dataset, all 3 roles see exact dashboard numbers ==========


def test_dashboard_metrics_for_all_three_roles(demo_env) -> None:
    """All 3 roles (admin, branch_head, team_lead) see exact dashboard numbers on one dataset."""
    app, clock, settings = demo_env
    demo_course_id = _get_course_id(app, "演示课")

    # Add a 4th loginable coach (一分校/2队, board='both') so branch_head (3) != team_lead (2) != admin (4).
    coach_ji_id = _add_coach(
        app,
        settings,
        staff_no="D006",
        name="测试己",
        phone="13800000006",
        branch="一分校",
        team="2队",
        board="both",
        board_raw="双修",
    )
    coach_jia_id = _get_coach_id(app, "测试甲")
    coach_yi_id = _get_coach_id(app, "测试乙")
    coach_bing_id = _get_coach_id(app, "测试丙")

    # Add a 2nd published course targeting snowboard only (matches 甲, 丙, 己; NOT 乙 who is ski)
    # and a 3rd UNPUBLISHED course targeting all staff (must NOT enter unfiltered dashboard!).
    now = clock.now()
    with _db_session(app) as db:
        sb_course = Course(
            name="单板专项课",
            sort=2,
            pass_pct=80,
            draw_count=4,
            duration_min=20,
            relearn_mode="linked",
            reveal_policy="after_pass",
            published=True,
            published_at=now,
        )
        draft_course = Course(
            name="草稿未发布课",
            sort=3,
            pass_pct=80,
            draw_count=4,
            duration_min=20,
            relearn_mode="linked",
            reveal_policy="after_pass",
            published=False,
            published_at=None,
        )
        db.add_all([sb_course, draft_course])
        db.flush()

        sb_course_id = int(sb_course.id)
        db.add(CourseTarget(course_id=sb_course_id, branch=None, team=None, board="snowboard"))
        db.add(CourseTarget(course_id=draft_course.id, branch=None, team=None, board=None))

        # Populate coach_courses & progress/exams for deterministic multi-course state:
        # Required (coach, course) pairs across published courses:
        # 1. (甲 一分校/1队, 演示课): passed today -> learned=Y, passed=Y, relearn=N, active_7d=Y
        # 2. (甲 一分校/1队, 单板专项课): exam_ready -> learned=Y, passed=N, relearn=N
        # 3. (丙 一分校/1队, 演示课): relearning (round=2) today -> learned=Y, passed=N, relearn=Y, active_7d=Y
        # 4. (丙 一分校/1队, 单板专项课): never opened -> learned=N, passed=N, relearn=N
        # 5. (己 一分校/2队, 演示课): never opened -> learned=N, passed=N, relearn=N, active_7d=N
        # 6. (己 一分校/2队, 单板专项课): learning round=1 -> learned=N, passed=N, relearn=N
        # 7. (乙 二分校/2队, 演示课): exam_ready (progress 10 days ago -> NOT active_7d!) -> learned=Y, passed=N, relearn=N, active_7d=N
        # (丁 no-phone and 戊 disabled are excluded completely!)
        db.add_all(
            [
                CoachCourse(
                    coach_id=coach_jia_id,
                    course_id=demo_course_id,
                    round=1,
                    stage="exam_ready",
                    passed_at=now - timedelta(days=1),
                    best_pct=Decimal("100.00"),
                    updated_at=now - timedelta(days=1),
                ),
                CoachCourse(
                    coach_id=coach_jia_id,
                    course_id=sb_course_id,
                    round=1,
                    stage="exam_ready",
                    passed_at=None,
                    best_pct=None,
                    updated_at=now - timedelta(days=1),
                ),
                CoachCourse(
                    coach_id=coach_bing_id,
                    course_id=demo_course_id,
                    round=2,
                    stage="relearning",
                    passed_at=None,
                    best_pct=Decimal("25.00"),
                    updated_at=now - timedelta(days=2),
                ),
                CoachCourse(
                    coach_id=coach_ji_id,
                    course_id=sb_course_id,
                    round=1,
                    stage="learning",
                    passed_at=None,
                    best_pct=None,
                    updated_at=now - timedelta(days=10),
                ),
                CoachCourse(
                    coach_id=coach_yi_id,
                    course_id=demo_course_id,
                    round=1,
                    stage="exam_ready",
                    passed_at=None,
                    best_pct=None,
                    updated_at=now - timedelta(days=10),
                ),
            ]
        )

        # Activity records:
        # 甲: non-voided submitted exam 1 day ago (active_7d = True)
        # 丙: non-voided submitted exam 2 days ago (active_7d = True)
        # 乙: progress 10 days ago only (active_7d = False)
        demo_mat_id = int(
            db.scalar(
                select(Material.id)
                .where(Material.course_id == demo_course_id)
                .order_by(Material.id.asc())
            )
            or 0
        )
        assert demo_mat_id > 0

        db.add(
            Progress(
                coach_id=coach_yi_id,
                material_id=demo_mat_id,
                round=1,
                opened_at=now - timedelta(days=10),
                completed_at=now - timedelta(days=10),
            )
        )
        db.add_all(
            [
                Exam(
                    coach_id=coach_jia_id,
                    course_id=demo_course_id,
                    round=1,
                    attempt_no=1,
                    pass_pct=80,
                    reveal_policy="after_pass",
                    total_count=4,
                    started_at=now - timedelta(days=1, minutes=10),
                    deadline_at=now - timedelta(days=1) + timedelta(minutes=20),
                    submitted_at=now - timedelta(days=1),
                    submit_reason="manual",
                    correct_count=4,
                    score_pct=Decimal("100.00"),
                    passed=True,
                ),
                Exam(
                    coach_id=coach_bing_id,
                    course_id=demo_course_id,
                    round=1,
                    attempt_no=1,
                    pass_pct=80,
                    reveal_policy="after_pass",
                    total_count=4,
                    started_at=now - timedelta(days=2, minutes=10),
                    deadline_at=now - timedelta(days=2) + timedelta(minutes=20),
                    submitted_at=now - timedelta(days=2),
                    submit_reason="manual",
                    correct_count=1,
                    score_pct=Decimal("25.00"),
                    passed=False,
                ),
            ]
        )
        db.commit()

    admin_client = TestClient(app)
    branch_client = TestClient(app)
    team_client = TestClient(app)
    _admin_login(admin_client, username="demo_admin")
    _admin_login(branch_client, username="demo_branch")
    _admin_login(team_client, username="demo_team")

    # 1) Unfiltered dashboard (all published courses -> person x course rates!)
    # Admin: 4 coaches (甲, 丙, 己, 乙), 7 pairs:
    #   learned = 4/7 (0.5714), passed = 1/7 (0.1429), relearning = 1 (丙), active_7d = 2 (甲, 丙)
    r_adm = admin_client.get("/api/admin/dashboard")
    assert r_adm.status_code == 200, r_adm.text
    d_adm = r_adm.json()
    assert d_adm["coach_count"] == 4
    assert d_adm["learning_rate"] == round(4 / 7, 4)
    assert d_adm["pass_rate"] == round(1 / 7, 4)
    assert d_adm["relearning_count"] == 1
    assert d_adm["active_7d"] == 2
    assert d_adm["scope"] == "全校"
    assert len(d_adm["by_branch"]) == 2
    assert len(d_adm["by_team"]) == 3

    # Branch head (一分校): 3 coaches (甲, 丙, 己), 6 pairs:
    #   learned = 3/6 (0.5), passed = 1/6 (0.1667), relearning = 1 (丙), active_7d = 2 (甲, 丙)
    r_br = branch_client.get("/api/admin/dashboard")
    assert r_br.status_code == 200, r_br.text
    d_br = r_br.json()
    assert d_br["coach_count"] == 3
    assert d_br["learning_rate"] == 0.5
    assert d_br["pass_rate"] == round(1 / 6, 4)
    assert d_br["relearning_count"] == 1
    assert d_br["active_7d"] == 2
    assert [row["branch"] for row in d_br["by_branch"]] == ["一分校"]
    assert [(row["branch"], row["team"]) for row in d_br["by_team"]] == [
        ("一分校", "1队"),
        ("一分校", "2队"),
    ]

    # Team lead (一分校 / 1队): 2 coaches (甲, 丙), 4 pairs:
    #   learned = 3/4 (0.75), passed = 1/4 (0.25), relearning = 1 (丙), active_7d = 2 (甲, 丙)
    r_tl = team_client.get("/api/admin/dashboard")
    assert r_tl.status_code == 200, r_tl.text
    d_tl = r_tl.json()
    assert d_tl["coach_count"] == 2
    assert d_tl["learning_rate"] == 0.75
    assert d_tl["pass_rate"] == 0.25
    assert d_tl["relearning_count"] == 1
    assert d_tl["active_7d"] == 2
    assert [(row["branch"], row["team"]) for row in d_tl["by_team"]] == [("一分校", "1队")]

    # 2) Filtered by course_id = 演示课
    # Admin: 4 coaches -> learned=3/4 (0.75), passed=1/4 (0.25), relearning=1, active_7d=2
    r_adm_c1 = admin_client.get(f"/api/admin/dashboard?course_id={demo_course_id}")
    assert r_adm_c1.status_code == 200
    assert r_adm_c1.json()["coach_count"] == 4
    assert r_adm_c1.json()["learning_rate"] == 0.75
    assert r_adm_c1.json()["pass_rate"] == 0.25
    assert r_adm_c1.json()["relearning_count"] == 1
    assert r_adm_c1.json()["active_7d"] == 2
    assert r_adm_c1.json()["course_name"] == "演示课"

    # Branch head (一分校) on 演示课: 3 coaches (甲, 丙, 己) -> learned=2/3, passed=1/3
    r_br_c1 = branch_client.get(f"/api/admin/dashboard?course_id={demo_course_id}")
    assert r_br_c1.status_code == 200
    assert r_br_c1.json()["coach_count"] == 3
    assert r_br_c1.json()["learning_rate"] == round(2 / 3, 4)
    assert r_br_c1.json()["pass_rate"] == round(1 / 3, 4)

    # Team lead (一分校/1队) on 演示课: 2 coaches (甲, 丙) -> learned=2/2 (1.0), passed=1/2 (0.5)
    r_tl_c1 = team_client.get(f"/api/admin/dashboard?course_id={demo_course_id}")
    assert r_tl_c1.status_code == 200
    assert r_tl_c1.json()["coach_count"] == 2
    assert r_tl_c1.json()["learning_rate"] == 1.0
    assert r_tl_c1.json()["pass_rate"] == 0.5

    # 3) Filtered by course_id = 单板专项课 (excludes ski coach 乙)
    # Admin: 3 coaches (甲, 丙, 己) -> learned=1/3, passed=0.0, relearning=0, active_7d=0
    r_adm_c2 = admin_client.get(f"/api/admin/dashboard?course_id={sb_course_id}")
    assert r_adm_c2.status_code == 200
    assert r_adm_c2.json()["coach_count"] == 3
    assert r_adm_c2.json()["learning_rate"] == round(1 / 3, 4)
    assert r_adm_c2.json()["pass_rate"] == 0.0
    assert r_adm_c2.json()["relearning_count"] == 0
    assert r_adm_c2.json()["active_7d"] == 0

    # 4) R-08 scope cannot be widened via query params
    r_br_out = branch_client.get("/api/admin/dashboard?branch=二分校")
    assert r_br_out.status_code == 200
    assert r_br_out.json()["coach_count"] == 0
    assert r_br_out.json()["by_branch"] == []

    r_tl_out = team_client.get("/api/admin/dashboard?team=2队")
    assert r_tl_out.status_code == 200
    assert r_tl_out.json()["coach_count"] == 0
    assert r_tl_out.json()["by_team"] == []

    # 5) Unknown course_id -> 404
    r_404 = admin_client.get("/api/admin/dashboard?course_id=999999")
    assert r_404.status_code == 404
    assert r_404.json()["error"]["code"] == "NOT_FOUND"


# ========== Test 2: Coach who never opened course appears in unqualified list ==========


def test_unqualified_includes_never_opened_and_respects_scope(demo_env) -> None:
    """Coaches with NO coach_courses row still appear in /api/admin/unqualified with masked phones."""
    app, clock, _settings = demo_env
    course_id = _get_course_id(app, "演示课")

    # Only 测试甲 opens & passes 演示课; 测试乙 and 测试丙 NEVER open the course!
    coach_client = TestClient(app)
    _coach_login(coach_client, phone="13800000001", name="测试甲", pin="246810")
    _complete_required_docs(coach_client, clock, course_id)
    _take_and_submit_exam(app, coach_client, clock, course_id=course_id, pass_exam=True)

    # Confirm 测试乙 and 测试丙 genuinely have NO coach_courses rows in DB
    coach_yi_id = _get_coach_id(app, "测试乙")
    coach_bing_id = _get_coach_id(app, "测试丙")
    with _db_session(app) as db:
        assert (
            db.scalar(
                select(CoachCourse).where(
                    CoachCourse.coach_id == coach_yi_id,
                    CoachCourse.course_id == course_id,
                )
            )
            is None
        )
        assert (
            db.scalar(
                select(CoachCourse).where(
                    CoachCourse.coach_id == coach_bing_id,
                    CoachCourse.course_id == course_id,
                )
            )
            is None
        )

    admin_client = TestClient(app)
    branch_client = TestClient(app)
    team_client = TestClient(app)
    _admin_login(admin_client, username="demo_admin")
    _admin_login(branch_client, username="demo_branch")
    _admin_login(team_client, username="demo_team")

    # Missing required course_id -> 400 VALIDATION_FAILED
    r_missing = admin_client.get("/api/admin/unqualified")
    assert r_missing.status_code == 400
    assert r_missing.json()["error"]["code"] == "VALIDATION_FAILED"

    # Admin sees 测试丙 (一分校/1队) and 测试乙 (二分校/2队); 测试甲 (passed), 测试丁 (no phone), 测试戊 (disabled) excluded
    r_adm = admin_client.get(f"/api/admin/unqualified?course_id={course_id}")
    assert r_adm.status_code == 200, r_adm.text
    d_adm = r_adm.json()
    assert d_adm["total"] == 2
    names = {item["name"] for item in d_adm["items"]}
    assert names == {"测试丙", "测试乙"}
    for item in d_adm["items"]:
        assert "****" in item["phone_masked"]
        assert RAW_PHONE_RE.search(item["phone_masked"]) is None
        assert item["stage"] == "learning"
        assert item["best_pct"] is None
        assert item["attempts"] == 0

    # Branch head (一分校) and team lead (一分校/1队) see ONLY 测试丙
    for client in (branch_client, team_client):
        r = client.get(f"/api/admin/unqualified?course_id={course_id}")
        assert r.status_code == 200
        assert r.json()["total"] == 1
        assert r.json()["items"][0]["name"] == "测试丙"
        assert r.json()["items"][0]["phone_masked"] == "138****0003"

    # Out-of-scope filter cannot widen scope
    r_out = team_client.get(f"/api/admin/unqualified?course_id={course_id}&branch=二分校")
    assert r_out.status_code == 200
    assert r_out.json()["total"] == 0
    assert r_out.json()["items"] == []


# ========== Test 3: Voided exams excluded from ALL stats ==========


def test_voided_exams_excluded_from_all_stats(demo_env) -> None:
    """Voided exams must be excluded from dashboard pass_rate, relearning_count, active_7d, and unqualified."""
    app, clock, _settings = demo_env
    course_id = _get_course_id(app, "演示课")

    # Day 0: 测试甲 completes docs & passes; 测试乙 completes docs (no exam yet).
    c_jia = TestClient(app)
    _coach_login(c_jia, phone="13800000001", name="测试甲", pin="246810", device_id="dev-jia")
    _complete_required_docs(c_jia, clock, course_id)
    jia_exam_id = _take_and_submit_exam(app, c_jia, clock, course_id=course_id, pass_exam=True)

    c_yi = TestClient(app)
    _coach_login(c_yi, phone="13800000002", name="测试乙", pin="246810", device_id="dev-yi")
    _complete_required_docs(c_yi, clock, course_id)

    admin_client = TestClient(app)
    _admin_login(admin_client, username="demo_admin")

    # Advance 10 days so earlier progress & exam are outside the 7-day window.
    clock.advance(days=10)

    # Re-login 测试乙 (coach session expired after 7 days) and fail an exam TODAY.
    _coach_login(c_yi, phone="13800000002", name="测试乙", pin="246810", device_id="dev-yi-2")
    yi_exam_id = _take_and_submit_exam(app, c_yi, clock, course_id=course_id, pass_exam=False)

    # Re-login admin (admin session expired after 8 hours).
    _admin_login(admin_client, username="demo_admin")

    # Before voiding:
    # - coach_count = 3 (甲, 乙, 丙)
    # - pass_rate = 1/3 (甲)
    # - relearning_count = 1 (乙)
    # - active_7d = 1 (乙 submitted exam today; 甲's activity was 10 days ago)
    r_before = admin_client.get(f"/api/admin/dashboard?course_id={course_id}")
    assert r_before.status_code == 200
    d_before = r_before.json()
    assert d_before["coach_count"] == 3
    assert d_before["pass_rate"] == round(1 / 3, 4)
    assert d_before["relearning_count"] == 1
    assert d_before["active_7d"] == 1

    # Unqualified before void: 乙 (relearning, attempts=1, best_pct=0.0) and 丙 (learning, attempts=0)
    r_unq_before = admin_client.get(f"/api/admin/unqualified?course_id={course_id}")
    assert r_unq_before.status_code == 200
    unq_map_before = {i["name"]: i for i in r_unq_before.json()["items"]}
    assert set(unq_map_before.keys()) == {"测试乙", "测试丙"}
    assert unq_map_before["测试乙"]["stage"] == "relearning"
    assert unq_map_before["测试乙"]["attempts"] == 1
    assert unq_map_before["测试乙"]["best_pct"] == 0.0

    # Void BOTH 测试乙's failing exam (today) AND 测试甲's passing exam (10 days ago)
    r_void_yi = admin_client.post(
        f"/api/admin/exams/{yi_exam_id}/void",
        json={"reason": "来电误判切屏"},
        headers=CSRF_HEADERS,
    )
    assert r_void_yi.status_code == 200, r_void_yi.text

    r_void_jia = admin_client.post(
        f"/api/admin/exams/{jia_exam_id}/void",
        json={"reason": "试卷异常作废"},
        headers=CSRF_HEADERS,
    )
    assert r_void_jia.status_code == 200, r_void_jia.text

    # After voiding:
    # - pass_rate = 0.0 (甲's passing exam voided)
    # - relearning_count = 0 (乙's failing exam voided)
    # - active_7d = 0 (乙's voided exam submitted today MUST NOT count toward active_7d!)
    r_after = admin_client.get(f"/api/admin/dashboard?course_id={course_id}")
    assert r_after.status_code == 200
    d_after = r_after.json()
    assert d_after["coach_count"] == 3
    assert d_after["pass_rate"] == 0.0
    assert d_after["relearning_count"] == 0
    assert d_after["active_7d"] == 0

    # Unqualified after void: ALL 3 (甲, 乙, 丙); both 甲 and 乙 have attempts=0, best_pct=None, stage='exam_ready'
    r_unq_after = admin_client.get(f"/api/admin/unqualified?course_id={course_id}")
    assert r_unq_after.status_code == 200
    assert r_unq_after.json()["total"] == 3
    unq_map_after = {i["name"]: i for i in r_unq_after.json()["items"]}
    assert set(unq_map_after.keys()) == {"测试甲", "测试乙", "测试丙"}
    for nm in ("测试甲", "测试乙"):
        assert unq_map_after[nm]["stage"] == "exam_ready"
        assert unq_map_after[nm]["attempts"] == 0
        assert unq_map_after[nm]["best_pct"] is None


# ========== Test 4: Exported row count matches list total + formula injection protection ==========


def test_export_row_counts_match_list_totals_and_formula_safety(demo_env) -> None:
    """Every export (.xlsx) row count matches its list endpoint total across roles & filters."""
    app, clock, settings = demo_env
    course_id = _get_course_id(app, "演示课")

    # Add a coach with formula-trigger strings to verify api.md §6 formula-injection protection.
    _add_coach(
        app,
        settings,
        staff_no="=1+1",
        name="+测试公式",
        phone="13800000009",
        branch="一分校",
        team="1队",
        board="snowboard",
        board_raw="单板",
        duty="@SUM(A1:A2)",
    )

    # Create 2 exams: 测试甲 passes, 测试乙 fails.
    c_jia = TestClient(app)
    _coach_login(c_jia, phone="13800000001", name="测试甲", pin="246810", device_id="dev-exp-1")
    _complete_required_docs(c_jia, clock, course_id)
    _take_and_submit_exam(app, c_jia, clock, course_id=course_id, pass_exam=True)

    c_yi = TestClient(app)
    _coach_login(c_yi, phone="13800000002", name="测试乙", pin="246810", device_id="dev-exp-2")
    _complete_required_docs(c_yi, clock, course_id)
    _take_and_submit_exam(app, c_yi, clock, course_id=course_id, pass_exam=False)

    clients = {
        "admin": TestClient(app),
        "branch_head": TestClient(app),
        "team_lead": TestClient(app),
    }
    _admin_login(clients["admin"], username="demo_admin")
    _admin_login(clients["branch_head"], username="demo_branch")
    _admin_login(clients["team_lead"], username="demo_team")

    for role_name, client in clients.items():
        # 1) Coaches list vs coaches.xlsx (unfiltered + filtered by status=active)
        for qs in ("", "status=active", "login_state=ok", "board=snowboard"):
            suffix = f"?{qs}" if qs else ""
            r_list = client.get(f"/api/admin/coaches{suffix}")
            assert r_list.status_code == 200, (role_name, qs, r_list.text)
            list_total = r_list.json()["total"]

            r_exp = client.get(f"/api/admin/export/coaches.xlsx{suffix}")
            assert r_exp.status_code == 200, (role_name, qs, r_exp.text)
            assert r_exp.headers.get("cache-control") == "no-store"
            info_line, _headers, rows, wb = _load_xlsx_rows(r_exp.content)
            try:
                assert "导出人：" in info_line
                assert "导出时间：" in info_line
                assert "范围：" in info_line
                assert len(rows) == list_total, f"{role_name} coaches {qs}: {len(rows)} != {list_total}"
            finally:
                wb.close()

        # 2) Exams list vs exams.xlsx (unfiltered + filtered by passed=true / passed=false)
        for qs in ("", f"course_id={course_id}", "passed=true", "passed=false"):
            suffix = f"?{qs}" if qs else ""
            r_list = client.get(f"/api/admin/exams{suffix}")
            assert r_list.status_code == 200, (role_name, qs, r_list.text)
            list_total = r_list.json()["total"]

            r_exp = client.get(f"/api/admin/export/exams.xlsx{suffix}")
            assert r_exp.status_code == 200, (role_name, qs, r_exp.text)
            _info, _headers, rows, wb = _load_xlsx_rows(r_exp.content)
            try:
                assert len(rows) == list_total, f"{role_name} exams {qs}: {len(rows)} != {list_total}"
            finally:
                wb.close()

        # 3) Unqualified list vs unqualified.xlsx (all + stage=relearning + stage=learning)
        for qs in (
            f"course_id={course_id}",
            f"course_id={course_id}&stage=relearning",
            f"course_id={course_id}&stage=learning",
        ):
            r_list = client.get(f"/api/admin/unqualified?{qs}")
            assert r_list.status_code == 200, (role_name, qs, r_list.text)
            list_total = r_list.json()["total"]

            r_exp = client.get(f"/api/admin/export/unqualified.xlsx?{qs}")
            assert r_exp.status_code == 200, (role_name, qs, r_exp.text)
            _info, _headers, rows, wb = _load_xlsx_rows(r_exp.content)
            try:
                assert len(rows) == list_total, (
                    f"{role_name} unqualified {qs}: {len(rows)} != {list_total}"
                )
            finally:
                wb.close()

    # Verify formula-injection protection on the formula-prefixed coach row
    r_formula = clients["admin"].get("/api/admin/export/coaches.xlsx?q=测试公式")
    assert r_formula.status_code == 200
    wb = openpyxl.load_workbook(io.BytesIO(r_formula.content))
    try:
        ws = wb.active
        assert ws is not None
        staff_cell = ws.cell(row=3, column=1)
        name_cell = ws.cell(row=3, column=2)
        duty_cell = ws.cell(row=3, column=8)
        assert staff_cell.value == "=1+1"
        assert staff_cell.data_type == "s"
        assert staff_cell.quotePrefix is True
        assert name_cell.value == "+测试公式"
        assert name_cell.data_type == "s"
        assert name_cell.quotePrefix is True
        assert duty_cell.value == "@SUM(A1:A2)"
        assert duty_cell.data_type == "s"
        assert duty_cell.quotePrefix is True
    finally:
        wb.close()


# ========== Test 5: R-09 full_phone 403 enforcement & export.download audit ==========


def test_export_full_phone_permission_and_audit_logging(demo_env) -> None:
    """branch_head/team_lead get 403 on full_phone=true; admin gets 200 with full phones & clean audit."""
    app, clock, _settings = demo_env
    course_id = _get_course_id(app, "演示课")

    # Create one submitted exam so exams.xlsx has rows to inspect
    c_jia = TestClient(app)
    _coach_login(c_jia, phone="13800000001", name="测试甲", pin="246810", device_id="dev-r09")
    _complete_required_docs(c_jia, clock, course_id)
    _take_and_submit_exam(app, c_jia, clock, course_id=course_id, pass_exam=True)

    admin_client = TestClient(app)
    branch_client = TestClient(app)
    team_client = TestClient(app)
    _admin_login(admin_client, username="demo_admin")
    _admin_login(branch_client, username="demo_branch")
    _admin_login(team_client, username="demo_team")

    export_urls = [
        "/api/admin/export/coaches.xlsx?full_phone=true",
        "/api/admin/export/exams.xlsx?full_phone=true",
        f"/api/admin/export/unqualified.xlsx?course_id={course_id}&full_phone=true",
    ]

    # 1) branch_head and team_lead MUST get 403 FORBIDDEN on ALL 3 endpoints (never silent downgrade)
    for non_admin_client in (branch_client, team_client):
        for url in export_urls:
            r = non_admin_client.get(url)
            assert r.status_code == 403, (url, r.text)
            assert r.json()["error"]["code"] == "FORBIDDEN"

    # Rejected 403 attempts must NOT write export.download audit logs
    with _db_session(app) as db:
        denied_audit_count = len(
            db.scalars(select(AuditLog).where(AuditLog.action == "export.download")).all()
        )
        assert denied_audit_count == 0

    # 2) team_lead without full_phone -> 200 with masked phones ONLY (zero raw phones)
    r_tl_ok = team_client.get("/api/admin/export/coaches.xlsx")
    assert r_tl_ok.status_code == 200
    assert r_tl_ok.headers.get("cache-control") == "no-store"
    _info, _headers, tl_rows, wb = _load_xlsx_rows(r_tl_ok.content)
    try:
        phones = [str(row[2] or "") for row in tl_rows]
        assert phones
        assert all("****" in p for p in phones if p)
        assert all(RAW_PHONE_RE.search(p) is None for p in phones)
    finally:
        wb.close()

    # 3) admin with full_phone=true -> 200 with unmasked 11-digit phones on all 3 exports
    r_adm_coaches = admin_client.get("/api/admin/export/coaches.xlsx?full_phone=true&q=13800000001")
    assert r_adm_coaches.status_code == 200
    _info, _headers, adm_coach_rows, wb = _load_xlsx_rows(r_adm_coaches.content)
    try:
        assert len(adm_coach_rows) == 1
        assert adm_coach_rows[0][2] == "13800000001"
    finally:
        wb.close()

    r_adm_exams = admin_client.get("/api/admin/export/exams.xlsx?full_phone=true")
    assert r_adm_exams.status_code == 200
    _info, _headers, adm_exam_rows, wb = _load_xlsx_rows(r_adm_exams.content)
    try:
        assert len(adm_exam_rows) == 1
        assert adm_exam_rows[0][4] == "13800000001"
    finally:
        wb.close()

    r_adm_unq = admin_client.get(
        f"/api/admin/export/unqualified.xlsx?course_id={course_id}&full_phone=true"
    )
    assert r_adm_unq.status_code == 200
    _info, _headers, adm_unq_rows, wb = _load_xlsx_rows(r_adm_unq.content)
    try:
        assert len(adm_unq_rows) == 2
        assert {row[2] for row in adm_unq_rows} == {"13800000002", "13800000003"}
    finally:
        wb.close()

    # 4) Verify all 4 successful exports wrote `export.download` audit logs with NO raw phone numbers
    with _db_session(app) as db:
        logs = list(
            db.scalars(
                select(AuditLog)
                .where(AuditLog.action == "export.download")
                .order_by(AuditLog.id.asc())
            ).all()
        )
        assert len(logs) == 4
        assert logs[0].detail["export_kind"] == "coaches"
        assert logs[0].detail["full_phone"] is False
        assert logs[0].detail["row_count"] == len(tl_rows)

        assert logs[1].detail["export_kind"] == "coaches"
        assert logs[1].detail["full_phone"] is True
        assert logs[1].detail["row_count"] == 1

        assert logs[2].detail["export_kind"] == "exams"
        assert logs[2].detail["full_phone"] is True
        assert logs[2].detail["row_count"] == 1

        assert logs[3].detail["export_kind"] == "unqualified"
        assert logs[3].detail["full_phone"] is True
        assert logs[3].detail["row_count"] == 2

        for log in logs:
            serialized = json.dumps(log.detail, ensure_ascii=False)
            assert RAW_PHONE_RE.search(serialized) is None, f"Raw phone leaked in audit: {serialized}"
