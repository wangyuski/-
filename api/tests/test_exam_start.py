"""T-15 tests: exam start, snapshotting, anti-leakage (R-33), answer saving, and concurrency."""

from __future__ import annotations

import re
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.main import create_app
from app.migrate import run_migrations
from app.models import (
    AdminUser,
    AppSetting,
    Coach,
    CoachCourse,
    Course,
    CourseCategory,
    CourseTarget,
    Exam,
    ExamItem,
    Material,
    Question,
)
from app.seed import seed_demo_data

TEST_DB_URL = "postgresql://127.0.0.1/wanlong_test"
CSRF_HEADERS = {"X-Requested-With": "wanlong"}
FORBIDDEN_KEY_PATTERN = re.compile(r'"(answer|analysis|correct)"')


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


@pytest.fixture()
def real_clock_env(migrated_test_db: str):
    """App without FakeClock so DB func.now() deadline guard is exercised end-to-end."""
    settings = _test_settings()
    seed_demo_data(settings, reset=True)
    test_app = create_app(settings)
    yield test_app, settings
    test_app.state.engine.dispose()


def _db_session(app) -> Session:
    return app.state.session_factory()


def _coach_login(
    client: TestClient,
    phone: str = "13800000001",
    name: str = "测试甲",
    pin: str = "246810",
    device_id: str = "dev-exam-start",
) -> None:
    res = client.post(
        "/api/auth/coach/login",
        json={"phone": phone, "name": name, "pin": pin, "device_id": device_id},
        headers=CSRF_HEADERS,
    )
    assert res.status_code == 200, res.text


def _get_demo_course_info(app) -> tuple[int, dict[str, int], list[int]]:
    with _db_session(app) as db:
        course = db.scalar(select(Course).where(Course.name == "演示课"))
        assert course is not None
        cats = db.scalars(
            select(CourseCategory).where(CourseCategory.course_id == course.id)
        ).all()
        mats = db.scalars(
            select(Material.id)
            .where(Material.course_id == course.id, Material.status == "published")
            .order_by(Material.sort.asc(), Material.id.asc())
        ).all()
        return course.id, {c.name: c.id for c in cats}, list(mats)


def _complete_all_docs(client: TestClient, clock: FakeClock, course_id: int) -> None:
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


def _create_second_published_course(
    app,
    *,
    name: str = "第二门课",
    pass_pct: int | None = 80,
    draw_count: int = 2,
    duration_min: int = 20,
    now: datetime,
) -> tuple[int, int]:
    """Create a second published all-staff course with 1 doc and 3 active questions."""
    with _db_session(app) as db:
        admin = db.scalar(select(AdminUser).where(AdminUser.username == "demo_admin"))
        assert admin is not None
        course = Course(
            name=name,
            sort=2,
            pass_pct=pass_pct,
            draw_count=draw_count,
            duration_min=duration_min,
            relearn_mode="linked",
            reveal_policy="after_pass",
            published=True,
            published_at=now,
        )
        db.add(course)
        db.flush()
        db.add(CourseTarget(course_id=course.id, branch=None, team=None, board=None))
        cat = CourseCategory(course_id=course.id, name="教学理论", sort=1, active=True)
        db.add(cat)
        db.flush()
        mat = Material(
            course_id=course.id,
            category_id=cat.id,
            type="doc",
            title="第二门课资料",
            sort=1,
            status="published",
            min_stay_sec=1,
            body_html="<p>第二门课内容</p>",
            published_at=now,
        )
        db.add(mat)
        for idx in range(1, 4):
            db.add(
                Question(
                    course_id=course.id,
                    category_id=cat.id,
                    version=1,
                    type="single",
                    stem=f"第二门课题干 {idx}",
                    options=[
                        {"key": "A", "text": f"选项A-{idx}"},
                        {"key": "B", "text": f"选项B-{idx}"},
                        {"key": "C", "text": f"选项C-{idx}"},
                    ],
                    answer=["A"],
                    analysis=f"解析 {idx}",
                    status="active",
                    reviewed_by=admin.id,
                    reviewed_at=now,
                )
            )
        db.commit()
        return course.id, mat.id


