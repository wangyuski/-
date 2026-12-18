"""T-13 tests: question bank Excel template, precheck/import, cross-course conflict, review, edit, and R-45."""

from __future__ import annotations

import io
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any

import openpyxl
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.main import create_app
from app.migrate import run_migrations
from app.models import AuditLog, Course, CourseCategory, ImportBatch, Question
from app.seed import DEMO_ADMIN_PASSWORD, seed_demo_data
from app.services.crypto import decrypt_bytes
from app.services.questions import (
    JUDGE_FIXED_OPTIONS,
    MAX_QUESTIONS_FILE_BYTES,
    QUESTIONS_SHEET_NAME,
    TEMPLATE_HEADERS,
    answer_option_texts,
    normalize_stem,
)

TEST_DB_URL = "postgresql://127.0.0.1/wanlong_test"
CSRF_HEADERS = {"X-Requested-With": "wanlong"}


class FakeClock:
    """Mutable UTC clock injected into FastAPI app.state.clock for deterministic tests."""

    def __init__(self, start: datetime | None = None) -> None:
        self.current = start or datetime(2026, 12, 20, 9, 0, 0, tzinfo=timezone.utc)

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


def _admin_login(client: TestClient, username: str = "demo_admin", password: str = DEMO_ADMIN_PASSWORD):
    resp = client.post(
        "/api/auth/admin/login",
        json={"username": username, "password": password},
        headers=CSRF_HEADERS,
    )
    assert resp.status_code == 200, resp.text
    return resp


def _make_questions_xlsx(
    rows: list[list[Any]],
    *,
    headers: list[Any] | None = None,
    sheet_name: str = QUESTIONS_SHEET_NAME,
) -> bytes:
    wb = openpyxl.Workbook()
    bio = io.BytesIO()
    try:
        ws = wb.active
        assert ws is not None
        ws.title = sheet_name
        ws.append(list(TEMPLATE_HEADERS) if headers is None else headers)
        for r in rows:
            ws.append(r)
        wb.save(bio)
        return bio.getvalue()
    finally:
        wb.close()
        bio.close()


