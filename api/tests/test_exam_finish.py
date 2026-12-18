"""T-16 tests: exam grading, pass thresholds, screen-switch events, relearning, reveal policy, and sweeper."""

from __future__ import annotations

import re
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.main import create_app
from app.migrate import run_migrations
from app.models import (
    AdminUser,
    Coach,
    CoachCourse,
    Course,
    CourseCategory,
    CourseTarget,
    Exam,
    ExamEvent,
    ExamItem,
    Material,
    Progress,
    Question,
    RelearnTask,
)
from app.seed import seed_demo_data
from app.services import sweeper as sweeper_mod
from app.services.exam_finish import finish_exam, finish_exam_with_status
from app.services.sweeper import (
    SWEEPER_ADVISORY_LOCK_ID,
    ExamTimeoutSweeper,
    sweep_expired_exams_once,
)

TEST_DB_URL = "postgresql://127.0.0.1/wanlong_test"
CSRF_HEADERS = {"X-Requested-With": "wanlong"}
FORBIDDEN_REVEAL_KEY_PATTERN = re.compile(r'"(answer|analysis)"')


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
    phone: str = "13800000001",
    name: str = "测试甲",
    pin: str = "246810",
    device_id: str = "dev-exam-finish",
) -> None:
    res = client.post(
        "/api/auth/coach/login",
        json={"phone": phone, "name": name, "pin": pin, "device_id": device_id},
        headers=CSRF_HEADERS,
    )
    assert res.status_code == 200, res.text


def _complete_all_required_docs(client: TestClient, clock: FakeClock, course_id: int) -> None:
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


def _create_custom_course(
    app,
    *,
    name: str,
    pass_pct: int,
    draw_count: int,
    duration_min: int = 30,
    relearn_mode: str = "linked",
    reveal_policy: str = "after_pass",
    question_specs: list[dict[str, Any]],
    now: datetime,
    category_names: tuple[str, ...] = ("教学理论", "滑行技术", "安全规范"),
) -> tuple[int, dict[str, int], dict[str, int]]:
    """Create a published all-staff course with 1 doc per category and exact active questions."""
    with _db_session(app) as db:
        admin = db.scalar(select(AdminUser).where(AdminUser.username == "demo_admin"))
        assert admin is not None

        course = Course(
            name=name,
            sort=10,
            pass_pct=pass_pct,
            draw_count=draw_count,
            duration_min=duration_min,
            relearn_mode=relearn_mode,
            reveal_policy=reveal_policy,
            published=True,
            published_at=now,
        )
        db.add(course)
        db.flush()
        db.add(CourseTarget(course_id=course.id, branch=None, team=None, board=None))

        cat_map: dict[str, int] = {}
        mat_map: dict[str, int] = {}
        for idx, cname in enumerate(category_names, start=1):
            cat = CourseCategory(course_id=course.id, name=cname, sort=idx, active=True)
            db.add(cat)
            db.flush()
            cat_map[cname] = cat.id

            mat = Material(
                course_id=course.id,
                category_id=cat.id,
                type="doc",
                title=f"{name}-{cname}资料",
                sort=idx,
                status="published",
                min_stay_sec=1,
                body_html=f"<p>{cname}内容</p>",
                published_at=now,
            )
            db.add(mat)
            db.flush()
            mat_map[cname] = mat.id

        for q_idx, spec in enumerate(question_specs, start=1):
            cname = spec.get("category", category_names[0])
            q_type = spec.get("type", "single")
            options = spec.get(
                "options",
                [
                    {"key": "A", "text": f"选项A-{q_idx}"},
                    {"key": "B", "text": f"选项B-{q_idx}"},
                    {"key": "C", "text": f"选项C-{q_idx}"},
                    {"key": "D", "text": f"选项D-{q_idx}"},
                ],
            )
            answer = spec.get("answer", ["A"])
            analysis = spec.get("analysis", f"解析-{q_idx}")
            db.add(
                Question(
                    course_id=course.id,
                    category_id=cat_map[cname],
                    version=1,
                    type=q_type,
                    stem=spec.get("stem", f"{name}题目 {q_idx}"),
                    options=options,
                    answer=answer,
                    analysis=analysis,
                    status="active",
                    reviewed_by=admin.id,
                    reviewed_at=now,
                )
            )

        db.commit()
        return course.id, cat_map, mat_map


def _answer_n_correct(
    app,
    client: TestClient,
    *,
    exam_id: int,
    correct_n: int,
) -> None:
    """Answer the first `correct_n` items correctly and the rest wrongly using DB snapshots."""
    with _db_session(app) as db:
        items = list(
            db.scalars(
                select(ExamItem)
                .where(ExamItem.exam_id == exam_id)
                .order_by(ExamItem.seq.asc())
            ).all()
        )
        plan: list[tuple[int, list[str]]] = []
        for idx, item in enumerate(items):
            ans = [str(k) for k in item.snapshot["answer"]]
            if idx < correct_n:
                chosen = ans
            else:
                if item.snapshot["type"] == "multiple":
                    # Partial choice (missing keys) -> wrong per R-39
                    chosen = [ans[0]]
                else:
                    wrong_opt = next(
                        str(o["key"])
                        for o in item.snapshot["options"]
                        if str(o["key"]) not in ans
                    )
                    chosen = [wrong_opt]
            plan.append((int(item.seq), chosen))

    for seq, chosen in plan:
        r = client.put(
            f"/api/exams/{exam_id}/items/{seq}",
            json={"chosen": chosen},
            headers=CSRF_HEADERS,
        )
        assert r.status_code == 200, r.text