# ========== Required T-15 Tests (4) ==========


def test_concurrent_double_start_creates_only_one_exam(demo_env) -> None:
    """Required test 1: 并发两次开考只产生一场."""
    app, clock, _settings = demo_env
    course_id, _cats, _mats = _get_demo_course_info(app)

    with TestClient(app) as setup_client:
        _coach_login(setup_client)
        _complete_all_docs(setup_client, clock, course_id)
        cookies = dict(setup_client.cookies)

    barrier = threading.Barrier(2)

    def _fire_start() -> tuple[int, dict[str, Any]]:
        with TestClient(app) as worker_client:
            worker_client.cookies.update(cookies)
            barrier.wait(timeout=5)
            resp = worker_client.post(f"/api/courses/{course_id}/exams", headers=CSRF_HEADERS)
            return resp.status_code, resp.json()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_fire_start)
        f2 = pool.submit(_fire_start)
        (code1, body1), (code2, body2) = f1.result(), f2.result()

    assert sorted([code1, code2]) == [200, 201], f"Unexpected status codes: {(code1, body1)}, {(code2, body2)}"
    assert body1["id"] == body2["id"]
    assert body1["items"] == body2["items"]
    assert len(body1["items"]) == 4

    with _db_session(app) as db:
        exams = list(db.scalars(select(Exam).where(Exam.course_id == course_id)).all())
        assert len(exams) == 1
        assert exams[0].id == body1["id"]
        cc = db.scalar(
            select(CoachCourse).where(
                CoachCourse.coach_id == exams[0].coach_id,
                CoachCourse.course_id == course_id,
            )
        )
        assert cc is not None
        assert cc.stage == "in_exam"


def test_active_exam_responses_never_leak_answer_analysis_or_correct(demo_env) -> None:
    """Required test 2: 响应 JSON 全文不含 answer、analysis、correct 键 (R-33)."""
    app, clock, _settings = demo_env
    course_id, _cats, _mats = _get_demo_course_info(app)

    with TestClient(app) as client:
        _coach_login(client)
        _complete_all_docs(client, clock, course_id)

        r_start = client.post(f"/api/courses/{course_id}/exams", headers=CSRF_HEADERS)
        assert r_start.status_code == 201, r_start.text
        assert FORBIDDEN_KEY_PATTERN.search(r_start.text) is None
        for header_name, header_val in r_start.headers.items():
            assert not re.search(r"\b(answer|analysis|correct)\b", f"{header_name}:{header_val}", re.I)

        exam_id = r_start.json()["id"]

        # Repeat start (200)
        r_repeat = client.post(f"/api/courses/{course_id}/exams", headers=CSRF_HEADERS)
        assert r_repeat.status_code == 200, r_repeat.text
        assert FORBIDDEN_KEY_PATTERN.search(r_repeat.text) is None
        assert r_repeat.json()["id"] == exam_id

        # GET active exam
        r_get = client.get(f"/api/exams/{exam_id}")
        assert r_get.status_code == 200, r_get.text
        assert FORBIDDEN_KEY_PATTERN.search(r_get.text) is None

        # Verify exact whitelist top-level and item-level keys
        data = r_get.json()
        assert set(data.keys()) == {
            "id",
            "course_id",
            "course_name",
            "attempt_no",
            "server_now",
            "deadline_at",
            "leave_count",
            "items",
        }
        for item in data["items"]:
            assert set(item.keys()) == {"seq", "type", "stem", "options", "chosen"}
            for opt in item["options"]:
                assert set(opt.keys()) == {"key", "text"}

        # PUT save answer
        first_opt_key = data["items"][0]["options"][0]["key"]
        r_put = client.put(
            f"/api/exams/{exam_id}/items/1",
            json={"chosen": [first_opt_key]},
            headers=CSRF_HEADERS,
        )
        assert r_put.status_code == 200, r_put.text
        assert FORBIDDEN_KEY_PATTERN.search(r_put.text) is None
        assert r_put.json() == {"saved": True, "answered_count": 1}