def _upload_questions(
    client: TestClient,
    content: bytes,
    filename: str = "questions.xlsx",
):
    return client.post(
        "/api/admin/imports/questions",
        files={
            "file": (
                filename,
                content,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
        headers=CSRF_HEADERS,
    )


def _commit_batch(client: TestClient, batch_id: str, body: dict[str, Any] | None = None):
    return client.post(
        f"/api/admin/imports/{batch_id}/commit",
        json={} if body is None else body,
        headers=CSRF_HEADERS,
    )


def _create_second_course(client: TestClient, name: str = "双板进阶课") -> dict[str, Any]:
    resp = client.post(
        "/api/admin/courses",
        json={"name": name, "sort": 2},
        headers=CSRF_HEADERS,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


# ==================== 1. RBAC & Template Download ====================


def test_rbac_admin_only_and_template_download(demo_env):
    app, _, _ = demo_env

    # Unauthenticated -> 401
    with TestClient(app) as client:
        assert client.get("/api/admin/templates/questions.xlsx").status_code == 401
        assert client.get("/api/admin/questions").status_code == 401

    # branch_head & team_lead -> 403 FORBIDDEN (R-08 / api.md §5-6)
    for non_admin in ("demo_branch", "demo_team"):
        with TestClient(app) as client:
            _admin_login(client, non_admin)
            assert client.get("/api/admin/templates/questions.xlsx").status_code == 403
            assert client.get("/api/admin/questions").status_code == 403
            resp_up = _upload_questions(client, _make_questions_xlsx([]))
            assert resp_up.status_code == 403
            resp_app = client.post(
                "/api/admin/questions/approve",
                json={"ids": [1]},
                headers=CSRF_HEADERS,
            )
            assert resp_app.status_code == 403

    # Admin downloads template -> valid .xlsx with headers, DataValidation, and 1 example row
    with TestClient(app) as client:
        _admin_login(client, "demo_admin")
        resp = client.get("/api/admin/templates/questions.xlsx")
        assert resp.status_code == 200
        assert resp.content[:2] == b"PK"
        assert "no-store" in resp.headers.get("cache-control", "")

        bio = io.BytesIO(resp.content)
        wb = openpyxl.load_workbook(bio)
        try:
            assert QUESTIONS_SHEET_NAME in wb.sheetnames
            ws = wb[QUESTIONS_SHEET_NAME]
            header_vals = [ws.cell(row=1, column=i).value for i in range(1, len(TEMPLATE_HEADERS) + 1)]
            assert tuple(header_vals) == TEMPLATE_HEADERS
            assert ws.cell(row=2, column=1).value == "演示课"
            assert ws.cell(row=2, column=2).value == "单选"
            assert len(ws.data_validations.dataValidation) >= 1
            type_dvs = [
                dv for dv in ws.data_validations.dataValidation
                if dv.formula1 and "单选,多选,判断" in dv.formula1
            ]
            assert len(type_dvs) == 1
        finally:
            wb.close()
            bio.close()

        # Downloaded template can be uploaded back directly and passes precheck cleanly
        pre = _upload_questions(client, resp.content, filename="template.xlsx")
        assert pre.status_code == 201, pre.text
        report = pre.json()["report"]
        assert report["total"] == 1
        assert report["blocking"] == []
        assert report["summary"]["importable"] == 1


# ==================== 2. File Rejection (R-26) & Every Blocking Code ====================


def test_word_and_invalid_file_rejected(demo_env):
    app, _, _ = demo_env
    with TestClient(app) as client:
        _admin_login(client)

        # R-26: .docx / .doc explicitly rejected
        r_docx = _upload_questions(client, b"PK\x03\x04fake-docx", filename="exam.docx")
        assert r_docx.status_code == 400
        assert r_docx.json()["error"]["code"] == "VALIDATION_FAILED"

        r_doc = _upload_questions(client, b"fake-doc", filename="exam.doc")
        assert r_doc.status_code == 400
        assert r_doc.json()["error"]["code"] == "VALIDATION_FAILED"

        # Non-xlsx garbage bytes
        r_bad = _upload_questions(client, b"not an excel file", filename="bad.xlsx")
        assert r_bad.status_code == 400
        assert r_bad.json()["error"]["code"] == "VALIDATION_FAILED"

        # Wrong sheet name
        r_sheet = _upload_questions(
            client,
            _make_questions_xlsx([], sheet_name="Sheet1"),
            filename="wrong_sheet.xlsx",
        )
        assert r_sheet.status_code == 400
        assert r_sheet.json()["error"]["code"] == "VALIDATION_FAILED"

        # Oversized file (> 10 MB) -> 413 FILE_TOO_LARGE
        r_big = _upload_questions(client, b"x" * (MAX_QUESTIONS_FILE_BYTES + 1), filename="big.xlsx")
        assert r_big.status_code == 413
        assert r_big.json()["error"]["code"] == "FILE_TOO_LARGE"


def test_every_blocking_code_individually(demo_env):
    """Required test: trigger every single blocking code individually and verify commit is blocked."""
    app, _, _ = demo_env
    with TestClient(app) as client:
        _admin_login(client)

        # Create an inactive category on 演示课 to test CATEGORY_NOT_FOUND on inactive category
        with _db_session(app) as db:
            demo_course = db.scalar(select(Course).where(Course.name == "演示课"))
            assert demo_course is not None
            demo_course_id = demo_course.id

        cat_resp = client.post(
            f"/api/admin/courses/{demo_course_id}/categories",
            json={"name": "停用测试类", "sort": 9},
            headers=CSRF_HEADERS,
        )
        assert cat_resp.status_code == 201
        inactive_cat_id = cat_resp.json()["id"]
        patch_cat = client.patch(
            f"/api/admin/categories/{inactive_cat_id}",
            json={"active": False},
            headers=CSRF_HEADERS,
        )
        assert patch_cat.status_code == 200

        def _assert_single_blocking(xlsx_bytes: bytes, expected_code: str):
            pre = _upload_questions(client, xlsx_bytes)
            assert pre.status_code == 201, pre.text
            data = pre.json()
            codes = [b["code"] for b in data["report"]["blocking"]]
            assert expected_code in codes, f"Expected {expected_code}, got {data['report']['blocking']}"
            assert data["report"]["summary"]["importable"] == 0

            # Attempting to commit a blocked batch MUST return 422 IMPORT_BLOCKED
            com = _commit_batch(client, data["id"])
            assert com.status_code == 422
            assert com.json()["error"]["code"] == "IMPORT_BLOCKED"

        # 1. HEADER_MISSING
        bad_headers = [h for h in TEMPLATE_HEADERS if h != "题干"]
        _assert_single_blocking(
            _make_questions_xlsx([], headers=bad_headers),
            "HEADER_MISSING",
        )

        # 2. REQUIRED_EMPTY (empty stem)
        _assert_single_blocking(
            _make_questions_xlsx(
                [["演示课", "单选", "", "甲", "乙", "", "", "", "", "A", "教学理论", "", "R-1", ""]]
            ),
            "REQUIRED_EMPTY",
        )

        # 3. COURSE_NOT_FOUND
        _assert_single_blocking(
            _make_questions_xlsx(
                [["不存在课程", "单选", "题干1", "甲", "乙", "", "", "", "", "A", "教学理论", "", "R-2", ""]]
            ),
            "COURSE_NOT_FOUND",
        )

        # 4a. CATEGORY_NOT_FOUND (non-existent category)
        _assert_single_blocking(
            _make_questions_xlsx(
                [["演示课", "单选", "题干2", "甲", "乙", "", "", "", "", "A", "未知类别", "", "R-3", ""]]
            ),
            "CATEGORY_NOT_FOUND",
        )

        # 4b. CATEGORY_NOT_FOUND (inactive category)
        _assert_single_blocking(
            _make_questions_xlsx(
                [["演示课", "单选", "题干3", "甲", "乙", "", "", "", "", "A", "停用测试类", "", "R-4", ""]]
            ),
            "CATEGORY_NOT_FOUND",
        )

        # 5. TYPE_INVALID
        _assert_single_blocking(
            _make_questions_xlsx(
                [["演示课", "简答", "题干4", "甲", "乙", "", "", "", "", "A", "教学理论", "", "R-5", ""]]
            ),
            "TYPE_INVALID",
        )

        # 6a. OPTIONS_INVALID: fewer than 2 options
        _assert_single_blocking(
            _make_questions_xlsx(
                [["演示课", "单选", "题干5", "甲", "", "", "", "", "", "A", "教学理论", "", "R-6a", ""]]
            ),
            "OPTIONS_INVALID",
        )

        # 6b. OPTIONS_INVALID: non-contiguous gap (A and C filled, B blank)
        _assert_single_blocking(
            _make_questions_xlsx(
                [["演示课", "单选", "题干6", "甲", "", "丙", "", "", "", "A", "教学理论", "", "R-6b", ""]]
            ),
            "OPTIONS_INVALID",
        )

        # 6c. OPTIONS_INVALID: judge question with non-empty options (api.md §6: 判断题留空)
        _assert_single_blocking(
            _make_questions_xlsx(
                [["演示课", "判断", "题干7", "对", "错", "", "", "", "", "对", "教学理论", "", "R-6c", ""]]
            ),
            "OPTIONS_INVALID",
        )

        # 7a. ANSWER_INVALID: single question with 2 answers
        _assert_single_blocking(
            _make_questions_xlsx(
                [["演示课", "单选", "题干8", "甲", "乙", "", "", "", "", "AB", "教学理论", "", "R-7a", ""]]
            ),
            "ANSWER_INVALID",
        )

        # 7b. ANSWER_INVALID: multiple question with < 2 answers
        _assert_single_blocking(
            _make_questions_xlsx(
                [["演示课", "多选", "题干9", "甲", "乙", "丙", "", "", "", "A", "教学理论", "", "R-7b", ""]]
            ),
            "ANSWER_INVALID",
        )

        # 7c. ANSWER_INVALID: answer key outside provided options (D when only A-C exist)
        _assert_single_blocking(
            _make_questions_xlsx(
                [["演示课", "单选", "题干10", "甲", "乙", "丙", "", "", "", "D", "教学理论", "", "R-7c", ""]]
            ),
            "ANSWER_INVALID",
        )

        # 7d. ANSWER_INVALID: judge question answer not 对/错 (e.g. A)
        _assert_single_blocking(
            _make_questions_xlsx(
                [["演示课", "判断", "题干11", "", "", "", "", "", "", "A", "教学理论", "", "R-7d", ""]]
            ),
            "ANSWER_INVALID",
        )

        # 7e. ANSWER_INVALID: multiple question duplicate letter (AA)
        _assert_single_blocking(
            _make_questions_xlsx(
                [["演示课", "多选", "题干12", "甲", "乙", "", "", "", "", "AA", "教学理论", "", "R-7e", ""]]
            ),
            "ANSWER_INVALID",
        )

        # 8. SOURCE_REF_DUPLICATE: duplicate source_ref in same course within file
        _assert_single_blocking(
            _make_questions_xlsx(
                [
                    ["演示课", "单选", "题干13", "甲", "乙", "", "", "", "", "A", "教学理论", "", "DUP-1", ""],
                    ["演示课", "单选", "题干14", "丙", "丁", "", "", "", "", "B", "教学理论", "", "DUP-1", ""],
                ]
            ),
            "SOURCE_REF_DUPLICATE",
        )


# ==================== 3. Idempotent Re-import, Encrypted Payload, Expiry, & Update ====================


def test_import_commit_idempotent_twice_and_encrypted_payload(demo_env):
    """Required test: importing the exact same file twice yields 0 created and 0 updated on second import."""
    app, clock, settings = demo_env
    with TestClient(app) as client:
        _admin_login(client)
        _create_second_course(client, "单板课")

        xlsx_bytes = _make_questions_xlsx(
            [
                ["单板课", "单选", "单板站姿重心应保持在？", "双脚中间", "完全在后脚", "完全在前脚", "", "", "", "A", "教学理论", "保持居中平衡", "SB-01", ""],
                ["单板课", "多选", "换刃前需注意哪些要点？", "视线看前方", "膝盖微屈", "身体过度后仰", "控制板底走刃", "", "", "DBA", "教学理论", "多选自动升序排序", "SB-02", "含备注"],
                ["单板课", "判断", "单板穿脱固定器时应面向坡下坐稳并注意安全。", "", "", "", "", "", "", "对", "安全规范", "固定 A=对 B=错", "SB-03", ""],
            ]
        )

        # First preview
        pre1 = _upload_questions(client, xlsx_bytes, filename="sb_bank.xlsx")
        assert pre1.status_code == 201, pre1.text
        batch1_id = pre1.json()["id"]
        rep1 = pre1.json()["report"]
        assert rep1["blocking"] == []
        assert rep1["total"] == 3
        assert rep1["summary"]["will_create"] == 3
        assert rep1["summary"]["will_update"] == 0
        assert rep1["summary"]["will_skip"] == 0

        # Verify payload_enc is encrypted at rest and decryptable with DATA_ENC_KEY
        with _db_session(app) as db:
            b1 = db.scalar(select(ImportBatch).where(ImportBatch.id == batch1_id))
            assert b1 is not None
            assert b1.kind == "questions"
            assert b1.status == "previewed"
            assert b1.payload_enc is not None
            assert b"SB-01" not in b1.payload_enc
            decrypted = json.loads(decrypt_bytes(b1.payload_enc, settings.data_enc_key_bytes).decode("utf-8"))
            assert len(decrypted["rows"]) == 3

        # Inspect via GET /api/admin/imports/{id}
        inspect_resp = client.get(f"/api/admin/imports/{batch1_id}")
        assert inspect_resp.status_code == 200
        assert inspect_resp.json()["kind"] == "questions"
        assert inspect_resp.json()["status"] == "previewed"

        # First commit
        com1 = _commit_batch(client, batch1_id)
        assert com1.status_code == 200, com1.text
        assert com1.json() == {"created": 3, "updated": 0, "disabled": 0, "skipped": 0}

        # Repeat commit -> 409 INVALID_STATE
        com1_again = _commit_batch(client, batch1_id)
        assert com1_again.status_code == 409
        assert com1_again.json()["error"]["code"] == "INVALID_STATE"

        # Verify payload_enc cleared to NULL, all questions pending_review, judge options fixed, answer sorted
        with _db_session(app) as db:
            b1_after = db.scalar(select(ImportBatch).where(ImportBatch.id == batch1_id))
            assert b1_after is not None
            assert b1_after.status == "committed"
            assert b1_after.payload_enc is None

            c_sb = db.scalar(select(Course).where(Course.name == "单板课"))
            assert c_sb is not None
            qs = list(db.scalars(select(Question).where(Question.course_id == c_sb.id).order_by(Question.source_ref.asc())).all())
            assert len(qs) == 3
            for q in qs:
                assert q.status == "pending_review"
                assert q.version == 1
                assert q.reviewed_by is None
                assert q.reviewed_at is None
            assert qs[1].answer == ["A", "B", "D"]  # sorted ascending from "DBA"
            assert qs[2].options == JUDGE_FIXED_OPTIONS
            assert qs[2].answer == ["A"]

            audit_entry = db.scalar(
                select(AuditLog).where(
                    AuditLog.action == "import.commit",
                    AuditLog.target_id == batch1_id,
                )
            )
            assert audit_entry is not None
            assert audit_entry.detail["kind"] == "questions"
            assert audit_entry.detail["created"] == 3

        # Second import of the EXACT same file -> created=0, updated=0, skipped=3
        pre2 = _upload_questions(client, xlsx_bytes, filename="sb_bank.xlsx")
        assert pre2.status_code == 201
        rep2 = pre2.json()["report"]
        assert rep2["blocking"] == []
        assert rep2["summary"]["will_create"] == 0
        assert rep2["summary"]["will_update"] == 0
        assert rep2["summary"]["will_skip"] == 3

        com2 = _commit_batch(client, pre2.json()["id"])
        assert com2.status_code == 200
        assert com2.json() == {"created": 0, "updated": 0, "disabled": 0, "skipped": 3}

        # Batch expiry after 24h clears payload_enc and rejects commit with 409 INVALID_STATE
        pre3 = _upload_questions(client, xlsx_bytes)
        batch3_id = pre3.json()["id"]
        clock.advance(hours=24, seconds=1)
        _admin_login(client)  # Admin session also expires after 8h (R-07), so re-login
        com3 = _commit_batch(client, batch3_id)
        assert com3.status_code == 409
        assert com3.json()["error"]["code"] == "INVALID_STATE"
        with _db_session(app) as db:
            b3 = db.scalar(select(ImportBatch).where(ImportBatch.id == batch3_id))
            assert b3 is not None
            assert b3.status == "expired"
            assert b3.payload_enc is None


def test_reimport_source_ref_update_bumps_version_and_r45_protection(demo_env):
    """Updating existing (course_id, source_ref) via import bumps version & resets to pending_review;
    if it breaks published course R-45, whole batch rolls back with 409 COURSE_RULE_VIOLATED."""
    app, _, _ = demo_env
    with TestClient(app) as client:
        _admin_login(client)

        # 演示课 has 8 active questions, draw_count=4, source_ref='演示-理论-1'
        # Update 演示-理论-1 via Excel -> should succeed (7 active >= 4), version=2, pending_review
        xlsx_update = _make_questions_xlsx(
            [
                [
                    "演示课",
                    "单选",
                    "更新后的示范题干",
                    "清晰规范的动作示范",
                    "课后书面总结",
                    "直接进入高级道滑行",
                    "完全由学员自由探索",
                    "",
                    "",
                    "A",
                    "教学理论",
                    "更新解析",
                    "演示-理论-1",
                    "",
                ]
            ]
        )
        pre = _upload_questions(client, xlsx_update)
        assert pre.status_code == 201
        assert pre.json()["report"]["summary"]["will_update"] == 1
        assert pre.json()["report"]["warnings"] == []  # No false STEM_DUPLICATE on self-update

        com = _commit_batch(client, pre.json()["id"])
        assert com.status_code == 200
        assert com.json() == {"created": 0, "updated": 1, "disabled": 0, "skipped": 0}

        with _db_session(app) as db:
            q = db.scalar(select(Question).where(Question.source_ref == "演示-理论-1"))
            assert q is not None
            assert q.version == 2
            assert q.status == "pending_review"
            assert q.reviewed_by is None
            assert q.reviewed_at is None
            assert q.stem == "更新后的示范题干"

        # Now try updating 4 more active questions at once -> would drop active count from 7 to 3 (< draw_count=4)
        xlsx_break = _make_questions_xlsx(
            [
                ["演示课", "单选", "改题2", "A1", "B1", "", "", "", "", "A", "教学理论", "", "演示-理论-2", ""],
                ["演示课", "单选", "改题3", "A2", "B2", "", "", "", "", "A", "教学理论", "", "演示-理论-3", ""],
                ["演示课", "单选", "改题5", "A3", "B3", "", "", "", "", "A", "安全规范", "", "演示-安全-1", ""],
                ["演示课", "单选", "改题6", "A4", "B4", "", "", "", "", "A", "安全规范", "", "演示-安全-2", ""],
            ]
        )
        pre_break = _upload_questions(client, xlsx_break)
        assert pre_break.status_code == 201
        com_break = _commit_batch(client, pre_break.json()["id"])
        assert com_break.status_code == 409
        assert com_break.json()["error"]["code"] == "COURSE_RULE_VIOLATED"
        assert "NOT_ENOUGH_QUESTIONS" in com_break.json()["error"]["details"]["reasons"]

        # Verify zero questions were modified by the rolled-back batch
        with _db_session(app) as db:
            active_cnt = db.scalar(select(func.count(Question.id)).where(Question.status == "active"))
            assert active_cnt == 7


# ==================== 4. No source_ref STEM_DUPLICATE & R-27 Cross-course Conflict ====================


def test_no_source_ref_inserts_new_with_stem_duplicate_warning(demo_env):
    app, _, _ = demo_env
    with TestClient(app) as client:
        _admin_login(client)

        with _db_session(app) as db:
            existing_stem = db.scalar(
                select(Question.stem).where(Question.source_ref == "演示-理论-1")
            )
            assert existing_stem is not None

        # No source_ref + same stem as DB + duplicate within same file
        xlsx_bytes = _make_questions_xlsx(
            [
                ["演示课", "单选", existing_stem, "甲", "乙", "", "", "", "", "A", "教学理论", "", "", ""],
                ["演示课", "单选", "全新无编号题干？", "甲", "乙", "", "", "", "", "A", "教学理论", "", "", ""],
                ["演示课", "单选", "全新无编号题干！", "甲", "乙", "", "", "", "", "A", "教学理论", "", "", ""],
            ]
        )
        pre = _upload_questions(client, xlsx_bytes)
        assert pre.status_code == 201
        rep = pre.json()["report"]
        assert rep["blocking"] == []
        dup_warnings = [w for w in rep["warnings"] if w["code"] == "STEM_DUPLICATE"]
        assert len(dup_warnings) == 2
        assert rep["summary"]["STEM_DUPLICATE"] == 2

        # Committing inserts all 3 as brand-new rows
        com = _commit_batch(client, pre.json()["id"])
        assert com.status_code == 200
        assert com.json()["created"] == 3


def test_cross_course_conflict_r27_detection_and_no_overwrite(demo_env):
    """R-27: conflict ONLY when normalized stem (strip whitespace+punctuation) matches AND
    answer option texts differ. Report lists both courses & answers; NEVER auto-overwrites."""
    app, _, _ = demo_env
    assert normalize_stem("  儿童教学法：有哪些？（重点） ") == normalize_stem("儿童教学法有哪些重点")
    assert answer_option_texts(
        [{"key": "A", "text": "游戏化"}, {"key": "B", "text": "简短指令"}], ["A"]
    ) == answer_option_texts(
        [{"key": "A", "text": "其他"}, {"key": "B", "text": "游戏化"}], ["B"]
    )

    with TestClient(app) as client:
        _admin_login(client)
        _create_second_course(client, "双板课")
        _create_second_course(client, "单板课")

        # Import into 双板课 first (stays pending_review, still participates in cross-course check!)
        ski_xlsx = _make_questions_xlsx(
            [
                [
                    "双板课",
                    "多选",
                    "儿童教学法，以下哪些做法合适？",
                    "游戏化引导",
                    "缩短讲解时长",
                    "加强保暖休息",
                    "讲解高深公式",
                    "",
                    "",
                    "ABC",
                    "教学理论",
                    "",
                    "SKI-1",
                    "",
                ],
                [
                    "双板课",
                    "单选",
                    "雪道停靠应选择哪里？",
                    "雪道边缘开阔处",
                    "坡顶盲区",
                    "",
                    "",
                    "",
                    "",
                    "A",
                    "安全规范",
                    "",
                    "SKI-2",
                    "",
                ],
            ]
        )
        p_ski = _upload_questions(client, ski_xlsx)
        assert p_ski.status_code == 201
        assert _commit_batch(client, p_ski.json()["id"]).status_code == 200

        # Now import into 单板课:
        # Row 2: same normalized stem (different punctuation & whitespace) AND different answer option texts -> CONFLICT!
        # Row 3: same normalized stem, option letters swapped (B instead of A), SAME answer option text -> NO conflict!
        sb_xlsx = _make_questions_xlsx(
            [
                [
                    "单板课",
                    "多选",
                    "儿童教学法 以下哪些做法合适",
                    "游戏化引导",
                    "缩短讲解时长",
                    "加强保暖休息",
                    "讲解高深公式",
                    "",
                    "",
                    "AB",
                    "教学理论",
                    "",
                    "SKI-1",  # same source_ref in DIFFERENT course is allowed!
                    "待出题老师确认",
                ],
                [
                    "单板课",
                    "单选",
                    "雪道停靠 应选择哪里",
                    "坡顶盲区",
                    "雪道边缘开阔处",
                    "",
                    "",
                    "",
                    "",
                    "B",
                    "安全规范",
                    "",
                    "SB-2",
                    "",
                ],
            ]
        )
        p_sb = _upload_questions(client, sb_xlsx)
        assert p_sb.status_code == 201, p_sb.text
        rep = p_sb.json()["report"]
        assert rep["blocking"] == []

        conflicts = [w for w in rep["warnings"] if w["code"] == "CROSS_COURSE_CONFLICT"]
        assert len(conflicts) == 1
        c = conflicts[0]
        assert c["row"] == 2
        assert c["course"] == "单板课"
        assert c["other_course"] == "双板课"
        assert set(c["answer_texts"]) == {"游戏化引导", "缩短讲解时长"}
        assert set(c["other_answer_texts"]) == {"游戏化引导", "缩短讲解时长", "加强保暖休息"}
        assert "单板课" in c["message"] and "双板课" in c["message"]

        # Commit 单板课 -> succeeds and MUST NOT overwrite 双板课's answer!
        com_sb = _commit_batch(client, p_sb.json()["id"])
        assert com_sb.status_code == 200
        assert com_sb.json()["created"] == 2

        with _db_session(app) as db:
            c_ski = db.scalar(select(Course).where(Course.name == "双板课"))
            c_sb = db.scalar(select(Course).where(Course.name == "单板课"))
            assert c_ski is not None and c_sb is not None
            q_ski = db.scalar(
                select(Question).where(Question.course_id == c_ski.id, Question.source_ref == "SKI-1")
            )
            q_sb = db.scalar(
                select(Question).where(Question.course_id == c_sb.id, Question.source_ref == "SKI-1")
            )
            assert q_ski is not None and q_sb is not None
            assert list(q_ski.answer) == ["A", "B", "C"]
            assert list(q_sb.answer) == ["A", "B"]


# ==================== 5. List, Detail, Edit (R-25, R-29, R-45) ====================


def test_list_filter_detail_and_edit_question(demo_env):
    """Required test: editing active question bumps version +1 and resets status to pending_review,
    validates answers within options, and enforces R-45 on published courses."""
    app, _, _ = demo_env
    with TestClient(app) as client:
        _admin_login(client)

        with _db_session(app) as db:
            demo_course = db.scalar(select(Course).where(Course.name == "演示课"))
            assert demo_course is not None
            demo_id = demo_course.id
            cats = {
                c.name: c.id
                for c in db.scalars(
                    select(CourseCategory).where(CourseCategory.course_id == demo_id)
                ).all()
            }
            single_q = db.scalar(
                select(Question).where(Question.course_id == demo_id, Question.type == "single").limit(1)
            )
            assert single_q is not None
            single_id = single_q.id

        # List with filters
        r_all = client.get(f"/api/admin/questions?course_id={demo_id}")
        assert r_all.status_code == 200
        assert r_all.json()["total"] == 8

        r_mul = client.get(f"/api/admin/questions?course_id={demo_id}&type=multiple&status=active")
        assert r_mul.status_code == 200
        assert r_mul.json()["total"] == 1
        assert r_mul.json()["items"][0]["course_name"] == "演示课"

        r_search = client.get(f"/api/admin/questions?q=儿童")
        assert r_search.status_code == 200
        assert r_search.json()["total"] == 1

        # Detail endpoint
        r_det = client.get(f"/api/admin/questions/{single_id}")
        assert r_det.status_code == 200
        assert r_det.json()["id"] == single_id
        assert r_det.json()["version"] == 1

        # Invalid answer outside existing options -> 400 VALIDATION_FAILED
        r_bad_ans = client.patch(
            f"/api/admin/questions/{single_id}",
            json={"answer": ["E"]},
            headers=CSRF_HEADERS,
        )
        assert r_bad_ans.status_code == 400
        assert r_bad_ans.json()["error"]["code"] == "VALIDATION_FAILED"

        # Invalid single question with 2 answers -> 400 VALIDATION_FAILED
        r_bad_len = client.patch(
            f"/api/admin/questions/{single_id}",
            json={"answer": ["A", "B"]},
            headers=CSRF_HEADERS,
        )
        assert r_bad_len.status_code == 400
        assert r_bad_len.json()["error"]["code"] == "VALIDATION_FAILED"

        # R-45: Moving active question to 滑行技术 (which has NO published material on published 演示课) -> 409
        r_bad_cat = client.patch(
            f"/api/admin/questions/{single_id}",
            json={"category_id": cats["滑行技术"]},
            headers=CSRF_HEADERS,
        )
        assert r_bad_cat.status_code == 409
        assert r_bad_cat.json()["error"]["code"] == "COURSE_RULE_VIOLATED"
        assert "CATEGORY_WITHOUT_MATERIAL" in r_bad_cat.json()["error"]["details"]["reasons"]

        # Editing only analysis/note on active question keeps status=active and version=1
        r_meta = client.patch(
            f"/api/admin/questions/{single_id}",
            json={"note": "仅补备注"},
            headers=CSRF_HEADERS,
        )
        assert r_meta.status_code == 200
        assert r_meta.json()["version"] == 1
        assert r_meta.json()["status"] == "active"
        assert r_meta.json()["note"] == "仅补备注"

        # R-29: Editing stem on active question -> version=2, status=pending_review, reviewed_by/at cleared
        r_edit = client.patch(
            f"/api/admin/questions/{single_id}",
            json={"stem": "修改后的演示题干"},
            headers=CSRF_HEADERS,
        )
        assert r_edit.status_code == 200, r_edit.text
        edited = r_edit.json()
        assert edited["version"] == 2
        assert edited["status"] == "pending_review"
        assert edited["reviewed_by"] is None
        assert edited["reviewed_at"] is None

        # Verify question.update audit log was written
        with _db_session(app) as db:
            logs = list(
                db.scalars(
                    select(AuditLog)
                    .where(AuditLog.action == "question.update", AuditLog.target_id == str(single_id))
                    .order_by(AuditLog.id.asc())
                ).all()
            )
            assert len(logs) == 2
            assert logs[-1].detail["changes"]["version"] == {"before": 1, "after": 2}
            assert logs[-1].detail["changes"]["status"] == {
                "before": "active",
                "after": "pending_review",
            }


# ==================== 6. Approve (R-28), Deactivate & Activate (R-45, states.md §4) ====================


def test_approve_r28_multiple_one_by_one_and_batch_single_judge(demo_env):
    """R-28: batch approve containing ANY multiple-choice question rejects entire batch with 422 REVIEW_ONE_BY_ONE;
    single-item approve of multiple succeeds; batch approve of single + judge succeeds."""
    app, _, _ = demo_env
    with TestClient(app) as client:
        _admin_login(client)
        c2 = _create_second_course(client, "审核测试课")

        xlsx_bytes = _make_questions_xlsx(
            [
                ["审核测试课", "单选", "审核单选1", "甲", "乙", "", "", "", "", "A", "教学理论", "", "RV-1", ""],
                ["审核测试课", "判断", "审核判断1", "", "", "", "", "", "", "错", "教学理论", "", "RV-2", ""],
                ["审核测试课", "多选", "审核多选1", "甲", "乙", "丙", "", "", "", "AC", "教学理论", "", "RV-3", ""],
            ]
        )
        pre = _upload_questions(client, xlsx_bytes)
        assert _commit_batch(client, pre.json()["id"]).status_code == 200

        with _db_session(app) as db:
            qs = {
                q.source_ref: q.id
                for q in db.scalars(select(Question).where(Question.course_id == c2["id"])).all()
            }

        # Batch containing multiple + single -> 422 REVIEW_ONE_BY_ONE, ZERO approved!
        r_batch_mul = client.post(
            "/api/admin/questions/approve",
            json={"ids": [qs["RV-3"], qs["RV-1"]]},
            headers=CSRF_HEADERS,
        )
        assert r_batch_mul.status_code == 422
        assert r_batch_mul.json()["error"]["code"] == "REVIEW_ONE_BY_ONE"

        with _db_session(app) as db:
            statuses = {
                q.source_ref: q.status
                for q in db.scalars(select(Question).where(Question.course_id == c2["id"])).all()
            }
            assert statuses == {
                "RV-1": "pending_review",
                "RV-2": "pending_review",
                "RV-3": "pending_review",
            }

        # Batch approve of single + judge -> 200 {approved: 2}
        r_batch_ok = client.post(
            "/api/admin/questions/approve",
            json={"ids": [qs["RV-1"], qs["RV-2"]]},
            headers=CSRF_HEADERS,
        )
        assert r_batch_ok.status_code == 200
        assert r_batch_ok.json() == {"approved": 2}

        # Approving already-active question -> 409 INVALID_STATE
        r_already = client.post(
            "/api/admin/questions/approve",
            json={"ids": [qs["RV-1"]]},
            headers=CSRF_HEADERS,
        )
        assert r_already.status_code == 409
        assert r_already.json()["error"]["code"] == "INVALID_STATE"

        # Single-item approve of multiple-choice -> 200 {approved: 1}
        r_one_mul = client.post(
            "/api/admin/questions/approve",
            json={"ids": [qs["RV-3"]]},
            headers=CSRF_HEADERS,
        )
        assert r_one_mul.status_code == 200
        assert r_one_mul.json() == {"approved": 1}

        with _db_session(app) as db:
            q_mul = db.scalar(select(Question).where(Question.id == qs["RV-3"]))
            assert q_mul is not None
            assert q_mul.status == "active"
            assert q_mul.reviewed_by is not None
            assert q_mul.reviewed_at is not None


def test_deactivate_and_activate_with_r45_atomic_rollback(demo_env):
    """Required test: deactivating questions on a published course below draw_count is rejected
    with 409 COURSE_RULE_VIOLATED and zero change; valid deactivate/activate succeeds with audit."""
    app, _, _ = demo_env
    with TestClient(app) as client:
        _admin_login(client)

        with _db_session(app) as db:
            demo_course = db.scalar(select(Course).where(Course.name == "演示课"))
            assert demo_course is not None
            demo_id = demo_course.id
            all_ids = list(
                db.scalars(
                    select(Question.id).where(Question.course_id == demo_id).order_by(Question.id.asc())
                ).all()
            )
            assert len(all_ids) == 8

        # Deactivating 5 of 8 active questions drops count to 3 (< draw_count=4) -> 409, ZERO changed!
        r_reject = client.post(
            "/api/admin/questions/deactivate",
            json={"ids": all_ids[:5]},
            headers=CSRF_HEADERS,
        )
        assert r_reject.status_code == 409
        assert r_reject.json()["error"]["code"] == "COURSE_RULE_VIOLATED"
        assert "NOT_ENOUGH_QUESTIONS" in r_reject.json()["error"]["details"]["reasons"]

        with _db_session(app) as db:
            active_count = db.scalar(
                select(func.count(Question.id)).where(
                    Question.course_id == demo_id, Question.status == "active"
                )
            )
            assert active_count == 8

        # Deactivating 4 of 8 leaves exactly 4 (== draw_count) -> succeeds!
        r_deact = client.post(
            "/api/admin/questions/deactivate",
            json={"ids": all_ids[:4]},
            headers=CSRF_HEADERS,
        )
        assert r_deact.status_code == 200
        assert r_deact.json() == {"changed": 4}

        # Now editing one of the remaining 4 active questions' stem would drop active to 3 -> 409 R-45!
        r_edit_block = client.patch(
            f"/api/admin/questions/{all_ids[4]}",
            json={"stem": "会导致不足抽题数的修改"},
            headers=CSRF_HEADERS,
        )
        assert r_edit_block.status_code == 409
        assert r_edit_block.json()["error"]["code"] == "COURSE_RULE_VIOLATED"

        # Deactivating already-inactive -> 409 INVALID_STATE
        r_deact_again = client.post(
            "/api/admin/questions/deactivate",
            json={"ids": [all_ids[0]]},
            headers=CSRF_HEADERS,
        )
        assert r_deact_again.status_code == 409
        assert r_deact_again.json()["error"]["code"] == "INVALID_STATE"

        # Re-activate inactive questions -> 200 {changed: 4}
        r_act = client.post(
            "/api/admin/questions/activate",
            json={"ids": all_ids[:4]},
            headers=CSRF_HEADERS,
        )
        assert r_act.status_code == 200
        assert r_act.json() == {"changed": 4}

        # Activate already-active -> 409 INVALID_STATE
        r_act_again = client.post(
            "/api/admin/questions/activate",
            json={"ids": [all_ids[0]]},
            headers=CSRF_HEADERS,
        )
        assert r_act_again.status_code == 409
        assert r_act_again.json()["error"]["code"] == "INVALID_STATE"

        # Verify audit logs for deactivate & activate
        with _db_session(app) as db:
            actions = list(
                db.scalars(
                    select(AuditLog.action)
                    .where(AuditLog.action.in_(["question.deactivate", "question.activate"]))
                    .order_by(AuditLog.id.asc())
                ).all()
            )
            assert actions == ["question.deactivate", "question.activate"]


def test_approve_into_category_without_material_on_published_course_rejected(demo_env):
    """R-45: approving a pending_review question in a category with no published material on a
    published course must be rejected with 409 COURSE_RULE_VIOLATED (CATEGORY_WITHOUT_MATERIAL)."""
    app, _, _ = demo_env
    with TestClient(app) as client:
        _admin_login(client)

        # Import a question into 演示课 -> 滑行技术 (which has 0 published materials!)
        xlsx_bytes = _make_questions_xlsx(
            [
                ["演示课", "单选", "滑行技术新题", "甲", "乙", "", "", "", "", "A", "滑行技术", "", "SKILL-1", ""]
            ]
        )
        pre = _upload_questions(client, xlsx_bytes)
        assert pre.status_code == 201
        assert _commit_batch(client, pre.json()["id"]).status_code == 200

        with _db_session(app) as db:
            q_skill = db.scalar(select(Question).where(Question.source_ref == "SKILL-1"))
            assert q_skill is not None
            q_skill_id = q_skill.id

        r_app = client.post(
            "/api/admin/questions/approve",
            json={"ids": [q_skill_id]},
            headers=CSRF_HEADERS,
        )
        assert r_app.status_code == 409
        assert r_app.json()["error"]["code"] == "COURSE_RULE_VIOLATED"
        assert "CATEGORY_WITHOUT_MATERIAL" in r_app.json()["error"]["details"]["reasons"]

        with _db_session(app) as db:
            q_after = db.scalar(select(Question).where(Question.id == q_skill_id))
            assert q_after is not None
            assert q_after.status == "pending_review"