# ========== Required Test 1: 80% pass line, 10 questions (8 pass, 7 fail) ==========


def test_pass_threshold_80_of_10_questions(demo_env) -> None:
    """Required test 1: 及格线 80、共 10 题：答对 8 题及格，7 题不及格 (R-40)."""
    app, clock, _settings = demo_env
    course_id, _cats, _mats = _create_custom_course(
        app,
        name="十题80及格线课",
        pass_pct=80,
        draw_count=10,
        question_specs=[{"category": "教学理论"} for _ in range(10)],
        now=clock.now(),
    )

    with TestClient(app) as client:
        _coach_login(client)
        _complete_all_required_docs(client, clock, course_id)

        # Attempt 1: 7/10 -> FAIL
        r_start1 = client.post(f"/api/courses/{course_id}/exams", headers=CSRF_HEADERS)
        assert r_start1.status_code == 201, r_start1.text
        exam1_id = r_start1.json()["id"]
        _answer_n_correct(app, client, exam_id=exam1_id, correct_n=7)

        r_sub1 = client.post(f"/api/exams/{exam1_id}/submit", headers=CSRF_HEADERS)
        assert r_sub1.status_code == 200, r_sub1.text
        d1 = r_sub1.json()
        assert d1["passed"] is False
        assert d1["correct_count"] == 7
        assert d1["total_count"] == 10
        assert d1["points"] == 14
        assert d1["full_points"] == 20
        assert d1["score_pct"] == 70.0
        assert d1["pass_pct"] == 80
        assert d1["submit_reason"] == "manual"
        assert d1["voided"] is False

        # Complete round-2 relearn materials
        _complete_all_required_docs(client, clock, course_id)

        # Attempt 2: 8/10 -> PASS (8*100 >= 80*10)
        r_start2 = client.post(f"/api/courses/{course_id}/exams", headers=CSRF_HEADERS)
        assert r_start2.status_code == 201, r_start2.text
        exam2_id = r_start2.json()["id"]
        _answer_n_correct(app, client, exam_id=exam2_id, correct_n=8)

        r_sub2 = client.post(f"/api/exams/{exam2_id}/submit", headers=CSRF_HEADERS)
        assert r_sub2.status_code == 200, r_sub2.text
        d2 = r_sub2.json()
        assert d2["passed"] is True
        assert d2["correct_count"] == 8
        assert d2["total_count"] == 10
        assert d2["points"] == 16
        assert d2["full_points"] == 20
        assert d2["score_pct"] == 80.0
        assert d2["pass_pct"] == 80
        assert d2["relearn"] == []


# ========== Required Test 2: 67% pass line, 3 questions (2/3 fails, no rounding up) ==========


def test_pass_threshold_67_of_3_questions_no_rounding(demo_env) -> None:
    """Required test 2: 及格线 67、共 3 题：答对 2 题不及格（66.67% 不四舍五入成 67）(R-40)."""
    app, clock, _settings = demo_env
    course_id, _cats, _mats = _create_custom_course(
        app,
        name="三题67及格线课",
        pass_pct=67,
        draw_count=3,
        question_specs=[{"category": "教学理论"} for _ in range(3)],
        now=clock.now(),
    )

    with TestClient(app) as client:
        _coach_login(client)
        _complete_all_required_docs(client, clock, course_id)

        r_start = client.post(f"/api/courses/{course_id}/exams", headers=CSRF_HEADERS)
        assert r_start.status_code == 201, r_start.text
        exam_id = r_start.json()["id"]
        _answer_n_correct(app, client, exam_id=exam_id, correct_n=2)

        r_sub = client.post(f"/api/exams/{exam_id}/submit", headers=CSRF_HEADERS)
        assert r_sub.status_code == 200, r_sub.text
        data = r_sub.json()
        # 2 * 100 = 200 < 67 * 3 = 201 -> MUST FAIL
        assert data["passed"] is False
        assert data["correct_count"] == 2
        assert data["total_count"] == 3
        assert data["score_pct"] == 66.67
        assert data["pass_pct"] == 67


# ========== Required Test 3: Multiple-choice partial/extra/unanswered all wrong ==========