def test_save_after_deadline_returns_exam_closed(demo_env) -> None:
    """Required test 3a: 到时后保存返回 EXAM_CLOSED (FakeClock)."""
    app, clock, _settings = demo_env
    course_id, _cats, _mats = _get_demo_course_info(app)

    with TestClient(app) as client:
        _coach_login(client)
        _complete_all_docs(client, clock, course_id)

        r_start = client.post(f"/api/courses/{course_id}/exams", headers=CSRF_HEADERS)
        assert r_start.status_code == 201, r_start.text
        exam_id = r_start.json()["id"]

        # Before deadline: save succeeds
        r_ok = client.put(
            f"/api/exams/{exam_id}/items/1",
            json={"chosen": ["A"]},
            headers=CSRF_HEADERS,
        )
        assert r_ok.status_code == 200, r_ok.text

        # Exactly at deadline (30 min): closed (R-35: now >= deadline_at)
        clock.advance(minutes=30)
        r_late = client.put(
            f"/api/exams/{exam_id}/items/2",
            json={"chosen": ["A"]},
            headers=CSRF_HEADERS,
        )
        assert r_late.status_code == 409, r_late.text
        assert r_late.json()["error"]["code"] == "EXAM_CLOSED"

        # GET active exam after deadline also returns EXAM_CLOSED
        r_get_late = client.get(f"/api/exams/{exam_id}")
        assert r_get_late.status_code == 409, r_get_late.text
        assert r_get_late.json()["error"]["code"] == "EXAM_CLOSED"

    with _db_session(app) as db:
        item2 = db.scalar(
            select(ExamItem).where(ExamItem.exam_id == exam_id, ExamItem.seq == 2)
        )
        assert item2 is not None
        assert item2.chosen is None


def test_save_after_deadline_real_db_clock_returns_exam_closed(real_clock_env) -> None:
    """Required test 3b: 到时后保存返回 EXAM_CLOSED (real PostgreSQL func.now() guard)."""
    real_app, _real_settings = real_clock_env
    real_course_id, _rcats, _rmats = _get_demo_course_info(real_app)

    with _db_session(real_app) as db:
        coach = db.scalar(select(Coach).where(Coach.name == "测试甲"))
        assert coach is not None
        db.add(
            CoachCourse(
                coach_id=coach.id,
                course_id=real_course_id,
                round=1,
                stage="exam_ready",
                passed_at=datetime.now(timezone.utc),
            )
        )
        db.commit()

    with TestClient(real_app) as client:
        _coach_login(client)
        r_start = client.post(f"/api/courses/{real_course_id}/exams", headers=CSRF_HEADERS)
        assert r_start.status_code == 201, r_start.text
        real_exam_id = r_start.json()["id"]

        with _db_session(real_app) as db:
            db.execute(
                text(
                    "UPDATE exams "
                    "SET started_at = now() - interval '31 min', "
                    "    deadline_at = now() - interval '1 min' "
                    "WHERE id = :eid"
                ),
                {"eid": real_exam_id},
            )
            db.commit()

        r_expired = client.put(
            f"/api/exams/{real_exam_id}/items/1",
            json={"chosen": ["A"]},
            headers=CSRF_HEADERS,
        )
        assert r_expired.status_code == 409, r_expired.text
        assert r_expired.json()["error"]["code"] == "EXAM_CLOSED"


