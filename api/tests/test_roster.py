"""T-06 tests: roster precheck, encrypted import batches, commit modes, and scoped coaches API."""

from __future__ import annotations

import io
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import openpyxl
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.main import create_app
from app.migrate import run_migrations
from app.models import (
    AuditLog,
    AuthSession,
    Coach,
    CoachCourse,
    Course,
    Exam,
    ImportBatch,
)
from app.seed import DEMO_ADMIN_PASSWORD, seed_demo_data
from app.services.crypto import decrypt_bytes
from app.services.roster import MAX_ROSTER_FILE_BYTES, ROSTER_SHEET_NAME
from tests.fixtures.make_roster import (
    NO_PHONE_COUNT,
    NO_TEAM_COUNT,
    ROSTER_HEADERS,
    TEST_ROW_COUNT,
    TOTAL_ROWS,
    write_roster_xlsx,
)

TEST_DB_URL = "postgresql://127.0.0.1/wanlong_test"
CSRF_HEADERS = {"X-Requested-With": "wanlong"}


class FakeClock:
    """Mutable UTC clock injected into FastAPI app.state.clock for deterministic tests."""

    def __init__(self, start: datetime | None = None) -> None:
        self.current = start or datetime(2026, 12, 20, 8, 0, 0, tzinfo=timezone.utc)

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
    """Reset wanlong_test with deterministic demo data and build a fresh FastAPI app + FakeClock."""
    settings = _test_settings()
    seed_demo_data(settings, reset=True)
    clock = FakeClock()
    test_app = create_app(settings)
    test_app.state.clock = clock.now
    yield test_app, clock, settings
    test_app.state.engine.dispose()


def _db_session(app) -> Session:
    return app.state.session_factory()


def _admin_login(client: TestClient, username: str, password: str = DEMO_ADMIN_PASSWORD):
    return client.post(
        "/api/auth/admin/login",
        json={"username": username, "password": password},
        headers=CSRF_HEADERS,
    )


def _coach_login(client: TestClient, phone: str, name: str, pin: str):
    return client.post(
        "/api/auth/coach/login",
        json={"phone": phone, "name": name, "pin": pin, "device_id": "test-dev"},
        headers=CSRF_HEADERS,
    )


def _make_xlsx_bytes(
    headers: list[Any],
    rows: list[list[Any]],
    *,
    sheet_name: str = ROSTER_SHEET_NAME,
) -> bytes:
    wb = openpyxl.Workbook()
    bio = io.BytesIO()
    try:
        ws = wb.active
        assert ws is not None
        ws.title = sheet_name
        ws.append(headers)
        for row in rows:
            ws.append(row)
        wb.save(bio)
        return bio.getvalue()
    finally:
        wb.close()
        bio.close()