def test_multiple_choice_partial_extra_unanswered_wrong(demo_env) -> None:
    """Required test 3: 多选漏选判错（以及错选/多选/未答判错，全对才对）(R-39)."""
    app, clock, _settings = demo_env
    course_id, _cats, _mats = _create_custom_course(
        app,
        name="多选题判分课",
        pass_pct=50,
        draw_count=4,
        reveal_policy="on_fail",
        question_specs=[
            {"type": "multiple", "stem": "多选1-漏选", "answer": ["A", "C"]},
            {"type": "multiple", "stem": "多选2-多选错项", "answer": ["A", "C"]},
            {"type": "multiple", "stem": "多选3-未答", "answer": ["A", "C"]},
            {"type": "multiple", "stem": "多选4-全对", "answer": ["A", "C"]},
        ],
        now=clock.now(),
    )

    with TestClient(app) as client:
        _coach_login(client)
        _complete_all_required_docs(client, clock, course_id)

        r_start = client.post(f"/api/courses/{course_id}/exams", headers=CSRF_HEADERS)
        assert r_start.status_code == 201, r_start.text
        exam = r_start.json()
        exam_id = exam["id"]

        by_stem = {item["stem"]: item["seq"] for item in exam["items"]}

        # 1) Partial choice ["A"] instead of ["A", "C"] -> wrong
        assert (
            client.put(
                f"/api/exams/{exam_id}/items/{by_stem['多选1-漏选']}",
                json={"chosen": ["A"]},
                headers=CSRF_HEADERS,
            ).status_code
            == 200
        )
        # 2) Extra choice ["A", "B", "C"] -> wrong
        assert (
            client.put(
                f"/api/exams/{exam_id}/items/{by_stem['多选2-多选错项']}",
                json={"chosen": ["A", "B", "C"]},
                headers=CSRF_HEADERS,
            ).status_code
            == 200
        )
        # 3) Unanswered -> wrong (do not call PUT)
        # 4) Exact match ["C", "A"] (unsorted input normalized to ["A", "C"]) -> right
        assert (
            client.put(
                f"/api/exams/{exam_id}/items/{by_stem['多选4-全对']}",
                json={"chosen": ["C", "A"]},
                headers=CSRF_HEADERS,
            ).status_code
            == 200
        )

        r_sub = client.post(f"/api/exams/{exam_id}/submit", headers=CSRF_HEADERS)
        assert r_sub.status_code == 200, r_sub.text
        result = r_sub.json()
        assert result["correct_count"] == 1
        assert result["points"] == 2
        assert result["full_points"] == 8
        assert result["passed"] is False

        items_by_stem = {item["stem"]: item for item in result["items"]}
        assert items_by_stem["多选1-漏选"]["correct"] is False
        assert items_by_stem["多选1-漏选"]["chosen"] == ["A"]
        assert items_by_stem["多选2-多选错项"]["correct"] is False
        assert items_by_stem["多选2-多选错项"]["chosen"] == ["A", "B", "C"]
        assert items_by_stem["多选3-未答"]["correct"] is False
        assert items_by_stem["多选3-未答"]["chosen"] == []
        assert items_by_stem["多选4-全对"]["correct"] is True
        assert items_by_stem["多选4-全对"]["chosen"] == ["A", "C"]


# ========== Required Test 4: 4.9s not counted, 5.1s counted, 3 leaves auto-submit ==========


def test_screen_switch_4_9s_not_counted_5_1s_counted_and_3_auto_submit(demo_env) -> None:
    """Required test 4: 4.9 秒不计、5.1 秒计 1 次；满 3 次以 switch 自动收卷 (R-36, R-37)."""
    app, clock, _settings = demo_env
    course_id, _cats, _mats = _create_custom_course(
        app,
        name="切屏测试课",
        pass_pct=80,
        draw_count=2,
        question_specs=[{"category": "教学理论"}, {"category": "滑行技术"}],
        now=clock.now(),
    )

    with TestClient(app) as client:
        _coach_login(client)
        _complete_all_required_docs(client, clock, course_id)

        r_start = client.post(f"/api/courses/{course_id}/exams", headers=CSRF_HEADERS)
        assert r_start.status_code == 201, r_start.text
        exam_id = r_start.json()["id"]

        # Orphan return without leave -> ignored
        r_orphan = client.post(
            f"/api/exams/{exam_id}/events",
            json={"type": "return"},
            headers=CSRF_HEADERS,
        )
        assert r_orphan.status_code == 200
        assert r_orphan.json() == {"leave_count": 0, "closed": False}

        # 4.9s away -> NOT counted (4900 ms <= 5000 ms)
        assert (
            client.post(
                f"/api/exams/{exam_id}/events",
                json={"type": "leave"},
                headers=CSRF_HEADERS,
            ).json()
            == {"leave_count": 0, "closed": False}
        )
        clock.advance(seconds=4.9)
        r_ret_short = client.post(
            f"/api/exams/{exam_id}/events",
            json={"type": "return"},
            headers=CSRF_HEADERS,
        )
        assert r_ret_short.status_code == 200
        assert r_ret_short.json() == {"leave_count": 0, "closed": False}

        # Exactly 5.0s away -> NOT counted ("超过 5 秒" means strictly > 5000 ms)
        client.post(f"/api/exams/{exam_id}/events", json={"type": "leave"}, headers=CSRF_HEADERS)
        clock.advance(seconds=5.0)
        r_ret_exact = client.post(
            f"/api/exams/{exam_id}/events",
            json={"type": "return"},
            headers=CSRF_HEADERS,
        )
        assert r_ret_exact.json() == {"leave_count": 0, "closed": False}

        # 5.1s away -> COUNTED (leave_count=1)
        client.post(f"/api/exams/{exam_id}/events", json={"type": "leave"}, headers=CSRF_HEADERS)
        clock.advance(seconds=5.1)
        r_ret1 = client.post(
            f"/api/exams/{exam_id}/events",
            json={"type": "return"},
            headers=CSRF_HEADERS,
        )
        assert r_ret1.json() == {"leave_count": 1, "closed": False}

        # Consecutive leaves keep only the first (3s + 3s = 6s > 5s -> COUNTED, leave_count=2)
        client.post(f"/api/exams/{exam_id}/events", json={"type": "leave"}, headers=CSRF_HEADERS)
        clock.advance(seconds=3.0)
        # Second duplicate leave should be ignored (keeps timestamp of first leave)
        client.post(f"/api/exams/{exam_id}/events", json={"type": "leave"}, headers=CSRF_HEADERS)
        # Reconnect in between does not break leave->return pairing
        client.post(f"/api/exams/{exam_id}/events", json={"type": "reconnect"}, headers=CSRF_HEADERS)
        clock.advance(seconds=3.0)
        r_ret2 = client.post(
            f"/api/exams/{exam_id}/events",
            json={"type": "return"},
            headers=CSRF_HEADERS,
        )
        assert r_ret2.json() == {"leave_count": 2, "closed": False}

        # 3rd counted leave -> auto-submit with reason='switch'
        client.post(f"/api/exams/{exam_id}/events", json={"type": "leave"}, headers=CSRF_HEADERS)
        clock.advance(seconds=5.1)
        r_ret3 = client.post(
            f"/api/exams/{exam_id}/events",
            json={"type": "return"},
            headers=CSRF_HEADERS,
        )
        assert r_ret3.status_code == 200
        assert r_ret3.json() == {"leave_count": 3, "closed": True}

        # Further event on closed exam -> 409 EXAM_CLOSED
        r_after = client.post(
            f"/api/exams/{exam_id}/events",
            json={"type": "leave"},
            headers=CSRF_HEADERS,
        )
        assert r_after.status_code == 409
        assert r_after.json()["error"]["code"] == "EXAM_CLOSED"

        # Result reflects submit_reason='switch' and leave_count=3
        r_res = client.get(f"/api/exams/{exam_id}/result")
        assert r_res.status_code == 200
        assert r_res.json()["submit_reason"] == "switch"
        assert r_res.json()["leave_count"] == 3

    with _db_session(app) as db:
        returns = list(
            db.scalars(
                select(ExamEvent)
                .where(ExamEvent.exam_id == exam_id, ExamEvent.type == "return")
                .order_by(ExamEvent.id.asc())
            ).all()
        )
        assert [(e.duration_ms, e.counted) for e in returns] == [
            (4900, False),
            (5000, False),
            (5100, True),
            (6000, True),
            (5100, True),
        ]