def test_editing_original_question_does_not_alter_active_exam_snapshot(demo_env) -> None:
    """Required test 4: 开考后修改原题，试卷内容不变 (R-29, R-32)."""
    app, clock, _settings = demo_env
    course_id, _cats, _mats = _get_demo_course_info(app)

    with TestClient(app) as client:
        _coach_login(client)
        _complete_all_docs(client, clock, course_id)

        r_start = client.post(f"/api/courses/{course_id}/exams", headers=CSRF_HEADERS)
        assert r_start.status_code == 201, r_start.text
        exam_data = r_start.json()
        exam_id = exam_data["id"]
        original_first_item = exam_data["items"][0]

        with _db_session(app) as db:
            ei = db.scalar(
                select(ExamItem).where(ExamItem.exam_id == exam_id, ExamItem.seq == 1)
            )
            assert ei is not None
            original_snapshot = dict(ei.snapshot)
            q = db.scalar(select(Question).where(Question.id == ei.question_id))
            assert q is not None
            # Mutate the original question heavily
            q.stem = "修改后的新题干内容"
            q.options = [
                {"key": "A", "text": "全新选项A"},
                {"key": "B", "text": "全新选项B"},
            ]
            q.answer = ["A", "B"] if q.type == "multiple" else ["B"]
            q.analysis = "全新解析"
            q.version += 1
            q.status = "pending_review"
            db.commit()

        r_after = client.get(f"/api/exams/{exam_id}")
        assert r_after.status_code == 200, r_after.text
        fetched_first_item = r_after.json()["items"][0]
        assert fetched_first_item == original_first_item
        assert fetched_first_item["stem"] != "修改后的新题干内容"

        with _db_session(app) as db:
            ei_after = db.scalar(
                select(ExamItem).where(ExamItem.exam_id == exam_id, ExamItem.seq == 1)
            )
            assert ei_after is not None
            assert ei_after.snapshot == original_snapshot


# ========== Additional Rule & Edge-Case Tests ==========


def test_r24_incomplete_and_new_material_reverts_exam_ready_to_learning(demo_env) -> None:
    """R-24: learning returns 409 MATERIALS_INCOMPLETE; new material in round 1 reverts exam_ready -> learning."""
    app, clock, _settings = demo_env
    course_id, cats, mats = _get_demo_course_info(app)

    with TestClient(app) as client:
        _coach_login(client)

        # Before finishing materials -> 409 MATERIALS_INCOMPLETE with details.material_ids
        r_early = client.post(f"/api/courses/{course_id}/exams", headers=CSRF_HEADERS)
        assert r_early.status_code == 409, r_early.text
        err = r_early.json()["error"]
        assert err["code"] == "MATERIALS_INCOMPLETE"
        assert set(err["details"]["material_ids"]) == set(mats)

        # Finish existing docs -> stage becomes exam_ready
        _complete_all_docs(client, clock, course_id)

        # Admin publishes a new material before coach starts exam
        with _db_session(app) as db:
            new_mat = Material(
                course_id=course_id,
                category_id=cats["安全规范"],
                type="doc",
                title="新增安全补充材料",
                sort=99,
                status="published",
                min_stay_sec=1,
                body_html="<p>新增补充内容</p>",
                published_at=clock.now(),
            )
            db.add(new_mat)
            db.commit()
            db.refresh(new_mat)
            new_mat_id = new_mat.id

        # Start exam -> reverts stage from exam_ready -> learning (persisted!) and returns 409
        r_reverted = client.post(f"/api/courses/{course_id}/exams", headers=CSRF_HEADERS)
        assert r_reverted.status_code == 409, r_reverted.text
        err2 = r_reverted.json()["error"]
        assert err2["code"] == "MATERIALS_INCOMPLETE"
        assert err2["details"]["material_ids"] == [new_mat_id]

        with _db_session(app) as db:
            coach = db.scalar(select(Coach).where(Coach.name == "测试甲"))
            assert coach is not None
            cc = db.scalar(
                select(CoachCourse).where(
                    CoachCourse.coach_id == coach.id,
                    CoachCourse.course_id == course_id,
                )
            )
            assert cc is not None
            assert cc.stage == "learning"

        # Finish the new material -> now exam starts cleanly
        _complete_all_docs(client, clock, course_id)
        r_ok = client.post(f"/api/courses/{course_id}/exams", headers=CSRF_HEADERS)
        assert r_ok.status_code == 201, r_ok.text