def _upload_roster(client: TestClient, content: bytes, filename: str = "roster.xlsx"):
    return client.post(
        "/api/admin/imports/roster",
        files={
            "file": (
                filename,
                content,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
        headers=CSRF_HEADERS,
    )


def _seed_exam_history(db: Session, *, coach_id: int, now: datetime) -> int:
    """Create a CoachCourse and submitted Exam for a coach to verify history retention."""
    course = db.scalar(select(Course).order_by(Course.id.asc()))
    assert course is not None
    cc = CoachCourse(
        coach_id=coach_id,
        course_id=course.id,
        round=1,
        stage="exam_ready",
        passed_at=now,
        best_pct=Decimal("90.00"),
    )
    exam = Exam(
        coach_id=coach_id,
        course_id=course.id,
        round=1,
        attempt_no=1,
        pass_pct=80,
        reveal_policy="after_pass",
        total_count=10,
        started_at=now - timedelta(minutes=15),
        deadline_at=now + timedelta(minutes=15),
        submitted_at=now,
        submit_reason="manual",
        correct_count=9,
        score_pct=Decimal("90.00"),
        passed=True,
    )
    db.add_all([cc, exam])
    db.commit()
    db.refresh(exam)
    return exam.id


# ==================== 1. 422-Row Synthetic Fixture Precheck & Commit ====================


def test_synthetic_422_roster_precheck_and_commit(demo_env, tmp_path: Path) -> None:
    """Required T-06 test: 422 rows, 0 blocking, NO_PHONE=12, TEST_ROW=9, created=413."""
    test_app, _clock, settings = demo_env
    xlsx_path = write_roster_xlsx(tmp_path / "roster.xlsx")

    # Verify workbook fixture structure matches T-06 item 6
    wb = openpyxl.load_workbook(xlsx_path, read_only=True, data_only=True)
    try:
        assert wb.sheetnames == [ROSTER_SHEET_NAME]
        ws = wb[ROSTER_SHEET_NAME]
        all_rows = list(ws.iter_rows(values_only=True))
        assert len(all_rows[0]) == 18
        assert list(all_rows[0]) == list(ROSTER_HEADERS)
        data_rows = all_rows[1:]
        assert len(data_rows) == TOTAL_ROWS == 422
        empty_team_count = sum(1 for r in data_rows if not r[11])
        assert empty_team_count == NO_TEAM_COUNT == 38
    finally:
        wb.close()

    file_bytes = xlsx_path.read_bytes()

    with TestClient(test_app) as client:
        assert _admin_login(client, "demo_admin").status_code == 200

        preview_resp = _upload_roster(client, file_bytes, filename="roster.xlsx")
        assert preview_resp.status_code == 201, preview_resp.text
        body = preview_resp.json()
        batch_id = body["id"]
        report = body["report"]

        assert report["total"] == 422
        assert report["blocking"] == []
        assert report["summary"]["NO_PHONE"] == NO_PHONE_COUNT == 12
        assert report["summary"]["TEST_ROW"] == TEST_ROW_COUNT == 9
        assert report["summary"]["BOARD_UNKNOWN"] == 0
        assert report["summary"]["importable"] == 413
        # Demo data has 4 active coaches (D001..D004) and 1 disabled (D005)
        assert report["summary"]["will_disable_on_replace"] == 4
        assert report["will_disable_on_replace"] == 4
        assert sum(report["board_values"].values()) == 422

        # Report MUST NOT leak full phone numbers or ID card sentinel strings
        report_json = json.dumps(report, ensure_ascii=False)
        assert "19900000" not in report_json
        assert "SYNTH-ID-" not in report_json

        # Inspect persisted import_batches row: payload_enc encrypted, no plaintext phone or ID card
        with _db_session(test_app) as db:
            batch = db.scalar(select(ImportBatch).where(ImportBatch.id == batch_id))
            assert batch is not None
            assert batch.status == "previewed"
            assert batch.payload_enc is not None
            assert b"19900000" not in batch.payload_enc
            assert b"SYNTH-ID-" not in batch.payload_enc
            decrypted = decrypt_bytes(batch.payload_enc, settings.data_enc_key_bytes).decode("utf-8")
            assert "SYNTH-ID-" not in decrypted

        # GET /api/admin/imports/{id} returns previewed status & report
        get_resp = client.get(f"/api/admin/imports/{batch_id}")
        assert get_resp.status_code == 200
        assert get_resp.json()["status"] == "previewed"
        assert get_resp.json()["kind"] == "roster"
        assert get_resp.json()["report"]["total"] == 422

        # Commit with mode=update, include_test_rows=false
        commit_resp = client.post(
            f"/api/admin/imports/{batch_id}/commit",
            json={"mode": "update", "include_test_rows": False},
            headers=CSRF_HEADERS,
        )
        assert commit_resp.status_code == 200, commit_resp.text
        commit_data = commit_resp.json()
        assert commit_data == {"created": 413, "updated": 0, "disabled": 0, "skipped": 9}

        # Re-commit MUST return 409 INVALID_STATE
        recommit_resp = client.post(
            f"/api/admin/imports/{batch_id}/commit",
            json={"mode": "update", "include_test_rows": False},
            headers=CSRF_HEADERS,
        )
        assert recommit_resp.status_code == 409
        assert recommit_resp.json()["error"]["code"] == "INVALID_STATE"

        # Verify DB state: payload_enc cleared, 413 created + 5 demo = 418 total, audit logged cleanly
        with _db_session(test_app) as db:
            batch_after = db.scalar(select(ImportBatch).where(ImportBatch.id == batch_id))
            assert batch_after is not None
            assert batch_after.status == "committed"
            assert batch_after.payload_enc is None
            assert batch_after.committed_at is not None

            total_coaches = db.scalar(select(func.count(Coach.id)))
            assert total_coaches == 5 + 413

            no_phone_imported = db.scalar(
                select(func.count(Coach.id)).where(
                    Coach.staff_no.like("F%"),
                    Coach.phone_hmac.is_(None),
                )
            )
            assert no_phone_imported == 12

            no_team_imported = db.scalar(
                select(func.count(Coach.id)).where(
                    Coach.staff_no.like("F%"),
                    Coach.team.is_(None),
                )
            )
            assert no_team_imported == 38

            audit = db.scalar(
                select(AuditLog)
                .where(AuditLog.action == "import.commit", AuditLog.target_id == batch_id)
            )
            assert audit is not None
            assert audit.detail["created"] == 413
            assert audit.detail["mode"] == "update"
            audit_json = json.dumps(audit.detail, ensure_ascii=False)
            assert "19900000" not in audit_json
            assert "SYNTH-ID-" not in audit_json


def test_import_with_include_test_rows_true(demo_env, tmp_path: Path) -> None:
    """Checking include_test_rows=True imports the 9 test rows as well."""
    test_app, _clock, _settings = demo_env
    file_bytes = write_roster_xlsx(tmp_path / "roster.xlsx").read_bytes()

    with TestClient(test_app) as client:
        assert _admin_login(client, "demo_admin").status_code == 200
        preview = _upload_roster(client, file_bytes)
        assert preview.status_code == 201
        batch_id = preview.json()["id"]

        commit = client.post(
            f"/api/admin/imports/{batch_id}/commit",
            json={"mode": "update", "include_test_rows": True},
            headers=CSRF_HEADERS,
        )
        assert commit.status_code == 200
        assert commit.json() == {"created": 422, "updated": 0, "disabled": 0, "skipped": 0}


# ==================== 2. Duplicate Phone Blocking ====================


def test_duplicate_phone_blocks_commit_with_no_db_changes(demo_env) -> None:
    """Required T-06 test: duplicate phone -> IMPORT_BLOCKED, zero DB mutations."""
    test_app, _clock, _settings = demo_env
    headers = list(ROSTER_HEADERS)
    rows = [
        ["DUP1", "虚构一", "男", "SYNTH-ID-1", "单板", "一级", "", "", "", "", "一分校", "1队", "19988880001", "", "教练", "在岗可约", "", ""],
        ["DUP2", "虚构二", "女", "SYNTH-ID-2", "双板", "二级", "", "", "", "", "一分校", "1队", 19988880001, "", "教练", "在岗可约", "", ""],
    ]
    xlsx = _make_xlsx_bytes(headers, rows)

    with _db_session(test_app) as db:
        before_count = int(db.scalar(select(func.count(Coach.id))) or 0)

    with TestClient(test_app) as client:
        assert _admin_login(client, "demo_admin").status_code == 200
        preview = _upload_roster(client, xlsx)
        assert preview.status_code == 201
        data = preview.json()
        blocking = data["report"]["blocking"]
        assert len(blocking) == 1
        assert blocking[0]["code"] == "PHONE_DUPLICATE"
        assert blocking[0]["row"] == 3
        assert "第 2 行" in blocking[0]["message"]
        # Full phone must never appear in report
        assert "19988880001" not in json.dumps(data["report"], ensure_ascii=False)

        commit = client.post(
            f"/api/admin/imports/{data['id']}/commit",
            json={"mode": "update", "include_test_rows": False},
            headers=CSRF_HEADERS,
        )
        assert commit.status_code == 422
        assert commit.json()["error"]["code"] == "IMPORT_BLOCKED"

    with _db_session(test_app) as db:
        after_count = int(db.scalar(select(func.count(Coach.id))) or 0)
        assert after_count == before_count
        assert db.scalar(select(Coach).where(Coach.staff_no == "DUP1")) is None


# ==================== 3. Idempotent Re-import & Matching Rules ====================


def test_importing_same_file_twice_creates_zero_second_time(demo_env, tmp_path: Path) -> None:
    """Required T-06 test: importing the same file twice yields created=0 on second run."""
    test_app, _clock, _settings = demo_env
    file_bytes = write_roster_xlsx(tmp_path / "roster.xlsx").read_bytes()

    with TestClient(test_app) as client:
        assert _admin_login(client, "demo_admin").status_code == 200

        # First import
        p1 = _upload_roster(client, file_bytes)
        assert p1.status_code == 201
        c1 = client.post(
            f"/api/admin/imports/{p1.json()['id']}/commit",
            json={"mode": "update", "include_test_rows": False},
            headers=CSRF_HEADERS,
        )
        assert c1.status_code == 200
        assert c1.json()["created"] == 413

        # Second import of exact same file
        p2 = _upload_roster(client, file_bytes)
        assert p2.status_code == 201
        c2 = client.post(
            f"/api/admin/imports/{p2.json()['id']}/commit",
            json={"mode": "update", "include_test_rows": False},
            headers=CSRF_HEADERS,
        )
        assert c2.status_code == 200
        assert c2.json()["created"] == 0
        assert c2.json()["updated"] == 0
        assert c2.json()["disabled"] == 0
        assert c2.json()["skipped"] == 422


def test_matching_by_phone_then_staff_no_name_preserves_pin(demo_env) -> None:
    """R-11 matching: phone first, then staff_no+name; updates preserve PIN and history."""
    test_app, _clock, _settings = demo_env
    headers = list(ROSTER_HEADERS)
    # Row 1 matches demo coach D001 by phone 13800000001 (even if staff_no/team updated)
    # Row 2 matches demo coach D004 (no phone) by staff_no+name and supplies a phone!
    rows = [
        ["D001", "测试甲", "", "", "单双板", "高级", "", "", "", "", "一分校", "3队", "13800000001", "", "队长", "在岗可约", "", ""],
        ["D004", "测试丁", "", "", "双板", "二级", "", "", "", "", "一分校", "2队", "19977770004", "", "教练", "在岗可约", "", ""],
    ]
    xlsx = _make_xlsx_bytes(headers, rows)

    with _db_session(test_app) as db:
        c1 = db.scalar(select(Coach).where(Coach.staff_no == "D001"))
        assert c1 is not None
        orig_pin_hash = c1.pin_hash
        orig_pin_must_change = c1.pin_must_change

    with TestClient(test_app) as client:
        assert _admin_login(client, "demo_admin").status_code == 200
        preview = _upload_roster(client, xlsx)
        assert preview.status_code == 201
        # Both rows contain 「测试」 in demo names, so pass include_test_rows=True
        commit = client.post(
            f"/api/admin/imports/{preview.json()['id']}/commit",
            json={"mode": "update", "include_test_rows": True},
            headers=CSRF_HEADERS,
        )
        assert commit.status_code == 200
        assert commit.json() == {"created": 0, "updated": 2, "disabled": 0, "skipped": 0}

    with _db_session(test_app) as db:
        c1_after = db.scalar(select(Coach).where(Coach.staff_no == "D001"))
        assert c1_after is not None
        assert c1_after.team == "3队"
        assert c1_after.board == "both"
        assert c1_after.pin_hash == orig_pin_hash
        assert c1_after.pin_must_change == orig_pin_must_change

        c4_after = db.scalar(select(Coach).where(Coach.staff_no == "D004"))
        assert c4_after is not None
        assert c4_after.phone_last4 == "0004"
        assert c4_after.board == "ski"


# ==================== 4. Replace Mode: Disable Absent, Preserve History, Revoke Sessions ====================


def test_replace_mode_disables_absent_coaches_preserves_scores_and_revokes_sessions(
    demo_env,
) -> None:
    """Required T-06 test: replace mode disables absent coaches, revokes sessions, keeps exams."""
    test_app, clock, _settings = demo_env

    # Log in demo coach D001 (测试甲) and seed an Exam + CoachCourse record
    with TestClient(test_app) as coach_client:
        login = _coach_login(coach_client, "13800000001", "测试甲", "246810")
        assert login.status_code == 200
        assert coach_client.get("/api/me").status_code == 200

        with _db_session(test_app) as db:
            d001 = db.scalar(select(Coach).where(Coach.staff_no == "D001"))
            assert d001 is not None
            d001_id = d001.id
            exam_id = _seed_exam_history(db, coach_id=d001_id, now=clock.now())

        # Admin uploads a small roster containing ONLY a new fictional coach (D001..D004 absent)
        headers = list(ROSTER_HEADERS)
        rows = [
            ["N001", "虚构留存", "男", "SYNTH-ID-99", "单板", "一级", "", "", "", "", "一分校", "1队", "19966660001", "", "教练", "在岗可约", "", ""],
        ]
        xlsx = _make_xlsx_bytes(headers, rows)

        with TestClient(test_app) as admin_client:
            assert _admin_login(admin_client, "demo_admin").status_code == 200
            preview = _upload_roster(admin_client, xlsx)
            assert preview.status_code == 201
            report = preview.json()["report"]
            # D001..D004 are non-disabled; D005 is already disabled -> 4 will be disabled
            assert report["will_disable_on_replace"] == 4
            assert report["summary"]["will_disable_on_replace"] == 4

            commit = admin_client.post(
                f"/api/admin/imports/{preview.json()['id']}/commit",
                json={"mode": "replace", "include_test_rows": False},
                headers=CSRF_HEADERS,
            )
            assert commit.status_code == 200
            assert commit.json() == {"created": 1, "updated": 0, "disabled": 4, "skipped": 0}

        # Absent coach's active session is immediately revoked -> /api/me returns 401
        me_after = coach_client.get("/api/me")
        assert me_after.status_code == 401
        assert me_after.json()["error"]["code"] == "AUTH_REQUIRED"

        # Disabled coach cannot log in again
        relogin = _coach_login(coach_client, "13800000001", "测试甲", "246810")
        assert relogin.status_code == 401
        assert relogin.json()["error"]["code"] == "AUTH_FAILED"

    # Absent coach record is NOT deleted, status is disabled, exam & coach_course records intact
    with _db_session(test_app) as db:
        d001_after = db.scalar(select(Coach).where(Coach.id == d001_id))
        assert d001_after is not None
        assert d001_after.status == "disabled"

        exam_after = db.scalar(select(Exam).where(Exam.id == exam_id))
        assert exam_after is not None
        assert exam_after.passed is True
        assert exam_after.score_pct == Decimal("90.00")

        cc_after = db.scalar(select(CoachCourse).where(CoachCourse.coach_id == d001_id))
        assert cc_after is not None
        assert cc_after.best_pct == Decimal("90.00")

        revoked_sess = db.scalar(
            select(AuthSession)
            .where(AuthSession.coach_id == d001_id)
            .order_by(AuthSession.id.desc())
        )
        assert revoked_sess is not None
        assert revoked_sess.revoked_at is not None
        assert revoked_sess.revoke_reason == "disabled"


# ==================== 5. Header Normalization, Value Mapping & Error Codes ====================


def test_header_parentheses_normalization_and_board_mapping(demo_env) -> None:
    """Full-width and half-width parens treated identically; BOARD_UNKNOWN lists actual values."""
    test_app, _clock, _settings = demo_env
    headers = [
        " 编号（工号） ",
        "姓名(真实)",
        "身份证号（绝不读取）",
        "板型（单/双）",
        "计提等级(级别)",
        "分校（校区）",
        "队伍(组别)",
        "职务",
        "电话（手机）",
        "状态(在岗)",
    ]
    rows = [
        [" H01 ", " 虚构甲 ", "SYNTH-SECRET-1", " 单板 ", " 一级 ", " 一分校 ", " 1队 ", " 教练 ", " 19911110001 ", " 在岗可约 "],
        ["H02", "虚构乙", "SYNTH-SECRET-2", "双板", "二级", "一分校", "", "教练", 19911110002, "请假"],
        ["H03", "虚构丙", "SYNTH-SECRET-3", "单双修", "三级", "二分校", "2队", "教练", 19911110003.0, "停用"],
        ["H04", "虚构丁", "SYNTH-SECRET-4", "单板/双板", "一级", "二分校", "2队", "教练", "19911110004", "在岗可约"],
        ["H05", "虚构戊", "SYNTH-SECRET-5", "越野雪板", "一级", "二分校", "2队", "教练", "19911110005", "在岗可约"],
        ["H06", "虚构己", "SYNTH-SECRET-6", "单双", "一级", "二分校", "2队", "教练", "19911110006", "在岗可约"],
        ["H07", "虚构庚", "SYNTH-SECRET-7", "", "一级", "二分校", "2队", "教练", "19911110007", "在岗可约"],
    ]
    xlsx = _make_xlsx_bytes(headers, rows)

    with TestClient(test_app) as client:
        assert _admin_login(client, "demo_admin").status_code == 200
        preview = _upload_roster(client, xlsx)
        assert preview.status_code == 201, preview.text
        report = preview.json()["report"]
        assert report["total"] == 7
        assert report["blocking"] == []
        assert report["summary"]["BOARD_UNKNOWN"] == 3
        unknown_msgs = [w["message"] for w in report["warnings"] if w["code"] == "BOARD_UNKNOWN"]
        assert any("越野雪板" in m for m in unknown_msgs)
        assert any("单双" in m for m in unknown_msgs)
        assert report["board_values"]["越野雪板"] == 1
        assert report["board_values"]["单双"] == 1
        assert "SYNTH-SECRET" not in json.dumps(report, ensure_ascii=False)

        commit = client.post(
            f"/api/admin/imports/{preview.json()['id']}/commit",
            json={"mode": "update", "include_test_rows": False},
            headers=CSRF_HEADERS,
        )
        assert commit.status_code == 200
        assert commit.json()["created"] == 7

    with _db_session(test_app) as db:
        by_no = {
            c.staff_no: c
            for c in db.scalars(select(Coach).where(Coach.staff_no.like("H0%"))).all()
        }
        assert by_no["H01"].board == "snowboard"
        assert by_no["H01"].name == "虚构甲"
        assert by_no["H01"].status == "active"
        assert by_no["H02"].board == "ski"
        assert by_no["H02"].status == "leave"
        assert by_no["H02"].team is None
        assert by_no["H03"].board == "both"
        assert by_no["H03"].status == "disabled"
        assert by_no["H04"].board == "both"
        assert by_no["H05"].board is None
        assert by_no["H05"].board_raw == "越野雪板"
        assert by_no["H06"].board is None
        assert by_no["H07"].board is None


def test_blocking_errors_header_missing_phone_invalid_required_empty_status_unknown(
    demo_env,
) -> None:
    """Verify HEADER_MISSING, PHONE_INVALID, REQUIRED_EMPTY, STATUS_UNKNOWN, and bad files."""
    test_app, _clock, _settings = demo_env

    with TestClient(test_app) as client:
        assert _admin_login(client, "demo_admin").status_code == 200

        # 1. Corrupt file -> 400 VALIDATION_FAILED
        bad_file = _upload_roster(client, b"not-an-xlsx-file", filename="bad.xlsx")
        assert bad_file.status_code == 400
        assert bad_file.json()["error"]["code"] == "VALIDATION_FAILED"

        # 2. Wrong sheet name -> 400 VALIDATION_FAILED
        wrong_sheet = _make_xlsx_bytes(list(ROSTER_HEADERS), [], sheet_name="Sheet1")
        ws_resp = _upload_roster(client, wrong_sheet)
        assert ws_resp.status_code == 400
        assert ws_resp.json()["error"]["code"] == "VALIDATION_FAILED"

        # 3. File > 10 MB -> 413 FILE_TOO_LARGE
        oversized = b"x" * (MAX_ROSTER_FILE_BYTES + 1)
        big_resp = _upload_roster(client, oversized, filename="huge.xlsx")
        assert big_resp.status_code == 413
        assert big_resp.json()["error"]["code"] == "FILE_TOO_LARGE"

        # 4. HEADER_MISSING
        missing_hdr = _make_xlsx_bytes(["编号", "姓名", "板型"], [])
        mh_resp = _upload_roster(client, missing_hdr)
        assert mh_resp.status_code == 201
        mh_codes = {b["code"] for b in mh_resp.json()["report"]["blocking"]}
        assert mh_codes == {"HEADER_MISSING"}
        mh_commit = client.post(
            f"/api/admin/imports/{mh_resp.json()['id']}/commit",
            json={"mode": "update", "include_test_rows": False},
            headers=CSRF_HEADERS,
        )
        assert mh_commit.status_code == 422
        assert mh_commit.json()["error"]["code"] == "IMPORT_BLOCKED"

        # 5. PHONE_INVALID, REQUIRED_EMPTY, STATUS_UNKNOWN
        bad_rows = [
            ["E01", "", "", "", "单板", "", "", "", "", "", "", "", "1234567", "", "", "未知状态", "", ""],
            ["E02", "虚构空状态", "", "", "双板", "", "", "", "", "", "一分校", "", "29900000001", "", "", "", "", ""],
        ]
        bad_xlsx = _make_xlsx_bytes(list(ROSTER_HEADERS), bad_rows)
        br_resp = _upload_roster(client, bad_xlsx)
        assert br_resp.status_code == 201
        blocking = br_resp.json()["report"]["blocking"]
        codes = {b["code"] for b in blocking}
        assert {"REQUIRED_EMPTY", "PHONE_INVALID", "STATUS_UNKNOWN"}.issubset(codes)
        # Never expose raw invalid phone strings in report messages
        assert "1234567" not in json.dumps(blocking, ensure_ascii=False)
        assert "29900000001" not in json.dumps(blocking, ensure_ascii=False)


# ==================== 6. 24-Hour Expiration ====================


def test_import_batch_expires_after_24_hours_and_clears_payload(demo_env) -> None:
    """Preview batches older than 24h transition to expired with payload_enc=NULL and reject commit."""
    test_app, clock, _settings = demo_env
    xlsx = _make_xlsx_bytes(
        list(ROSTER_HEADERS),
        [
            ["EX1", "虚构过期", "男", "", "单板", "一级", "", "", "", "", "一分校", "1队", "19955550001", "", "教练", "在岗可约", "", ""],
        ],
    )

    with TestClient(test_app) as client:
        assert _admin_login(client, "demo_admin").status_code == 200

        # Batch A: inspect via GET after 24h -> marked expired
        p_a = _upload_roster(client, xlsx)
        assert p_a.status_code == 201
        id_a = p_a.json()["id"]

        # Batch B: commit after 24h -> rejected with 409 INVALID_STATE and marked expired
        p_b = _upload_roster(client, xlsx)
        assert p_b.status_code == 201
        id_b = p_b.json()["id"]

        clock.advance(hours=24, seconds=1)

        # Admin session has 8h inactivity TTL (R-07), so re-authenticate after 24h jump
        assert _admin_login(client, "demo_admin").status_code == 200

        get_a = client.get(f"/api/admin/imports/{id_a}")
        assert get_a.status_code == 200
        assert get_a.json()["status"] == "expired"

        commit_b = client.post(
            f"/api/admin/imports/{id_b}/commit",
            json={"mode": "update", "include_test_rows": False},
            headers=CSRF_HEADERS,
        )
        assert commit_b.status_code == 409
        assert commit_b.json()["error"]["code"] == "INVALID_STATE"

    with _db_session(test_app) as db:
        for bid in (id_a, id_b):
            b = db.scalar(select(ImportBatch).where(ImportBatch.id == bid))
            assert b is not None
            assert b.status == "expired"
            assert b.payload_enc is None


# ==================== 7. Coaches List, Filters, Scope Enforcement & Single Update ====================


def test_coaches_list_scope_enforcement_and_filters(demo_env) -> None:
    """R-08 & R-09: team_lead/branch_head cannot escape scope; phones always masked."""
    test_app, _clock, _settings = demo_env

    # Team lead (一分校 / 1队): cannot see 二分校 or 2队
    with TestClient(test_app) as tl_client:
        assert _admin_login(tl_client, "demo_team").status_code == 200

        own = tl_client.get("/api/admin/coaches")
        assert own.status_code == 200
        own_data = own.json()
        assert own_data["total"] == 3  # D001, D003, D005 in 一分校 / 1队
        assert all(item["branch"] == "一分校" and item["team"] == "1队" for item in own_data["items"])
        # Phones are strictly masked; no raw phone fields
        for item in own_data["items"]:
            assert "phone" not in item
            assert "phone_hmac" not in item
            assert "phone_enc" not in item
            assert "pin_hash" not in item
            if item["phone_masked"] is not None:
                assert "****" in item["phone_masked"]

        # Passing another branch MUST return 0 items
        other_branch = tl_client.get("/api/admin/coaches", params={"branch": "二分校"})
        assert other_branch.status_code == 200
        assert other_branch.json()["total"] == 0
        assert other_branch.json()["items"] == []

        # Out-of-scope coach detail returns 404 (not 403)
        with _db_session(test_app) as db:
            d002 = db.scalar(select(Coach).where(Coach.staff_no == "D002"))
            assert d002 is not None
            d002_id = d002.id
        assert tl_client.get(f"/api/admin/coaches/{d002_id}").status_code == 404

        # Non-admin cannot PATCH coach or upload roster
        patch_resp = tl_client.patch(
            f"/api/admin/coaches/{d002_id}",
            json={"team": "9队"},
            headers=CSRF_HEADERS,
        )
        assert patch_resp.status_code == 403
        assert patch_resp.json()["error"]["code"] == "FORBIDDEN"

        upload_resp = _upload_roster(tl_client, b"dummy")
        assert upload_resp.status_code == 403
        assert upload_resp.json()["error"]["code"] == "FORBIDDEN"

    # Branch head (一分校): sees 1队 & 2队 in 一分校, never 二分校
    with TestClient(test_app) as bh_client:
        assert _admin_login(bh_client, "demo_branch").status_code == 200
        own = bh_client.get("/api/admin/coaches")
        assert own.status_code == 200
        assert own.json()["total"] == 4
        assert bh_client.get("/api/admin/coaches", params={"branch": "二分校"}).json()["total"] == 0

    # Admin filters: login_state, board, status, q (name, staff_no, phone_last4, full phone)
    with TestClient(test_app) as admin_client:
        assert _admin_login(admin_client, "demo_admin").status_code == 200

        assert admin_client.get("/api/admin/coaches", params={"login_state": "ok"}).json()["total"] == 3
        assert admin_client.get("/api/admin/coaches", params={"login_state": "no_phone"}).json()["total"] == 1
        assert admin_client.get("/api/admin/coaches", params={"login_state": "disabled"}).json()["total"] == 1
        assert admin_client.get("/api/admin/coaches", params={"login_state": "no_pin"}).json()["total"] == 0
        assert admin_client.get("/api/admin/coaches", params={"board": "ski"}).json()["total"] == 1
        assert admin_client.get("/api/admin/coaches", params={"status": "disabled"}).json()["total"] == 1
        assert admin_client.get("/api/admin/coaches", params={"q": "测试乙"}).json()["total"] == 1
        assert admin_client.get("/api/admin/coaches", params={"q": "13800000002"}).json()["total"] == 1

        # Invalid filter value -> 400 VALIDATION_FAILED
        bad_filter = admin_client.get("/api/admin/coaches", params={"login_state": "bogus"})
        assert bad_filter.status_code == 400
        assert bad_filter.json()["error"]["code"] == "VALIDATION_FAILED"


def test_patch_coach_phone_preserves_pin_and_exams_and_disable_revokes_session(demo_env) -> None:
    """T-06 #5 & R-07/R-09: phone change keeps PIN & exams; duplicate -> 409; disable revokes session."""
    test_app, clock, _settings = demo_env

    with _db_session(test_app) as db:
        d001 = db.scalar(select(Coach).where(Coach.staff_no == "D001"))
        assert d001 is not None
        d001_id = d001.id
        orig_pin_hash = d001.pin_hash
        exam_id = _seed_exam_history(db, coach_id=d001_id, now=clock.now())

    with TestClient(test_app) as admin_client, TestClient(test_app) as coach_client:
        assert _admin_login(admin_client, "demo_admin").status_code == 200

        # Duplicate phone -> 409 DUPLICATE
        dup_resp = admin_client.patch(
            f"/api/admin/coaches/{d001_id}",
            json={"phone": "13800000002"},
            headers=CSRF_HEADERS,
        )
        assert dup_resp.status_code == 409
        assert dup_resp.json()["error"]["code"] == "DUPLICATE"

        # Invalid phone -> 400 VALIDATION_FAILED
        inv_resp = admin_client.patch(
            f"/api/admin/coaches/{d001_id}",
            json={"phone": "12345"},
            headers=CSRF_HEADERS,
        )
        assert inv_resp.status_code == 400
        assert inv_resp.json()["error"]["code"] == "VALIDATION_FAILED"

        # Valid phone + board + team update
        upd_resp = admin_client.patch(
            f"/api/admin/coaches/{d001_id}",
            json={"phone": "19912345678", "board": "both", "team": "2队"},
            headers=CSRF_HEADERS,
        )
        assert upd_resp.status_code == 200, upd_resp.text
        upd_body = upd_resp.json()
        assert upd_body["phone_masked"] == "199****5678"
        assert upd_body["board"] == "both"
        assert upd_body["team"] == "2队"
        assert "19912345678" not in json.dumps(upd_body, ensure_ascii=False)

        # Coach can log in with NEW phone and SAME original PIN (246810)
        login_new = _coach_login(coach_client, "19912345678", "测试甲", "246810")
        assert login_new.status_code == 200
        assert coach_client.get("/api/me").status_code == 200

        # Old phone fails
        with TestClient(test_app) as old_client:
            assert _coach_login(old_client, "13800000001", "测试甲", "246810").status_code == 401

        # PIN hash, exam record, and sanitized audit log verified
        with _db_session(test_app) as db:
            refreshed = db.scalar(select(Coach).where(Coach.id == d001_id))
            assert refreshed is not None
            assert refreshed.pin_hash == orig_pin_hash
            assert db.scalar(select(Exam).where(Exam.id == exam_id)) is not None

            audit = db.scalar(
                select(AuditLog)
                .where(AuditLog.action == "coach.update", AuditLog.target_id == str(d001_id))
                .order_by(AuditLog.id.desc())
            )
            assert audit is not None
            audit_json = json.dumps(audit.detail, ensure_ascii=False)
            assert "19912345678" not in audit_json
            assert "13800000001" not in audit_json
            assert audit.detail["changes"]["contact"] == {
                "before": "138****0001",
                "after": "199****5678",
            }
            assert audit.detail["phone_masked"] == "199****5678"

        # Disabling coach immediately revokes active coach session (R-07)
        dis_resp = admin_client.patch(
            f"/api/admin/coaches/{d001_id}",
            json={"status": "disabled"},
            headers=CSRF_HEADERS,
        )
        assert dis_resp.status_code == 200
        assert dis_resp.json()["status"] == "disabled"
        assert dis_resp.json()["login_state"] == "disabled"

        assert coach_client.get("/api/me").status_code == 401