# ========== Required Test 5: Concurrent manual submit vs timeout sweeper grades once ==========


def test_concurrent_manual_submit_and_timeout_sweeper_grade_once(demo_env) -> None:
    """Required test 5: 手动交卷与到时扫描并发，只判一次 (states.md §2 幂等 + 锁序)."""
    app, clock, _settings = demo_env
    course_id, _cats, _mats = _create_custom_course(
        app,
        name="并发交卷测试课",
        pass_pct=80,
        draw_count=4,
        duration_min=10,
        question_specs=[{"category": "教学理论"} for _ in range(4)],
        now=clock.now(),
    )

    with TestClient(app) as setup_client:
        _coach_login(setup_client)
        _complete_all_required_docs(setup_client, clock, course_id)
        r_start = setup_client.post(f"/api/courses/{course_id}/exams", headers=CSRF_HEADERS)
        assert r_start.status_code == 201, r_start.text
        exam_id = r_start.json()["id"]
        _answer_n_correct(app, setup_client, exam_id=exam_id, correct_n=1)
        cookies = dict(setup_client.cookies)

    # Advance clock past deadline so both manual submit and timeout sweeper target the same exam
    clock.advance(minutes=11)
    barrier = threading.Barrier(2)

    def _manual_submit() -> tuple[int, dict[str, Any]]:
        with TestClient(app) as worker_client:
            worker_client.cookies.update(cookies)
            barrier.wait(timeout=5)
            resp = worker_client.post(f"/api/exams/{exam_id}/submit", headers=CSRF_HEADERS)
            return resp.status_code, resp.json()

    def _run_sweeper() -> int:
        barrier.wait(timeout=5)
        return sweep_expired_exams_once(app.state.session_factory, now_fn=clock.now)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_manual = pool.submit(_manual_submit)
        f_sweep = pool.submit(_run_sweeper)
        (status_code, body), swept_count = f_manual.result(), f_sweep.result()

    assert status_code == 200, body
    assert body["passed"] is False
    assert body["correct_count"] == 1
    assert body["submit_reason"] == "timeout"
    assert swept_count in (0, 1)

    with _db_session(app) as db:
        exam = db.scalar(select(Exam).where(Exam.id == exam_id))
        assert exam is not None
        assert exam.submitted_at == exam.deadline_at
        assert exam.submit_reason == "timeout"

        cc = db.scalar(
            select(CoachCourse).where(
                CoachCourse.coach_id == exam.coach_id,
                CoachCourse.course_id == course_id,
            )
        )
        assert cc is not None
        # Round incremented strictly once (1 -> 2), NEVER 3!
        assert cc.round == 2
        assert cc.stage == "relearning"

        tasks = list(db.scalars(select(RelearnTask).where(RelearnTask.exam_id == exam_id)).all())
        assert len(tasks) == 1
        assert all(t.round == 2 for t in tasks)


# ========== Required Test 6: Fail after already passed -> no relearn, best_pct preserved ==========