def test_cross_course_open_exam_returns_invalid_state_with_open_exam_id(demo_env) -> None:
    """R-30 / api.md §4: open exam in another course returns 409 INVALID_STATE with details.open_exam_id."""
    app, clock, _settings = demo_env
    course1_id, _cats, _mats = _get_demo_course_info(app)
    course2_id, _mat2_id = _create_second_published_course(app, now=clock.now())

    with TestClient(app) as client:
        _coach_login(client)
        _complete_all_docs(client, clock, course1_id)
        _complete_all_docs(client, clock, course2_id)

        r1 = client.post(f"/api/courses/{course1_id}/exams", headers=CSRF_HEADERS)
        assert r1.status_code == 201, r1.text
        exam1_id = r1.json()["id"]

        # /api/me reflects open_exam_id
        r_me = client.get("/api/me")
        assert r_me.status_code == 200
        assert r_me.json()["open_exam_id"] == exam1_id

        # Starting course 2 while course 1 exam is open -> 409 INVALID_STATE + details.open_exam_id
        r2 = client.post(f"/api/courses/{course2_id}/exams", headers=CSRF_HEADERS)
        assert r2.status_code == 409, r2.text
        err = r2.json()["error"]
        assert err["code"] == "INVALID_STATE"
        assert err["details"]["open_exam_id"] == exam1_id


def test_concurrent_cross_course_start_allows_only_one_open_exam(demo_env) -> None:
    """R-30 race: concurrent start on two different courses allows only 1 open exam."""
    app, clock, _settings = demo_env
    course1_id, _cats, _mats = _get_demo_course_info(app)
    course2_id, _mat2_id = _create_second_published_course(app, now=clock.now())

    with TestClient(app) as setup_client:
        _coach_login(setup_client)
        _complete_all_docs(setup_client, clock, course1_id)
        _complete_all_docs(setup_client, clock, course2_id)
        cookies = dict(setup_client.cookies)

    barrier = threading.Barrier(2)

    def _start(cid: int) -> tuple[int, dict[str, Any]]:
        with TestClient(app) as worker:
            worker.cookies.update(cookies)
            barrier.wait(timeout=5)
            resp = worker.post(f"/api/courses/{cid}/exams", headers=CSRF_HEADERS)
            return resp.status_code, resp.json()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_start, course1_id)
        f2 = pool.submit(_start, course2_id)
        res1, res2 = f1.result(), f2.result()

    statuses = sorted([res1[0], res2[0]])
    assert statuses == [201, 409], f"Unexpected results: {res1}, {res2}"
    winner = res1[1] if res1[0] == 201 else res2[1]
    loser = res2[1] if res1[0] == 201 else res1[1]
    assert loser["error"]["code"] == "INVALID_STATE"
    assert loser["error"]["details"]["open_exam_id"] == winner["id"]


