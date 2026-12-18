"""T-17 tests: admin exam list/detail (R-08, R-09), screen-switch events, and transactional void (R-38, R-43)."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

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
    Exam,
    ExamItem,
    Material,
    Progress,
    RelearnTask,
)
from app.seed import DEMO_ADMIN_PASSWORD, seed_demo_data

TEST_DB_URL = "postgresql://127.0.0.1/wanlong_test"
CSRF_HEADERS = {"X-Requested-With": "wanlong"}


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


def _coach_login(
    client: TestClient,
    *,
    phone: str = "13800000001",
    name: str = "测试甲",
    pin: str = "246810",
    device_id: str = "dev-t17",
) -> None:
    res = client.post(
        "/api/auth/coach/login",
        json={"phone": phone, "name": name, "pin": pin, "device_id": device_id},
        headers=CSRF_HEADERS,
    )
    assert res.status_code == 200, res.text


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


def _get_demo_course_id(app) -> int:
    with _db_session(app) as db:
        cid = db.scalar(select(Course.id).where(Course.name == "演示课"))
        assert cid is not None
        return int(cid)


def _get_coach_id(app, name: str) -> int:
    with _db_session(app) as db:
        cid = db.scalar(select(Coach.id).where(Coach.name == name))
        assert cid is not None
        return int(cid)


def _complete_required_docs(client: TestClient, clock: FakeClock, course_id: int) -> list[int]:
    r_detail = client.get(f"/api/courses/{course_id}")
    assert r_detail.status_code == 200, r_detail.text
    completed_ids: list[int] = []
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
            completed_ids.append(int(mat["id"]))
    return completed_ids


def _pick_wrong_choice(snapshot: dict[str, Any]) -> list[str]:
    answer = [str(k) for k in snapshot["answer"]]
    if snapshot["type"] == "multiple":
        return [answer[0]]
    for opt in snapshot["options"]:
        key = str(opt["key"])
        if key not in answer:
            return [key]
    raise AssertionError("No wrong option found")


def _take_exam(
    app,
    client: TestClient,
    course_id: int,
    *,
    correct_n: int | None = None,
    all_correct: bool = False,
    submit: bool = True,
) -> int:
    """Start an exam, answer questions (all right, all wrong, or exact correct_n), and optionally submit."""
    r_start = client.post(f"/api/courses/{course_id}/exams", headers=CSRF_HEADERS)
    assert r_start.status_code in (200, 201), r_start.text
    exam_id = int(r_start.json()["id"])

    with _db_session(app) as db:
        items = list(
            db.scalars(
                select(ExamItem).where(ExamItem.exam_id == exam_id).order_by(ExamItem.seq.asc())
            ).all()
        )
        answers: list[tuple[int, list[str]]] = []
        for idx, item in enumerate(items):
            snap = item.snapshot
            want_right = all_correct or (correct_n is not None and idx < correct_n)
            chosen = [str(k) for k in snap["answer"]] if want_right else _pick_wrong_choice(snap)
            answers.append((int(item.seq), chosen))

    for seq, chosen in answers:
        r_save = client.put(
            f"/api/exams/{exam_id}/items/{seq}",
            json={"chosen": chosen},
            headers=CSRF_HEADERS,
        )
        assert r_save.status_code == 200, r_save.text

    if submit:
        r_sub = client.post(f"/api/exams/{exam_id}/submit", headers=CSRF_HEADERS)
        assert r_sub.status_code == 200, r_sub.text

    return exam_id


# ========== 1. Void failed exam -> exam_ready + round restored + relearn cancelled ==========


def test_void_failed_exam_restores_exam_ready_round_and_cancels_relearn(demo_env) -> None:
    app, clock, _settings = demo_env
    course_id = _get_demo_course_id(app)
    coach_id = _get_coach_id(app, "测试甲")

    coach_client = TestClient(app)
    _coach_login(coach_client, phone="13800000001", name="测试甲", pin="246810")
    _complete_required_docs(coach_client, clock, course_id)

    clock.advance(minutes=1)
    exam_id = _take_exam(app, coach_client, course_id, all_correct=False, submit=True)

    # Verify failed exam moved coach into round=2, stage=relearning with active relearn_tasks.
    with _db_session(app) as db:
        cc = db.scalar(
            select(CoachCourse).where(
                CoachCourse.coach_id == coach_id,
                CoachCourse.course_id == course_id,
            )
        )
        assert cc is not None
        assert cc.round == 2
        assert cc.stage == "relearning"
        assert cc.passed_at is None
        assert cc.best_pct == Decimal("0.00")

        active_tasks = list(
            db.scalars(
                select(RelearnTask).where(
                    RelearnTask.exam_id == exam_id,
                    RelearnTask.cancelled_at.is_(None),
                )
            ).all()
        )
        assert len(active_tasks) >= 1

    # Admin voids the failed exam.
    admin_client = TestClient(app)
    _admin_login(admin_client, username="demo_admin")

    clock.advance(minutes=5)
    r_void = admin_client.post(
        f"/api/admin/exams/{exam_id}/void",
        json={"reason": "  来电误判  "},
        headers=CSRF_HEADERS,
    )
    assert r_void.status_code == 200, r_void.text
    body = r_void.json()
    assert body["id"] == exam_id
    assert body["voided"] is True
    assert body["void_reason"] == "来电误判"
    assert body["voided_at"] is not None
    assert body["voided_by"] is not None
    assert body["voided_by_name"] == "演示管理员"
    assert body["can_void"] is False
    assert body["phone_masked"] == "138****0001"
    assert "13800000001" not in r_void.text

    # Verify DB state after void: exam NOT deleted, relearn cancelled, coach_courses restored, audit written.
    with _db_session(app) as db:
        exam = db.scalar(select(Exam).where(Exam.id == exam_id))
        assert exam is not None
        assert exam.voided_at is not None
        assert exam.void_reason == "来电误判"

        remaining_active = list(
            db.scalars(
                select(RelearnTask).where(
                    RelearnTask.exam_id == exam_id,
                    RelearnTask.cancelled_at.is_(None),
                )
            ).all()
        )
        assert remaining_active == []
        cancelled_tasks = list(
            db.scalars(
                select(RelearnTask).where(
                    RelearnTask.exam_id == exam_id,
                    RelearnTask.cancelled_at.is_not(None),
                )
            ).all()
        )
        assert len(cancelled_tasks) >= 1

        cc = db.scalar(
            select(CoachCourse).where(
                CoachCourse.coach_id == coach_id,
                CoachCourse.course_id == course_id,
            )
        )
        assert cc is not None
        assert cc.round == 1
        assert cc.stage == "exam_ready"
        assert cc.best_pct is None
        assert cc.passed_at is None

        audit = db.scalar(
            select(AuditLog)
            .where(AuditLog.action == "exam.void", AuditLog.target_id == str(exam_id))
            .order_by(AuditLog.id.desc())
        )
        assert audit is not None
        assert audit.target_type == "exam"
        assert audit.detail["course_name"] == "演示课"
        assert audit.detail["coach_name"] == "测试甲"
        assert audit.detail["reason"] == "来电误判"
        assert audit.detail["changes"]["stage"] == {"before": "relearning", "after": "exam_ready"}
        assert audit.detail["changes"]["round"] == {"before": 2, "after": 1}

    # Coach can immediately start a new exam without relearning.
    r_retake = coach_client.post(f"/api/courses/{course_id}/exams", headers=CSRF_HEADERS)
    assert r_retake.status_code == 201, r_retake.text
    assert r_retake.json()["attempt_no"] == 2


# ========== 2. Void sole passing -> passed_at NULL; void 2nd passing -> preserves 1st passed_at ==========


def test_void_sole_passing_clears_passed_at_and_second_pass_preserves_first(demo_env) -> None:
    app, clock, _settings = demo_env
    course_id = _get_demo_course_id(app)
    coach_id = _get_coach_id(app, "测试甲")

    coach_client = TestClient(app)
    _coach_login(coach_client, phone="13800000001", name="测试甲", pin="246810")
    _complete_required_docs(coach_client, clock, course_id)

    admin_client = TestClient(app)
    _admin_login(admin_client, username="demo_admin")

    # Part A: Sole passing exam voided -> passed_at becomes NULL, best_pct becomes NULL.
    clock.advance(minutes=1)
    exam1_id = _take_exam(app, coach_client, course_id, all_correct=True, submit=True)

    with _db_session(app) as db:
        cc = db.scalar(
            select(CoachCourse).where(
                CoachCourse.coach_id == coach_id,
                CoachCourse.course_id == course_id,
            )
        )
        assert cc is not None
        assert cc.passed_at is not None
        assert cc.best_pct == Decimal("100.00")

    clock.advance(minutes=2)
    r_void1 = admin_client.post(
        f"/api/admin/exams/{exam1_id}/void",
        json={"reason": "核查作废唯一及格场次"},
        headers=CSRF_HEADERS,
    )
    assert r_void1.status_code == 200, r_void1.text

    with _db_session(app) as db:
        cc = db.scalar(
            select(CoachCourse).where(
                CoachCourse.coach_id == coach_id,
                CoachCourse.course_id == course_id,
            )
        )
        assert cc is not None
        assert cc.passed_at is None
        assert cc.best_pct is None
        assert cc.stage == "exam_ready"
        assert cc.round == 1

    # Part B: Two passing exams (attempt 2 passes at 100%, attempt 3 passes later at 100%,
    # or let's make attempt 2 pass at 75%? Demo pass_pct=80, draw_count=4 -> 4/4=100% passes, 3/4=75% fails.
    # So lower course pass_pct to 75 to test distinct scores: 3/4=75% (pass) then 4/4=100% (pass).)
    with _db_session(app) as db:
        course = db.scalar(select(Course).where(Course.id == course_id))
        assert course is not None
        course.pass_pct = 75
        db.commit()

    clock.advance(minutes=3)
    exam2_id = _take_exam(app, coach_client, course_id, correct_n=3, submit=True)
    with _db_session(app) as db:
        exam2 = db.scalar(select(Exam).where(Exam.id == exam2_id))
        assert exam2 is not None
        assert exam2.passed is True
        assert exam2.score_pct == Decimal("75.00")
        first_pass_at = exam2.submitted_at
        assert first_pass_at is not None

    clock.advance(minutes=10)
    exam3_id = _take_exam(app, coach_client, course_id, all_correct=True, submit=True)
    with _db_session(app) as db:
        cc = db.scalar(
            select(CoachCourse).where(
                CoachCourse.coach_id == coach_id,
                CoachCourse.course_id == course_id,
            )
        )
        assert cc is not None
        assert cc.passed_at == first_pass_at
        assert cc.best_pct == Decimal("100.00")

    # Voiding the 2nd passing exam (attempt 3) must preserve attempt 2's passed_at and restore best_pct=75.00.
    clock.advance(minutes=2)
    r_void3 = admin_client.post(
        f"/api/admin/exams/{exam3_id}/void",
        json={"reason": "作废第二次及格"},
        headers=CSRF_HEADERS,
    )
    assert r_void3.status_code == 200, r_void3.text

    with _db_session(app) as db:
        cc = db.scalar(
            select(CoachCourse).where(
                CoachCourse.coach_id == coach_id,
                CoachCourse.course_id == course_id,
            )
        )
        assert cc is not None
        assert cc.passed_at == first_pass_at
        assert cc.best_pct == Decimal("75.00")
        assert cc.stage == "exam_ready"
        assert cc.round == 1


# ========== 3. Void after partial relearn progress -> retake & fail again -> progress starts from 0 ==========


def test_void_after_partial_relearn_then_fail_again_resets_progress_to_zero(demo_env) -> None:
    app, clock, _settings = demo_env
    course_id = _get_demo_course_id(app)
    coach_id = _get_coach_id(app, "测试甲")

    coach_client = TestClient(app)
    _coach_login(coach_client, phone="13800000001", name="测试甲", pin="246810")
    _complete_required_docs(coach_client, clock, course_id)

    # Attempt 1: fail -> enters round 2 relearning (with both docs required since demo has 2 categories & 4 questions).
    clock.advance(minutes=1)
    exam1_id = _take_exam(app, coach_client, course_id, all_correct=False, submit=True)

    with _db_session(app) as db:
        relearn_mat_ids = list(
            db.scalars(
                select(RelearnTask.material_id)
                .where(
                    RelearnTask.exam_id == exam1_id,
                    RelearnTask.cancelled_at.is_(None),
                )
                .order_by(RelearnTask.material_id.asc())
            ).all()
        )
        assert len(relearn_mat_ids) >= 2

    # Coach completes the FIRST relearn material in round 2 (partial relearn progress).
    first_mat_id = int(relearn_mat_ids[0])
    r_open = coach_client.post(f"/api/materials/{first_mat_id}/open", headers=CSRF_HEADERS)
    assert r_open.status_code == 200, r_open.text
    assert r_open.json()["round"] == 2
    nonce = r_open.json()["play_nonce"]
    clock.advance(seconds=2)
    r_done = coach_client.post(
        f"/api/materials/{first_mat_id}/doc-complete",
        json={"play_nonce": nonce, "reached_bottom": True},
        headers=CSRF_HEADERS,
    )
    assert r_done.status_code == 200, r_done.text
    assert r_done.json()["completed"] is True
    assert r_done.json()["course_stage"] == "relearning"

    # Admin voids Attempt 1. Per states.md §2 step 5, round=2 progress row MUST be preserved (not deleted).
    admin_client = TestClient(app)
    _admin_login(admin_client, username="demo_admin")
    clock.advance(minutes=2)
    r_void = admin_client.post(
        f"/api/admin/exams/{exam1_id}/void",
        json={"reason": "误判作废"},
        headers=CSRF_HEADERS,
    )
    assert r_void.status_code == 200, r_void.text

    with _db_session(app) as db:
        preserved_prog = db.scalar(
            select(Progress).where(
                Progress.coach_id == coach_id,
                Progress.material_id == first_mat_id,
                Progress.round == 2,
            )
        )
        assert preserved_prog is not None
        assert preserved_prog.completed_at is not None

    # Coach retakes (Attempt 2, round 1) and fails again -> re-enters round 2.
    # T-16 reset_round_progress must zero out the stale round=2 progress!
    clock.advance(minutes=2)
    exam2_id = _take_exam(app, coach_client, course_id, all_correct=False, submit=True)

    with _db_session(app) as db:
        reset_prog = db.scalar(
            select(Progress).where(
                Progress.coach_id == coach_id,
                Progress.material_id == first_mat_id,
                Progress.round == 2,
            )
        )
        assert reset_prog is not None
        assert reset_prog.completed_at is None
        assert reset_prog.max_pos_sec == Decimal("0")
        assert reset_prog.last_pos_sec == Decimal("0")
        assert reset_prog.last_beat_at is None

    # Course detail confirms coach is in round 2 relearning with 0 completed materials.
    r_course = coach_client.get(f"/api/courses/{course_id}")
    assert r_course.status_code == 200, r_course.text
    course_data = r_course.json()
    assert course_data["round"] == 2
    assert course_data["stage"] == "relearning"
    assert course_data["done_count"] == 0
    for mat in course_data["materials"]:
        if mat["required"]:
            assert mat["completed"] is False

    # Exam 2 result also shows relearn items all uncompleted.
    r_res2 = coach_client.get(f"/api/exams/{exam2_id}/result")
    assert r_res2.status_code == 200, r_res2.text
    assert len(r_res2.json()["relearn"]) >= 1
    assert all(item["completed"] is False for item in r_res2.json()["relearn"])


# ========== 4. RBAC (403 for branch_head & team_lead) + R-08 scope isolation + R-09 masking ==========


def test_rbac_void_forbidden_and_scope_isolation_for_branch_head_and_team_lead(demo_env) -> None:
    app, clock, _settings = demo_env
    course_id = _get_demo_course_id(app)

    # Coach A (测试甲, 一分校/1队) fails an exam with screen-switch events.
    coach_a = TestClient(app)
    _coach_login(coach_a, phone="13800000001", name="测试甲", pin="246810", device_id="dev-a")
    _complete_required_docs(coach_a, clock, course_id)

    clock.advance(minutes=1)
    r_start_a = coach_a.post(f"/api/courses/{course_id}/exams", headers=CSRF_HEADERS)
    assert r_start_a.status_code == 201
    exam_a_id = int(r_start_a.json()["id"])

    # Record a counted switch event (> 5000 ms) and a reconnect event.
    r_ev1 = coach_a.post(
        f"/api/exams/{exam_a_id}/events",
        json={"type": "leave"},
        headers=CSRF_HEADERS,
    )
    assert r_ev1.status_code == 200
    clock.advance(seconds=6)
    r_ev2 = coach_a.post(
        f"/api/exams/{exam_a_id}/events",
        json={"type": "return"},
        headers=CSRF_HEADERS,
    )
    assert r_ev2.status_code == 200
    assert r_ev2.json()["leave_count"] == 1
    clock.advance(seconds=1)
    r_ev3 = coach_a.post(
        f"/api/exams/{exam_a_id}/events",
        json={"type": "reconnect"},
        headers=CSRF_HEADERS,
    )
    assert r_ev3.status_code == 200

    # Submit wrong (exam fails; reveal_policy=after_pass so coach does NOT see answers).
    r_sub_a = coach_a.post(f"/api/exams/{exam_a_id}/submit", headers=CSRF_HEADERS)
    assert r_sub_a.status_code == 200
    assert r_sub_a.json()["passed"] is False
    assert r_sub_a.json()["answers_revealed"] is False
    assert all("answer" not in item for item in r_sub_a.json()["items"])

    # Coach B (测试乙, 二分校/2队) passes an exam.
    coach_b = TestClient(app)
    _coach_login(coach_b, phone="13800000002", name="测试乙", pin="246810", device_id="dev-b")
    _complete_required_docs(coach_b, clock, course_id)
    clock.advance(minutes=1)
    exam_b_id = _take_exam(app, coach_b, course_id, all_correct=True, submit=True)

    # Admin sees BOTH exams.
    admin_client = TestClient(app)
    _admin_login(admin_client, username="demo_admin")
    r_admin_list = admin_client.get("/api/admin/exams")
    assert r_admin_list.status_code == 200
    assert r_admin_list.json()["total"] == 2
    assert "13800000001" not in r_admin_list.text
    assert "13800000002" not in r_admin_list.text

    # Branch head (一分校) sees ONLY exam_a; cannot widen to 二分校; gets 404 on exam_b; 403 on void.
    branch_client = TestClient(app)
    _admin_login(branch_client, username="demo_branch")

    r_bh_list = branch_client.get("/api/admin/exams")
    assert r_bh_list.status_code == 200
    assert r_bh_list.json()["total"] == 1
    assert r_bh_list.json()["items"][0]["id"] == exam_a_id
    assert r_bh_list.json()["items"][0]["can_void"] is False

    r_bh_widen = branch_client.get("/api/admin/exams", params={"branch": "二分校"})
    assert r_bh_widen.status_code == 200
    assert r_bh_widen.json()["total"] == 0

    r_bh_detail_out = branch_client.get(f"/api/admin/exams/{exam_b_id}")
    assert r_bh_detail_out.status_code == 404
    assert r_bh_detail_out.json()["error"]["code"] == "NOT_FOUND"

    r_bh_void = branch_client.post(
        f"/api/admin/exams/{exam_a_id}/void",
        json={"reason": "无权作废"},
        headers=CSRF_HEADERS,
    )
    assert r_bh_void.status_code == 403
    assert r_bh_void.json()["error"]["code"] == "FORBIDDEN"

    # Team lead (一分校/1队) sees ONLY exam_a; detail ALWAYS reveals answers + full events; 404 on exam_b; 403 on void.
    team_client = TestClient(app)
    _admin_login(team_client, username="demo_team")

    r_tl_list = team_client.get("/api/admin/exams")
    assert r_tl_list.status_code == 200
    assert r_tl_list.json()["total"] == 1
    assert r_tl_list.json()["items"][0]["id"] == exam_a_id
    assert r_tl_list.json()["items"][0]["phone_masked"] == "138****0001"

    r_tl_widen = team_client.get("/api/admin/exams", params={"branch": "二分校", "team": "2队"})
    assert r_tl_widen.status_code == 200
    assert r_tl_widen.json()["total"] == 0

    r_tl_detail_out = team_client.get(f"/api/admin/exams/{exam_b_id}")
    assert r_tl_detail_out.status_code == 404
    assert r_tl_detail_out.json()["error"]["code"] == "NOT_FOUND"

    r_tl_detail_in = team_client.get(f"/api/admin/exams/{exam_a_id}")
    assert r_tl_detail_in.status_code == 200, r_tl_detail_in.text
    detail = r_tl_detail_in.json()
    assert detail["id"] == exam_a_id
    assert detail["answers_revealed"] is True
    assert detail["can_void"] is False
    assert detail["phone_masked"] == "138****0001"
    assert "13800000001" not in r_tl_detail_in.text
    assert len(detail["items"]) == 4
    for item in detail["items"]:
        assert "answer" in item and len(item["answer"]) >= 1
        assert "analysis" in item
    assert len(detail["events"]) == 3
    assert [ev["type"] for ev in detail["events"]] == ["leave", "return", "reconnect"]
    assert detail["events"][1]["counted"] is True
    assert detail["events"][1]["duration_ms"] >= 6000

    r_tl_void = team_client.post(
        f"/api/admin/exams/{exam_a_id}/void",
        json={"reason": "无权作废"},
        headers=CSRF_HEADERS,
    )
    assert r_tl_void.status_code == 403
    assert r_tl_void.json()["error"]["code"] == "FORBIDDEN"


# ========== 5. Void guard rails: earlier attempt, in_exam, double-void, empty reason, 404 ==========


def test_void_guard_rails_earlier_attempt_in_exam_double_void_and_validation(demo_env) -> None:
    app, clock, _settings = demo_env
    course_id = _get_demo_course_id(app)

    coach_client = TestClient(app)
    _coach_login(coach_client, phone="13800000001", name="测试甲", pin="246810")
    _complete_required_docs(coach_client, clock, course_id)

    admin_client = TestClient(app)
    _admin_login(admin_client, username="demo_admin")

    # Non-existent exam -> 404.
    r_404 = admin_client.post(
        "/api/admin/exams/999999/void",
        json={"reason": "不存在"},
        headers=CSRF_HEADERS,
    )
    assert r_404.status_code == 404
    assert r_404.json()["error"]["code"] == "NOT_FOUND"

    # Attempt 1: pass.
    clock.advance(minutes=1)
    exam1_id = _take_exam(app, coach_client, course_id, all_correct=True, submit=True)

    # Empty / whitespace-only reason -> 400 VALIDATION_FAILED.
    for bad_reason in ("", "   \t\n "):
        r_bad = admin_client.post(
            f"/api/admin/exams/{exam1_id}/void",
            json={"reason": bad_reason},
            headers=CSRF_HEADERS,
        )
        assert r_bad.status_code == 400, r_bad.text
        assert r_bad.json()["error"]["code"] == "VALIDATION_FAILED"

    # Start Attempt 2 (leave it open -> coach is currently in_exam).
    clock.advance(minutes=1)
    exam2_id = _take_exam(app, coach_client, course_id, all_correct=True, submit=False)

    # Admin detail on in-progress exam works cleanly and shows answers + can_void=False.
    r_inprog_detail = admin_client.get(f"/api/admin/exams/{exam2_id}")
    assert r_inprog_detail.status_code == 200, r_inprog_detail.text
    inprog_data = r_inprog_detail.json()
    assert inprog_data["submitted_at"] is None
    assert inprog_data["answers_revealed"] is True
    assert inprog_data["can_void"] is False
    assert all("answer" in item for item in inprog_data["items"])

    # Cannot void open exam while in_exam -> 409 INVALID_STATE.
    r_void_open = admin_client.post(
        f"/api/admin/exams/{exam2_id}/void",
        json={"reason": "考试中不能作废"},
        headers=CSRF_HEADERS,
    )
    assert r_void_open.status_code == 409
    assert r_void_open.json()["error"]["code"] == "INVALID_STATE"

    # Cannot void Attempt 1 while coach is in_exam -> 409 INVALID_STATE.
    r_void_prev_while_open = admin_client.post(
        f"/api/admin/exams/{exam1_id}/void",
        json={"reason": "考试中不能作废历史"},
        headers=CSRF_HEADERS,
    )
    assert r_void_prev_while_open.status_code == 409
    assert r_void_prev_while_open.json()["error"]["code"] == "INVALID_STATE"

    # Submit Attempt 2.
    r_sub2 = coach_client.post(f"/api/exams/{exam2_id}/submit", headers=CSRF_HEADERS)
    assert r_sub2.status_code == 200

    # Cannot void earlier attempt (Attempt 1 when Attempt 2 exists) -> 409 INVALID_STATE.
    r_void_earlier = admin_client.post(
        f"/api/admin/exams/{exam1_id}/void",
        json={"reason": "不能作废更早场次"},
        headers=CSRF_HEADERS,
    )
    assert r_void_earlier.status_code == 409
    assert r_void_earlier.json()["error"]["code"] == "INVALID_STATE"

    # Void Attempt 2 succeeds.
    r_void2 = admin_client.post(
        f"/api/admin/exams/{exam2_id}/void",
        json={"reason": "作废最近一场"},
        headers=CSRF_HEADERS,
    )
    assert r_void2.status_code == 200, r_void2.text

    # Double-voiding Attempt 2 -> 409 INVALID_STATE.
    r_double = admin_client.post(
        f"/api/admin/exams/{exam2_id}/void",
        json={"reason": "重复作废"},
        headers=CSRF_HEADERS,
    )
    assert r_double.status_code == 409
    assert r_double.json()["error"]["code"] == "INVALID_STATE"

    # Attempt 1 is STILL not the max attempt_no (max is 2), so voiding Attempt 1 is still refused.
    r_void_earlier_after = admin_client.post(
        f"/api/admin/exams/{exam1_id}/void",
        json={"reason": "尝试作废更早场次"},
        headers=CSRF_HEADERS,
    )
    assert r_void_earlier_after.status_code == 409
    assert r_void_earlier_after.json()["error"]["code"] == "INVALID_STATE"


# ========== 6. Admin exam list filters (course_id, passed, submit_reason, voided, include_voided, from/to, q) ==========


def test_admin_exams_list_filters(demo_env) -> None:
    app, clock, _settings = demo_env
    course_id = _get_demo_course_id(app)

    coach_a = TestClient(app)
    _coach_login(coach_a, phone="13800000001", name="测试甲", pin="246810", device_id="dev-fa")
    _complete_required_docs(coach_a, clock, course_id)

    # Attempt 1 (测试甲): fail at 10:01, then voided.
    clock.advance(minutes=1)
    exam1_id = _take_exam(app, coach_a, course_id, all_correct=False, submit=True)

    admin_client = TestClient(app)
    _admin_login(admin_client, username="demo_admin")
    assert (
        admin_client.post(
            f"/api/admin/exams/{exam1_id}/void",
            json={"reason": "误判"},
            headers=CSRF_HEADERS,
        ).status_code
        == 200
    )

    # Attempt 2 (测试乙): pass on next day.
    coach_b = TestClient(app)
    _coach_login(coach_b, phone="13800000002", name="测试乙", pin="246810", device_id="dev-fb")
    _complete_required_docs(coach_b, clock, course_id)
    clock.advance(days=1)
    exam2_id = _take_exam(app, coach_b, course_id, all_correct=True, submit=True)

    # Re-login admin because clock advanced by 1 day (> 8h admin session TTL per R-07).
    _admin_login(admin_client, username="demo_admin")

    # Default returns both (voided + non-voided).
    r_all = admin_client.get("/api/admin/exams", params={"course_id": course_id})
    assert r_all.status_code == 200
    assert r_all.json()["total"] == 2

    # voided=true vs voided=false vs include_voided=false
    r_voided_only = admin_client.get("/api/admin/exams", params={"voided": "true"})
    assert r_voided_only.status_code == 200
    assert [i["id"] for i in r_voided_only.json()["items"]] == [exam1_id]

    r_non_voided = admin_client.get("/api/admin/exams", params={"voided": "false"})
    assert r_non_voided.status_code == 200
    assert [i["id"] for i in r_non_voided.json()["items"]] == [exam2_id]

    r_exclude_voided = admin_client.get("/api/admin/exams", params={"include_voided": "false"})
    assert r_exclude_voided.status_code == 200
    assert [i["id"] for i in r_exclude_voided.json()["items"]] == [exam2_id]

    # passed filter
    r_passed = admin_client.get("/api/admin/exams", params={"passed": "true"})
    assert [i["id"] for i in r_passed.json()["items"]] == [exam2_id]

    r_failed = admin_client.get("/api/admin/exams", params={"passed": "false"})
    assert [i["id"] for i in r_failed.json()["items"]] == [exam1_id]

    # submit_reason filter + invalid value
    r_manual = admin_client.get("/api/admin/exams", params={"submit_reason": "manual"})
    assert r_manual.status_code == 200
    assert r_manual.json()["total"] == 2

    r_switch = admin_client.get("/api/admin/exams", params={"submit_reason": "switch"})
    assert r_switch.status_code == 200
    assert r_switch.json()["total"] == 0

    r_bad_reason = admin_client.get("/api/admin/exams", params={"submit_reason": "invalid"})
    assert r_bad_reason.status_code == 400
    assert r_bad_reason.json()["error"]["code"] == "VALIDATION_FAILED"

    # Date-only from/to filters
    r_day2 = admin_client.get("/api/admin/exams", params={"from": "2026-12-21", "to": "2026-12-21"})
    assert r_day2.status_code == 200
    assert [i["id"] for i in r_day2.json()["items"]] == [exam2_id]

    r_bad_date = admin_client.get("/api/admin/exams", params={"from": "not-a-date"})
    assert r_bad_date.status_code == 400
    assert r_bad_date.json()["error"]["code"] == "VALIDATION_FAILED"

    # q search by name, staff_no, full phone
    r_q_name = admin_client.get("/api/admin/exams", params={"q": "测试乙"})
    assert [i["id"] for i in r_q_name.json()["items"]] == [exam2_id]

    r_q_phone = admin_client.get("/api/admin/exams", params={"q": "13800000001"})
    assert [i["id"] for i in r_q_phone.json()["items"]] == [exam1_id]


# ========== 7. Void round-2 pass after round-1 fail restores round=2, best_pct=25, passed_at=None ==========


def test_void_round2_pass_restores_round2_and_previous_best_pct(demo_env) -> None:
    app, clock, _settings = demo_env
    course_id = _get_demo_course_id(app)
    coach_id = _get_coach_id(app, "测试甲")

    coach_client = TestClient(app)
    _coach_login(coach_client, phone="13800000001", name="测试甲", pin="246810")
    _complete_required_docs(coach_client, clock, course_id)

    # Attempt 1 (round 1): 1/4 correct = 25% -> fails, enters round 2 relearning.
    clock.advance(minutes=1)
    _take_exam(app, coach_client, course_id, correct_n=1, submit=True)

    # Complete round 2 relearning -> round 2 exam_ready.
    _complete_required_docs(coach_client, clock, course_id)

    # Attempt 2 (round 2): 4/4 correct = 100% -> passes.
    clock.advance(minutes=2)
    exam2_id = _take_exam(app, coach_client, course_id, all_correct=True, submit=True)

    admin_client = TestClient(app)
    _admin_login(admin_client, username="demo_admin")

    # Missing CSRF header -> 403 CSRF_REJECTED.
    r_no_csrf = admin_client.post(
        f"/api/admin/exams/{exam2_id}/void",
        json={"reason": "缺头"},
    )
    assert r_no_csrf.status_code == 403
    assert r_no_csrf.json()["error"]["code"] == "CSRF_REJECTED"

    # Void Attempt 2 -> round stays 2 (Attempt 2's round), stage=exam_ready, best_pct=25.00, passed_at=None.
    clock.advance(minutes=1)
    r_void = admin_client.post(
        f"/api/admin/exams/{exam2_id}/void",
        json={"reason": "作废第二轮及格场次"},
        headers=CSRF_HEADERS,
    )
    assert r_void.status_code == 200, r_void.text

    with _db_session(app) as db:
        cc = db.scalar(
            select(CoachCourse).where(
                CoachCourse.coach_id == coach_id,
                CoachCourse.course_id == course_id,
            )
        )
        assert cc is not None
        assert cc.round == 2
        assert cc.stage == "exam_ready"
        assert cc.best_pct == Decimal("25.00")
        assert cc.passed_at is None