def test_fail_after_passed_no_relearn_and_best_pct_preserved(demo_env) -> None:
    """Required test 6: 过关后再考不及格：不重学、最高分不降 (R-43)."""
    app, clock, _settings = demo_env
    course_id, _cats, _mats = _create_custom_course(
        app,
        name="过关重考测试课",
        pass_pct=80,
        draw_count=4,
        question_specs=[{"category": "教学理论"} for _ in range(4)],
        now=clock.now(),
    )

    with TestClient(app) as client:
        _coach_login(client)
        _complete_all_required_docs(client, clock, course_id)

        # Attempt 1: 4/4 = 100% -> PASS
        r1 = client.post(f"/api/courses/{course_id}/exams", headers=CSRF_HEADERS)
        assert r1.status_code == 201
        exam1_id = r1.json()["id"]
        _answer_n_correct(app, client, exam_id=exam1_id, correct_n=4)
        clock.advance(minutes=1)
        s1 = client.post(f"/api/exams/{exam1_id}/submit", headers=CSRF_HEADERS)
        assert s1.status_code == 200
        assert s1.json()["passed"] is True
        assert s1.json()["score_pct"] == 100.0

        with _db_session(app) as db:
            coach = db.scalar(select(Coach).where(Coach.name == "测试甲"))
            assert coach is not None
            cc_after_pass = db.scalar(
                select(CoachCourse).where(
                    CoachCourse.coach_id == coach.id,
                    CoachCourse.course_id == course_id,
                )
            )
            assert cc_after_pass is not None
            first_passed_at = cc_after_pass.passed_at
            assert first_passed_at is not None
            assert cc_after_pass.best_pct == Decimal("100.00")
            assert cc_after_pass.stage == "exam_ready"
            assert cc_after_pass.round == 1

        # Attempt 2: 1/4 = 25% -> FAIL, but coach already passed
        clock.advance(minutes=5)
        r2 = client.post(f"/api/courses/{course_id}/exams", headers=CSRF_HEADERS)
        assert r2.status_code == 201
        exam2_id = r2.json()["id"]
        _answer_n_correct(app, client, exam_id=exam2_id, correct_n=1)
        s2 = client.post(f"/api/exams/{exam2_id}/submit", headers=CSRF_HEADERS)
        assert s2.status_code == 200
        assert s2.json()["passed"] is False
        assert s2.json()["score_pct"] == 25.0
        assert s2.json()["relearn"] == []

        with _db_session(app) as db:
            cc_after_fail = db.scalar(
                select(CoachCourse).where(
                    CoachCourse.coach_id == coach.id,
                    CoachCourse.course_id == course_id,
                )
            )
            assert cc_after_fail is not None
            assert cc_after_fail.stage == "exam_ready"
            assert cc_after_fail.round == 1
            assert cc_after_fail.passed_at == first_passed_at
            assert cc_after_fail.best_pct == Decimal("100.00")

            relearn_rows = list(
                db.scalars(select(RelearnTask).where(RelearnTask.exam_id == exam2_id)).all()
            )
            assert relearn_rows == []

        # Coach can immediately start Attempt 3 without relearning
        r3 = client.post(f"/api/courses/{course_id}/exams", headers=CSRF_HEADERS)
        assert r3.status_code == 201


# ========== Required Test 7: Moving material category after submit keeps frozen relearn_tasks ==========


def test_moving_material_category_after_submit_keeps_frozen_relearn_tasks(demo_env) -> None:
    """Required test 7: 交卷后把资料改到别的类别，重学清单不变 (R-41, R-42)."""
    app, clock, _settings = demo_env
    course_id, cats, mats = _create_custom_course(
        app,
        name="重学固化测试课",
        pass_pct=80,
        draw_count=2,
        relearn_mode="linked",
        question_specs=[
            {"category": "教学理论", "stem": "理论题1"},
            {"category": "滑行技术", "stem": "滑行题1"},
        ],
        now=clock.now(),
    )

    with TestClient(app) as client:
        _coach_login(client)
        _complete_all_required_docs(client, clock, course_id)

        r_start = client.post(f"/api/courses/{course_id}/exams", headers=CSRF_HEADERS)
        assert r_start.status_code == 201
        exam = r_start.json()
        exam_id = exam["id"]

        # Answer 滑行题1 correctly, leave 理论题1 wrong -> relearn must freeze ONLY 教学理论 material
        by_stem = {item["stem"]: item["seq"] for item in exam["items"]}
        with _db_session(app) as db:
            ski_item = db.scalar(
                select(ExamItem).where(
                    ExamItem.exam_id == exam_id, ExamItem.seq == by_stem["滑行题1"]
                )
            )
            assert ski_item is not None
            ski_ans = list(ski_item.snapshot["answer"])

        assert (
            client.put(
                f"/api/exams/{exam_id}/items/{by_stem['滑行题1']}",
                json={"chosen": ski_ans},
                headers=CSRF_HEADERS,
            ).status_code
            == 200
        )

        r_sub = client.post(f"/api/exams/{exam_id}/submit", headers=CSRF_HEADERS)
        assert r_sub.status_code == 200
        d_sub = r_sub.json()
        assert d_sub["passed"] is False
        assert [item["material_id"] for item in d_sub["relearn"]] == [mats["教学理论"]]

        # Move 教学理论 material -> 安全规范, and move 安全规范 material -> 教学理论
        with _db_session(app) as db:
            m_theory = db.scalar(select(Material).where(Material.id == mats["教学理论"]))
            m_safety = db.scalar(select(Material).where(Material.id == mats["安全规范"]))
            assert m_theory is not None and m_safety is not None
            m_theory.category_id = cats["安全规范"]
            m_safety.category_id = cats["教学理论"]
            db.commit()

        # Re-fetching result MUST still return the exact same frozen material_id!
        r_res = client.get(f"/api/exams/{exam_id}/result")
        assert r_res.status_code == 200
        assert [item["material_id"] for item in r_res.json()["relearn"]] == [mats["教学理论"]]

        # Course detail also still requires ONLY the frozen material_id in round 2
        r_course = client.get(f"/api/courses/{course_id}")
        assert r_course.status_code == 200
        required_ids = [m["id"] for m in r_course.json()["materials"] if m["required"]]
        assert required_ids == [mats["教学理论"]]