def test_snapshot_schema_judge_order_and_option_shuffling(demo_env) -> None:
    """R-25, R-32, T-15 #2-#3: exact snapshot keys, judge never shuffled, non-judge shuffled."""
    app, clock, _settings = demo_env
    course_id, _cats, _mats = _get_demo_course_info(app)

    # Set draw_count=8 so every exam draws all 8 demo questions (including the judge question)
    with _db_session(app) as db:
        course = db.scalar(select(Course).where(Course.id == course_id))
        assert course is not None
        course.draw_count = 8
        db.commit()

    single_option_orders: set[tuple[str, ...]] = set()
    judge_orders: set[tuple[tuple[str, str], ...]] = set()

    with TestClient(app) as client:
        _coach_login(client)
        _complete_all_docs(client, clock, course_id)

        for attempt in range(12):
            r = client.post(f"/api/courses/{course_id}/exams", headers=CSRF_HEADERS)
            assert r.status_code == 201, r.text
            exam_id = r.json()["id"]

            with _db_session(app) as db:
                items = list(
                    db.scalars(
                        select(ExamItem).where(ExamItem.exam_id == exam_id).order_by(ExamItem.seq.asc())
                    ).all()
                )
                assert len(items) == 8
                q_ids = [item.question_id for item in items]
                assert len(set(q_ids)) == 8  # unique without replacement

                for item in items:
                    snap = item.snapshot
                    assert set(snap.keys()) == {"type", "stem", "options", "answer", "analysis"}
                    assert isinstance(snap["answer"], list)
                    assert snap["answer"] == sorted(snap["answer"])
                    opt_keys = {o["key"] for o in snap["options"]}
                    assert set(snap["answer"]).issubset(opt_keys)

                    if snap["type"] == "judge":
                        judge_orders.add(tuple((o["key"], o["text"]) for o in snap["options"]))
                    elif snap["type"] == "single" and len(snap["options"]) == 4:
                        single_option_orders.add(tuple(o["key"] for o in snap["options"]))

                # Mark exam submitted & restore stage to exam_ready for next draw trial
                exam = db.scalar(select(Exam).where(Exam.id == exam_id))
                assert exam is not None
                exam.submitted_at = clock.now()
                exam.submit_reason = "manual"
                exam.correct_count = 8
                exam.score_pct = 100
                exam.passed = True
                cc = db.scalar(
                    select(CoachCourse).where(
                        CoachCourse.coach_id == exam.coach_id,
                        CoachCourse.course_id == course_id,
                    )
                )
                assert cc is not None
                cc.stage = "exam_ready"
                cc.passed_at = clock.now()
                db.commit()

    # Judge options MUST always stay fixed: A=对, B=错
    assert judge_orders == {(("A", "对"), ("B", "错"))}
    # Single-choice 4-option questions across 12*6=72 snapshots MUST show multiple distinct orders
    assert len(single_option_orders) > 1