# ========== Required Test 8: All 4 combinations of reveal_policy x passed ==========


@pytest.mark.parametrize(
    ("reveal_policy", "should_pass", "expect_revealed"),
    [
        ("after_pass", True, True),
        ("after_pass", False, False),
        ("on_fail", False, True),
        ("on_fail", True, False),
    ],
)
def test_reveal_policy_all_four_combinations(
    demo_env,
    reveal_policy: str,
    should_pass: bool,
    expect_revealed: bool,
) -> None:
    """Required test 8: 两种公布策略 × 及格与否，共 4 种组合的响应字段 (R-44, D-04)."""
    app, clock, _settings = demo_env
    course_id, _cats, _mats = _create_custom_course(
        app,
        name=f"策略课-{reveal_policy}-{should_pass}",
        pass_pct=80,
        draw_count=2,
        reveal_policy=reveal_policy,
        question_specs=[
            {"category": "教学理论", "stem": "有解析题", "analysis": "这是解析"},
            {"category": "教学理论", "stem": "无解析题", "analysis": None},
        ],
        now=clock.now(),
    )

    with TestClient(app) as client:
        _coach_login(client)
        _complete_all_required_docs(client, clock, course_id)

        r_start = client.post(f"/api/courses/{course_id}/exams", headers=CSRF_HEADERS)
        assert r_start.status_code == 201
        exam_id = r_start.json()["id"]
        _answer_n_correct(app, client, exam_id=exam_id, correct_n=2 if should_pass else 0)

        for resp in (
            client.post(f"/api/exams/{exam_id}/submit", headers=CSRF_HEADERS),
            client.get(f"/api/exams/{exam_id}/result"),
        ):
            assert resp.status_code == 200, resp.text
            data = resp.json()
            assert data["passed"] is should_pass
            assert data["answers_revealed"] is expect_revealed

            if expect_revealed:
                for item in data["items"]:
                    assert set(item.keys()) == {
                        "seq",
                        "stem",
                        "type",
                        "options",
                        "chosen",
                        "correct",
                        "answer",
                        "analysis",
                    }
                    assert isinstance(item["answer"], list) and len(item["answer"]) >= 1
                by_stem = {item["stem"]: item for item in data["items"]}
                assert by_stem["有解析题"]["analysis"] == "这是解析"
                assert by_stem["无解析题"]["analysis"] is None
            else:
                # Keys 'answer' and 'analysis' MUST be completely absent (not null!)
                assert FORBIDDEN_REVEAL_KEY_PATTERN.search(resp.text) is None
                for item in data["items"]:
                    assert "answer" not in item
                    assert "analysis" not in item
                    assert set(item.keys()) == {
                        "seq",
                        "stem",
                        "type",
                        "options",
                        "chosen",
                        "correct",
                    }


# ========== Additional Edge-Case Tests ==========


def test_relearn_full_mode_and_linked_empty_fallback_and_round_progress_reset(demo_env) -> None:
    """R-41 full mode + linked empty fallback + states.md §2 step 5 stale progress reset."""
    app, clock, _settings = demo_env

    # 1) Full mode relearns all published materials even if only 1 category was wrong
    full_cid, _fcats, fmats = _create_custom_course(
        app,
        name="整门重学课",
        pass_pct=80,
        draw_count=1,
        relearn_mode="full",
        question_specs=[{"category": "教学理论"}],
        now=clock.now(),
    )

    with TestClient(app) as client:
        _coach_login(client)
        _complete_all_required_docs(client, clock, full_cid)

        # Simulate stale round-2 progress left behind by a previously voided attempt (states.md §2 #5)
        with _db_session(app) as db:
            coach = db.scalar(select(Coach).where(Coach.name == "测试甲"))
            assert coach is not None
            db.add(
                Progress(
                    coach_id=coach.id,
                    material_id=fmats["教学理论"],
                    round=2,
                    max_pos_sec=Decimal("100"),
                    last_pos_sec=Decimal("100"),
                    opened_at=clock.now() - timedelta(hours=1),
                    completed_at=clock.now() - timedelta(minutes=50),
                )
            )
            db.commit()

        r_start = client.post(f"/api/courses/{full_cid}/exams", headers=CSRF_HEADERS)
        assert r_start.status_code == 201
        exam_id = r_start.json()["id"]

        r_sub = client.post(f"/api/exams/{exam_id}/submit", headers=CSRF_HEADERS)
        assert r_sub.status_code == 200
        d = r_sub.json()
        assert set(item["material_id"] for item in d["relearn"]) == set(fmats.values())
        # Pre-existing round-2 progress MUST have been reset to incomplete!
        assert all(item["completed"] is False for item in d["relearn"])

    # 2) Linked mode fallback: if wrong category has no published material, fall back to all published
    fb_cid, fbcats, fbmats = _create_custom_course(
        app,
        name="联动空兜底课",
        pass_pct=80,
        draw_count=1,
        relearn_mode="linked",
        question_specs=[{"category": "教学理论"}],
        now=clock.now(),
    )
    with TestClient(app) as client:
        _coach_login(client)
        _complete_all_required_docs(client, clock, fb_cid)
        r_start = client.post(f"/api/courses/{fb_cid}/exams", headers=CSRF_HEADERS)
        assert r_start.status_code == 201
        fb_exam_id = r_start.json()["id"]

        # Archive the only material in 教学理论 while exam is open
        with _db_session(app) as db:
            m = db.scalar(select(Material).where(Material.id == fbmats["教学理论"]))
            assert m is not None
            m.status = "archived"
            db.commit()

        r_sub = client.post(f"/api/exams/{fb_exam_id}/submit", headers=CSRF_HEADERS)
        assert r_sub.status_code == 200
        relearn_ids = {item["material_id"] for item in r_sub.json()["relearn"]}
        assert relearn_ids == {fbmats["滑行技术"], fbmats["安全规范"]}


def test_result_active_409_on_access_timeout_sweep_and_course_exam_history(demo_env) -> None:
    """api.md §4: active result -> 409 INVALID_STATE; expired GET/result/history sweeps to timeout."""
    app, clock, _settings = demo_env
    course_id, _cats, _mats = _create_custom_course(
        app,
        name="历史与到时测试课",
        pass_pct=50,
        draw_count=2,
        duration_min=15,
        question_specs=[{"category": "教学理论"}, {"category": "滑行技术"}],
        now=clock.now(),
    )

    with TestClient(app) as client_a, TestClient(app) as client_b:
        _coach_login(client_a, phone="13800000001", name="测试甲", pin="246810", device_id="dev-a")
        _complete_all_required_docs(client_a, clock, course_id)

        r_start = client_a.post(f"/api/courses/{course_id}/exams", headers=CSRF_HEADERS)
        assert r_start.status_code == 201
        exam_id = r_start.json()["id"]
        deadline_at_str = r_start.json()["deadline_at"]

        # Active exam result -> 409 INVALID_STATE
        r_active_res = client_a.get(f"/api/exams/{exam_id}/result")
        assert r_active_res.status_code == 409
        assert r_active_res.json()["error"]["code"] == "INVALID_STATE"

        # History excludes active exam
        r_hist0 = client_a.get(f"/api/courses/{course_id}/exams")
        assert r_hist0.status_code == 200
        assert r_hist0.json() == {"items": []}

        # Coach B cannot access Coach A's exam result/submit/events -> 404
        _coach_login(client_b, phone="13800000002", name="测试乙", pin="246810", device_id="dev-b")
        assert client_b.get(f"/api/exams/{exam_id}/result").status_code == 404
        assert client_b.post(f"/api/exams/{exam_id}/submit", headers=CSRF_HEADERS).status_code == 404
        assert (
            client_b.post(
                f"/api/exams/{exam_id}/events",
                json={"type": "leave"},
                headers=CSRF_HEADERS,
            ).status_code
            == 404
        )

        # Advance past deadline -> GET /result sweeps automatically with submitted_at = deadline_at
        _answer_n_correct(app, client_a, exam_id=exam_id, correct_n=2)
        clock.advance(minutes=16)

        r_res = client_a.get(f"/api/exams/{exam_id}/result")
        assert r_res.status_code == 200, r_res.text
        d = r_res.json()
        assert d["submit_reason"] == "timeout"
        assert d["submitted_at"] == deadline_at_str
        assert d["passed"] is True

        # History now includes the swept exam with exact api.md §4 fields
        r_hist1 = client_a.get(f"/api/courses/{course_id}/exams")
        assert r_hist1.status_code == 200
        assert r_hist1.json() == {
            "items": [
                {
                    "id": exam_id,
                    "attempt_no": 1,
                    "submitted_at": deadline_at_str,
                    "score_pct": 100.0,
                    "passed": True,
                    "submit_reason": "timeout",
                    "voided": False,
                }
            ]
        }