def test_save_validation_dedup_sort_clear_and_cross_coach_isolation(demo_env) -> None:
    """R-34, api.md §4: validation, dedup+sort, clear with [], recovery on GET, and 404 for other coach."""
    app, clock, _settings = demo_env
    course_id, _cats, _mats = _get_demo_course_info(app)

    # Set draw_count=8 so both multiple and single/judge are guaranteed to be in the exam
    with _db_session(app) as db:
        course = db.scalar(select(Course).where(Course.id == course_id))
        assert course is not None
        course.draw_count = 8
        db.commit()

    with TestClient(app) as client_a, TestClient(app) as client_b:
        _coach_login(client_a, phone="13800000001", name="测试甲", pin="246810", device_id="dev-a")
        _complete_all_docs(client_a, clock, course_id)

        r_start = client_a.post(f"/api/courses/{course_id}/exams", headers=CSRF_HEADERS)
        assert r_start.status_code == 201, r_start.text
        exam = r_start.json()
        exam_id = exam["id"]

        single_item = next(i for i in exam["items"] if i["type"] == "single")
        judge_item = next(i for i in exam["items"] if i["type"] == "judge")
        multi_item = next(i for i in exam["items"] if i["type"] == "multiple")

        # Invalid option key -> 400 VALIDATION_FAILED
        r_bad_key = client_a.put(
            f"/api/exams/{exam_id}/items/{single_item['seq']}",
            json={"chosen": ["Z"]},
            headers=CSRF_HEADERS,
        )
        assert r_bad_key.status_code == 400
        assert r_bad_key.json()["error"]["code"] == "VALIDATION_FAILED"

        # Single question with 2 options -> 400 VALIDATION_FAILED
        r_single_two = client_a.put(
            f"/api/exams/{exam_id}/items/{single_item['seq']}",
            json={"chosen": ["A", "B"]},
            headers=CSRF_HEADERS,
        )
        assert r_single_two.status_code == 400
        assert r_single_two.json()["error"]["code"] == "VALIDATION_FAILED"

        # Judge question with 2 options -> 400 VALIDATION_FAILED
        r_judge_two = client_a.put(
            f"/api/exams/{exam_id}/items/{judge_item['seq']}",
            json={"chosen": ["A", "B"]},
            headers=CSRF_HEADERS,
        )
        assert r_judge_two.status_code == 400
        assert r_judge_two.json()["error"]["code"] == "VALIDATION_FAILED"

        # Non-string element -> 400 VALIDATION_FAILED
        r_non_str = client_a.put(
            f"/api/exams/{exam_id}/items/{single_item['seq']}",
            json={"chosen": [1]},
            headers=CSRF_HEADERS,
        )
        assert r_non_str.status_code == 400
        assert r_non_str.json()["error"]["code"] == "VALIDATION_FAILED"

        # Multiple question: unsorted with duplicates -> deduped & sorted ascending
        r_multi = client_a.put(
            f"/api/exams/{exam_id}/items/{multi_item['seq']}",
            json={"chosen": ["C", "A", "C"]},
            headers=CSRF_HEADERS,
        )
        assert r_multi.status_code == 200, r_multi.text
        assert r_multi.json() == {"saved": True, "answered_count": 1}

        # Single question with duplicate same key -> deduped to ["B"]
        r_single = client_a.put(
            f"/api/exams/{exam_id}/items/{single_item['seq']}",
            json={"chosen": ["B", "B"]},
            headers=CSRF_HEADERS,
        )
        assert r_single.status_code == 200, r_single.text
        assert r_single.json() == {"saved": True, "answered_count": 2}

        # GET recovers saved answers sorted
        r_get = client_a.get(f"/api/exams/{exam_id}")
        assert r_get.status_code == 200
        by_seq = {i["seq"]: i for i in r_get.json()["items"]}
        assert by_seq[multi_item["seq"]]["chosen"] == ["A", "C"]
        assert by_seq[single_item["seq"]]["chosen"] == ["B"]
        assert by_seq[judge_item["seq"]]["chosen"] == []

        # Clear answer with empty list [] -> DB stores NULL, answered_count decreases
        r_clear = client_a.put(
            f"/api/exams/{exam_id}/items/{single_item['seq']}",
            json={"chosen": []},
            headers=CSRF_HEADERS,
        )
        assert r_clear.status_code == 200
        assert r_clear.json() == {"saved": True, "answered_count": 1}

        with _db_session(app) as db:
            db_item = db.scalar(
                select(ExamItem).where(
                    ExamItem.exam_id == exam_id,
                    ExamItem.seq == single_item["seq"],
                )
            )
            assert db_item is not None
            assert db_item.chosen is None
            assert db_item.answered_at is None

        # Out-of-range seq -> 404 NOT_FOUND
        r_bad_seq = client_a.put(
            f"/api/exams/{exam_id}/items/99",
            json={"chosen": ["A"]},
            headers=CSRF_HEADERS,
        )
        assert r_bad_seq.status_code == 404
        assert r_bad_seq.json()["error"]["code"] == "NOT_FOUND"

        # Coach B cannot view or modify Coach A's exam -> 404 NOT_FOUND
        _coach_login(client_b, phone="13800000002", name="测试乙", pin="246810", device_id="dev-b")
        assert client_b.get(f"/api/exams/{exam_id}").status_code == 404
        assert (
            client_b.put(
                f"/api/exams/{exam_id}/items/1",
                json={"chosen": ["A"]},
                headers=CSRF_HEADERS,
            ).status_code
            == 404
        )


def test_effective_pass_pct_fallback_and_unpublish_isolation(demo_env) -> None:
    """R-40: NULL course.pass_pct uses app_settings.default_pass_pct; unpublish preserves open exam."""
    app, clock, _settings = demo_env

    with _db_session(app) as db:
        setting = db.scalar(select(AppSetting).where(AppSetting.id.is_(True)))
        assert setting is not None
        setting.default_pass_pct = 75
        db.commit()

    course_id, _mat_id = _create_second_published_course(
        app,
        name="使用全局及格线课程",
        pass_pct=None,
        draw_count=2,
        duration_min=15,
        now=clock.now(),
    )

    with TestClient(app) as client:
        _coach_login(client)
        _complete_all_docs(client, clock, course_id)

        r_start = client.post(f"/api/courses/{course_id}/exams", headers=CSRF_HEADERS)
        assert r_start.status_code == 201, r_start.text
        exam_id = r_start.json()["id"]

        with _db_session(app) as db:
            exam = db.scalar(select(Exam).where(Exam.id == exam_id))
            assert exam is not None
            assert exam.pass_pct == 75
            # Unpublish course while exam is in progress
            course = db.scalar(select(Course).where(Course.id == course_id))
            assert course is not None
            course.published = False
            db.commit()

        # In-progress exam can still be fetched, answered, and resumed via POST (api.md §5)
        r_resume = client.post(f"/api/courses/{course_id}/exams", headers=CSRF_HEADERS)
        assert r_resume.status_code == 200
        assert r_resume.json()["id"] == exam_id
        r_get = client.get(f"/api/exams/{exam_id}")
        assert r_get.status_code == 200
        assert r_get.json()["id"] == exam_id


def test_non_required_course_and_pin_must_change_blocked(demo_env) -> None:
    """R-12: non-required course -> 404; R-02: pin_must_change=True -> 403 PIN_CHANGE_REQUIRED."""
    app, clock, _settings = demo_env
    course_id, _cats, _mats = _get_demo_course_info(app)

    # Create a ski-only published course (测试甲 is snowboard -> not required)
    with _db_session(app) as db:
        admin = db.scalar(select(AdminUser).where(AdminUser.username == "demo_admin"))
        assert admin is not None
        ski_course = Course(
            name="双板专项课",
            sort=5,
            pass_pct=80,
            draw_count=1,
            duration_min=15,
            published=True,
            published_at=clock.now(),
        )
        db.add(ski_course)
        db.flush()
        db.add(CourseTarget(course_id=ski_course.id, branch=None, team=None, board="ski"))
        cat = CourseCategory(course_id=ski_course.id, name="滑行技术", sort=1, active=True)
        db.add(cat)
        db.flush()
        db.add(
            Material(
                course_id=ski_course.id,
                category_id=cat.id,
                type="doc",
                title="双板资料",
                sort=1,
                status="published",
                min_stay_sec=1,
                body_html="<p>双板</p>",
                published_at=clock.now(),
            )
        )
        db.add(
            Question(
                course_id=ski_course.id,
                category_id=cat.id,
                version=1,
                type="judge",
                stem="双板判断题",
                options=[{"key": "A", "text": "对"}, {"key": "B", "text": "错"}],
                answer=["A"],
                status="active",
                reviewed_by=admin.id,
                reviewed_at=clock.now(),
            )
        )
        db.commit()
        ski_course_id = ski_course.id

    with TestClient(app) as client:
        _coach_login(client, phone="13800000001", name="测试甲", pin="246810")
        r_ski = client.post(f"/api/courses/{ski_course_id}/exams", headers=CSRF_HEADERS)
        assert r_ski.status_code == 404
        assert r_ski.json()["error"]["code"] == "NOT_FOUND"

    # 测试丙 has pin_must_change=True -> 403 PIN_CHANGE_REQUIRED
    with TestClient(app) as client_c:
        _coach_login(client_c, phone="13800000003", name="测试丙", pin="135790")
        r_blocked = client_c.post(f"/api/courses/{course_id}/exams", headers=CSRF_HEADERS)
        assert r_blocked.status_code == 403
        assert r_blocked.json()["error"]["code"] == "PIN_CHANGE_REQUIRED"