def test_sweeper_advisory_lock_and_per_exam_failure_isolation(demo_env, monkeypatch) -> None:
    """T-16 #5: pg_try_advisory_lock prevents concurrent sweeps; one failing exam doesn't block others."""
    app, clock, _settings = demo_env
    course_id, _cats, _mats = _create_custom_course(
        app,
        name="扫描隔离测试课",
        pass_pct=80,
        draw_count=2,
        duration_min=10,
        question_specs=[{"category": "教学理论"}, {"category": "滑行技术"}],
        now=clock.now(),
    )

    with TestClient(app) as client_a, TestClient(app) as client_b:
        _coach_login(client_a, phone="13800000001", name="测试甲", pin="246810", device_id="sw-a")
        _complete_all_required_docs(client_a, clock, course_id)
        e1_id = client_a.post(f"/api/courses/{course_id}/exams", headers=CSRF_HEADERS).json()["id"]

        _coach_login(client_b, phone="13800000002", name="测试乙", pin="246810", device_id="sw-b")
        _complete_all_required_docs(client_b, clock, course_id)
        e2_id = client_b.post(f"/api/courses/{course_id}/exams", headers=CSRF_HEADERS).json()["id"]

    clock.advance(minutes=11)

    # 1) Advisory lock held by another connection -> sweeper skips cleanly (returns 0)
    with app.state.engine.connect() as blocker:
        got_lock = bool(blocker.scalar(select(func.pg_try_advisory_lock(SWEEPER_ADVISORY_LOCK_ID))))
        assert got_lock is True
        try:
            swept_while_locked = sweep_expired_exams_once(
                app.state.session_factory,
                now_fn=clock.now,
            )
            assert swept_while_locked == 0
        finally:
            unlocked = bool(blocker.scalar(select(func.pg_advisory_unlock(SWEEPER_ADVISORY_LOCK_ID))))
            blocker.commit()
            assert unlocked is True

    # 2) Failure on e1 MUST NOT block sweeping e2
    def _flaky_finish(db, *, exam_id: int, reason, now):
        if exam_id == e1_id:
            raise RuntimeError("simulated single-exam failure")
        return finish_exam_with_status(db, exam_id=exam_id, reason=reason, now=now)

    monkeypatch.setattr(sweeper_mod, "finish_exam_with_status", _flaky_finish)
    swept = sweep_expired_exams_once(app.state.session_factory, now_fn=clock.now)
    assert swept == 1

    with _db_session(app) as db:
        e1 = db.scalar(select(Exam).where(Exam.id == e1_id))
        e2 = db.scalar(select(Exam).where(Exam.id == e2_id))
        assert e1 is not None and e1.submitted_at is None
        assert e2 is not None and e2.submit_reason == "timeout"

    # 3) Restore real finish_exam_with_status and verify background thread sweeps remaining e1
    monkeypatch.setattr(sweeper_mod, "finish_exam_with_status", finish_exam_with_status)
    bg_sweeper = ExamTimeoutSweeper(
        app.state.session_factory,
        interval_sec=0.05,
        now_fn=clock.now,
    )
    bg_sweeper.start()
    try:
        deadline_wait = datetime.now(timezone.utc) + timedelta(seconds=3)
        while datetime.now(timezone.utc) < deadline_wait:
            with _db_session(app) as db:
                e1_check = db.scalar(select(Exam).where(Exam.id == e1_id))
                if e1_check is not None and e1_check.submitted_at is not None:
                    break
            threading.Event().wait(0.05)
    finally:
        bg_sweeper.stop()

    with _db_session(app) as db:
        e1_final = db.scalar(select(Exam).where(Exam.id == e1_id))
        assert e1_final is not None
        assert e1_final.submit_reason == "timeout"
        assert e1_final.submitted_at == e1_final.deadline_at


def _count_sweeper_advisory_locks(app) -> int:
    with app.state.engine.connect() as conn:
        count = conn.scalar(
            text(
                "SELECT count(*) FROM pg_locks "
                "WHERE locktype = 'advisory' "
                "  AND objsubid = 1 "
                "  AND ((classid::bigint << 32) | (objid::bigint & 4294967295)) = :lock_id"
            ),
            {"lock_id": SWEEPER_ADVISORY_LOCK_ID},
        )
        conn.rollback()
        return int(count or 0)


def test_sweeper_advisory_lock_does_not_leak_under_concurrent_pooled_sessions(
    demo_env,
    monkeypatch,
) -> None:
    """Regression test: advisory lock stays pinned to lock_conn and leaves 0 locks in pg_locks."""
    app, clock, _settings = demo_env
    course_id, _cats, _mats = _create_custom_course(
        app,
        name="咨询锁防泄漏回归课",
        pass_pct=80,
        draw_count=2,
        duration_min=10,
        question_specs=[{"category": "教学理论"}, {"category": "滑行技术"}],
        now=clock.now(),
    )

    with TestClient(app) as client:
        _coach_login(client, phone="13800000001", name="测试甲", pin="246810", device_id="lock-reg")
        _complete_all_required_docs(client, clock, course_id)
        exam_id = client.post(f"/api/courses/{course_id}/exams", headers=CSRF_HEADERS).json()["id"]

    clock.advance(minutes=11)

    held_sessions: list[Session] = []
    observed_mid_sweep: dict[str, int] = {}

    def _finish_with_concurrent_checkout(db, *, exam_id: int, reason, now):
        # Simulate concurrent pooled traffic checking out connections while sweeper is mid-loop.
        concurrent_s = app.state.session_factory()
        concurrent_s.execute(text("SELECT 1"))
        held_sessions.append(concurrent_s)

        observed_mid_sweep["locks_during_sweep"] = _count_sweeper_advisory_locks(app)
        observed_mid_sweep["second_worker_swept"] = sweep_expired_exams_once(
            app.state.session_factory,
            now_fn=clock.now,
        )
        return finish_exam_with_status(db, exam_id=exam_id, reason=reason, now=now)

    monkeypatch.setattr(sweeper_mod, "finish_exam_with_status", _finish_with_concurrent_checkout)
    try:
        swept = sweep_expired_exams_once(app.state.session_factory, now_fn=clock.now)
        assert swept == 1
        assert observed_mid_sweep == {
            "locks_during_sweep": 1,
            "second_worker_swept": 0,
        }
        # Even while the concurrent pooled session is still checked out, zero advisory locks remain!
        assert _count_sweeper_advisory_locks(app) == 0
    finally:
        for s in held_sessions:
            s.rollback()
            s.close()

    assert _count_sweeper_advisory_locks(app) == 0

    with _db_session(app) as db:
        exam = db.scalar(select(Exam).where(Exam.id == exam_id))
        assert exam is not None
        assert exam.submit_reason == "timeout"
