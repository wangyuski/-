"""T-07 tests: initial PIN generation, single-coach reset, batch xlsx export, and formula safety."""

from __future__ import annotations

import io
import re
import zipfile
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch

import openpyxl
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.main import create_app
from app.migrate import run_migrations
from app.models import AuditLog, AuthSession, Coach
from app.seed import DEMO_ADMIN_PASSWORD, seed_demo_data
from app.services.crypto import compute_phone_hmac, encrypt_phone, hash_pin
from app.services.export import XLSX_MEDIA_TYPE, build_xlsx, is_formula_injection_risk
from app.services.pins import (
    INITIAL_PINS_HEADERS,
    generate_initial_pin,
    is_forbidden_pin,
)

TEST_DB_URL = "postgresql://127.0.0.1/wanlong_test"
CSRF_HEADERS = {"X-Requested-With": "wanlong"}
_FULL_PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")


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
        json={"phone": phone, "name": name, "pin": pin, "device_id": "pin-test-dev"},
        headers=CSRF_HEADERS,
    )


def _add_coach(
    db: Session,
    settings: Settings,
    *,
    staff_no: str,
    name: str,
    phone: str | None,
    branch: str,
    team: str | None,
    status: str = "active",
    pin: str | None = None,
    pin_must_change: bool = True,
) -> Coach:
    coach = Coach(
        staff_no=staff_no,
        name=name,
        phone_hmac=compute_phone_hmac(phone, settings.phone_hmac_key) if phone else None,
        phone_enc=encrypt_phone(phone, settings.data_enc_key_bytes) if phone else None,
        phone_last4=phone[-4:] if phone else None,
        branch=branch,
        team=team,
        board_raw="单板",
        board="snowboard",
        status=status,
        pin_hash=hash_pin(pin, settings.pin_pepper) if pin else None,
        pin_must_change=pin_must_change,
    )
    db.add(coach)
    db.commit()
    db.refresh(coach)
    return coach


def _parse_initial_pins_xlsx(content: bytes) -> tuple[str, list[str], list[list[object]]]:
    bio = io.BytesIO(content)
    wb = openpyxl.load_workbook(bio, data_only=False)
    try:
        ws = wb.active
        assert ws is not None
        info_line = str(ws.cell(row=1, column=1).value or "")
        headers = [str(ws.cell(row=2, column=c).value) for c in range(1, 6)]
        rows: list[list[object]] = []
        for r in range(3, ws.max_row + 1):
            rows.append([ws.cell(row=r, column=c).value for c in range(1, 6)])
        return info_line, headers, rows
    finally:
        wb.close()
        bio.close()


# ---------------------------------------------------------------------------
# 1. PIN generator & export utility unit tests
# ---------------------------------------------------------------------------


def test_generate_initial_pin_excludes_forbidden_values():
    for digit in "0123456789":
        assert is_forbidden_pin(digit * 6) is True
    assert is_forbidden_pin("123456") is True
    assert is_forbidden_pin("654321") is True
    assert is_forbidden_pin("12345") is True
    assert is_forbidden_pin("abcdef") is True
    assert is_forbidden_pin("001234") is False

    # Prove generator skips every forbidden pattern and preserves leading zeros
    sequence = [0, 111111, 999999, 123456, 654321, 1234]
    with patch("app.services.pins.secrets.randbelow", side_effect=sequence):
        pin = generate_initial_pin()
    assert pin == "001234"

    # Smoke test real secrets output distribution & validity
    generated = {generate_initial_pin() for _ in range(200)}
    assert len(generated) > 150
    for pin in generated:
        assert len(pin) == 6 and pin.isascii() and pin.isdigit()
        assert not is_forbidden_pin(pin)


def test_export_builder_formula_neutralization_and_metadata():
    assert is_formula_injection_risk("=SUM(1,2)") is True
    assert is_formula_injection_risk("+1+2") is True
    assert is_formula_injection_risk("-1-2") is True
    assert is_formula_injection_risk("@SUM(A1)") is True
    assert is_formula_injection_risk("\t=1+1") is True
    assert is_formula_injection_risk("  =1+1") is True
    assert is_formula_injection_risk("普通姓名") is False

    exported_at = datetime(2026, 12, 20, 8, 30, 15, tzinfo=timezone.utc)
    xlsx_bytes = build_xlsx(
        sheet_name="测试导出",
        headers=("名称", "分数", "是否通过", "时间"),
        rows=[
            ("=SUM(1,2)", Decimal("95.5"), True, exported_at),
            ("+CMD|' /C calc'!A0", 80, False, None),
            ("-1+1", 0, False, None),
            ("@SUM(A1:A2)", 100, True, None),
        ],
        exporter="演示管理员（demo_admin）",
        exported_at=exported_at,
        scope="一分校 / 1队",
    )

    wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), data_only=False)
    try:
        ws = wb.active
        assert ws is not None
        assert ws.title == "测试导出"
        info = ws["A1"].value
        assert isinstance(info, str)
        assert "演示管理员" in info
        assert "2026-12-20 16:30:15" in info  # Asia/Shanghai UTC+8
        assert "一分校 / 1队" in info

        for row_idx, expected_text in enumerate(
            ["=SUM(1,2)", "+CMD|' /C calc'!A0", "-1+1", "@SUM(A1:A2)"],
            start=3,
        ):
            cell = ws.cell(row=row_idx, column=1)
            assert cell.value == expected_text
            assert cell.data_type == "s"
            assert cell.number_format == "@"
            assert cell.quotePrefix is True

        # Numeric column stays numeric; bool converted to Chinese; datetime formatted
        assert ws.cell(row=3, column=2).value == 95.5
        assert ws.cell(row=3, column=3).value == "是"
        assert ws.cell(row=3, column=4).value == "2026-12-20 16:30:15"
    finally:
        wb.close()


# ---------------------------------------------------------------------------
# 2. Batch initial PIN export (R-04, R-07, R-09)
# ---------------------------------------------------------------------------


def test_changed_pin_coach_excluded_from_export_and_keeps_original_pin(demo_env):
    """Required test: 已改过 PIN 的人不在导出表内，且原 PIN 仍可登录."""
    app, _clock, settings = demo_env
    admin_client = TestClient(app)
    coach_a_client = TestClient(app)
    coach_c_client = TestClient(app)

    assert _admin_login(admin_client, "demo_admin").status_code == 200

    # Add a newly imported coach (pin_hash=None) and a 'leave' coach (loginable per R-03)
    with _db_session(app) as db:
        _add_coach(
            db,
            settings,
            staff_no="D006",
            name="新导入教练",
            phone="13800000006",
            branch="一分校",
            team="1队",
            status="active",
            pin=None,
            pin_must_change=True,
        )
        _add_coach(
            db,
            settings,
            staff_no="D007",
            name="请假教练",
            phone="13800000007",
            branch="一分校",
            team="1队",
            status="leave",
            pin="135790",
            pin_must_change=True,
        )

    # 测试甲 already changed PIN (pin_must_change=False) and has an active session
    assert _coach_login(coach_a_client, "13800000001", "测试甲", "246810").status_code == 200

    resp = admin_client.post(
        "/api/admin/coaches/initial-pins",
        json={},
        headers=CSRF_HEADERS,
    )
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith(XLSX_MEDIA_TYPE)
    assert "no-store" in resp.headers.get("cache-control", "").lower()
    assert "attachment" in resp.headers.get("content-disposition", "").lower()

    info_line, headers, rows = _parse_initial_pins_xlsx(resp.content)
    assert "演示管理员" in info_line
    assert "2026-12-20 16:00:00" in info_line
    assert "全校" in info_line
    assert headers == list(INITIAL_PINS_HEADERS)

    exported_by_name = {row[0]: row for row in rows}
    assert set(exported_by_name.keys()) == {"测试丙", "新导入教练", "请假教练"}

    # Already-changed coaches, no-phone coach, and disabled coach must NOT be exported
    for excluded in ("测试甲", "测试乙", "测试丁", "测试戊"):
        assert excluded not in exported_by_name

    # Verify columns: last4 only (NO full phone number anywhere in the workbook XML)
    assert exported_by_name["测试丙"][1] == "0003"
    assert exported_by_name["测试丙"][2] == "一分校"
    assert exported_by_name["测试丙"][3] == "1队"
    new_pin_c = str(exported_by_name["测试丙"][4])
    assert len(new_pin_c) == 6 and new_pin_c.isdigit() and not is_forbidden_pin(new_pin_c)

    with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
        for member in zf.namelist():
            if member.endswith(".xml"):
                xml_text = zf.read(member).decode("utf-8", errors="ignore")
                assert _FULL_PHONE_RE.search(xml_text) is None

    # 测试甲's session is still alive and original PIN still works
    assert coach_a_client.get("/api/me").status_code == 200
    fresh_a = TestClient(app)
    r_a = _coach_login(fresh_a, "13800000001", "测试甲", "246810")
    assert r_a.status_code == 200
    assert r_a.json()["must_change_pin"] is False

    # 测试乙 still logs in with original PIN
    fresh_b = TestClient(app)
    r_b = _coach_login(fresh_b, "13800000002", "测试乙", "246810")
    assert r_b.status_code == 200
    assert r_b.json()["must_change_pin"] is False

    # 测试丙's old initial PIN is invalidated and the newly exported PIN works
    assert _coach_login(coach_c_client, "13800000003", "测试丙", "135790").status_code == 401
    r_c = _coach_login(coach_c_client, "13800000003", "测试丙", new_pin_c)
    assert r_c.status_code == 200
    assert r_c.json()["must_change_pin"] is True

    # Audit log recorded without any plaintext PIN
    with _db_session(app) as db:
        logs = db.scalars(
            select(AuditLog).where(AuditLog.action == "coach.initial_pins_export")
        ).all()
        assert len(logs) == 1
        assert logs[0].detail["count"] == 3
        for row in rows:
            exported_pin = str(row[4])
            assert exported_pin not in str(logs[0].detail)


def test_export_twice_invalidates_first_pin_and_revokes_session(demo_env):
    """Required test: 导出两次，第一次的 PIN 失效."""
    app, _clock, _settings = demo_env
    admin_client = TestClient(app)
    coach_c_client = TestClient(app)

    assert _admin_login(admin_client, "demo_admin").status_code == 200

    # First export
    r1 = admin_client.post(
        "/api/admin/coaches/initial-pins",
        json={"branch": "一分校", "team": "1队"},
        headers=CSRF_HEADERS,
    )
    assert r1.status_code == 200
    _, _, rows1 = _parse_initial_pins_xlsx(r1.content)
    assert len(rows1) == 1 and rows1[0][0] == "测试丙"
    pin1 = str(rows1[0][4])

    # Coach logs in with first exported PIN
    login1 = _coach_login(coach_c_client, "13800000003", "测试丙", pin1)
    assert login1.status_code == 200
    assert login1.json()["must_change_pin"] is True
    assert coach_c_client.get("/api/me").status_code == 200

    # Second export regenerates PIN
    r2 = admin_client.post(
        "/api/admin/coaches/initial-pins",
        json={"branch": "一分校", "team": "1队"},
        headers=CSRF_HEADERS,
    )
    assert r2.status_code == 200
    _, _, rows2 = _parse_initial_pins_xlsx(r2.content)
    assert len(rows2) == 1 and rows2[0][0] == "测试丙"
    pin2 = str(rows2[0][4])

    # Active session from first PIN must be immediately revoked (R-07)
    me_after = coach_c_client.get("/api/me")
    assert me_after.status_code == 401
    assert me_after.json()["error"]["code"] == "AUTH_REQUIRED"

    with _db_session(app) as db:
        coach_c = db.scalar(select(Coach).where(Coach.name == "测试丙"))
        assert coach_c is not None
        revoked = db.scalar(
            select(AuthSession)
            .where(AuthSession.coach_id == coach_c.id)
            .order_by(AuthSession.id.desc())
        )
        assert revoked is not None
        assert revoked.revoke_reason == "pin_reset"

    # First PIN fails (assuming pin1 != pin2, which holds with >99.999% probability)
    if pin1 != pin2:
        fail_login = _coach_login(TestClient(app), "13800000003", "测试丙", pin1)
        assert fail_login.status_code == 401
        assert fail_login.json()["error"]["code"] == "AUTH_FAILED"

    # Second PIN succeeds
    ok_login = _coach_login(TestClient(app), "13800000003", "测试丙", pin2)
    assert ok_login.status_code == 200
    assert ok_login.json()["must_change_pin"] is True

    # Neither PIN appears anywhere in audit_logs
    with _db_session(app) as db:
        all_logs = db.scalars(select(AuditLog)).all()
        for entry in all_logs:
            serialized = str(entry.detail)
            assert pin1 not in serialized
            assert pin2 not in serialized


def test_formula_injection_names_exported_as_plain_text(demo_env):
    """Required test: 以 `=` 开头的姓名导出后是文本 (and +, -, @, leading whitespace)."""
    app, _clock, settings = demo_env
    admin_client = TestClient(app)
    assert _admin_login(admin_client, "demo_admin").status_code == 200

    dangerous_names = [
        "=SUM(1,2)",
        "=HYPERLINK(\"http://evil\",\"click\")",
        "+1+2",
        "-2+3",
        "@SUM(A1:A2)",
        "  =1+1",
    ]
    with _db_session(app) as db:
        for idx, name in enumerate(dangerous_names, start=10):
            _add_coach(
                db,
                settings,
                staff_no=f"F{idx:03d}",
                name=name,
                phone=f"139000000{idx:02d}",
                branch="安全分校",
                team="特训队",
                status="active",
                pin=None,
                pin_must_change=True,
            )

    resp = admin_client.post(
        "/api/admin/coaches/initial-pins",
        json={"branch": "安全分校"},
        headers=CSRF_HEADERS,
    )
    assert resp.status_code == 200

    # Verify with data_only=False: every dangerous name cell is string type, NOT formula ('f')
    wb = openpyxl.load_workbook(io.BytesIO(resp.content), data_only=False)
    try:
        ws = wb.active
        assert ws is not None
        found_names: set[str] = set()
        for r in range(3, ws.max_row + 1):
            name_cell = ws.cell(row=r, column=1)
            assert name_cell.data_type == "s"
            assert name_cell.number_format == "@"
            assert name_cell.quotePrefix is True
            assert isinstance(name_cell.value, str)
            found_names.add(name_cell.value)

            # Last4 and PIN must also be stored as text to preserve leading zeros
            last4_cell = ws.cell(row=r, column=2)
            pin_cell = ws.cell(row=r, column=5)
            assert last4_cell.data_type == "s"
            assert last4_cell.number_format == "@"
            assert pin_cell.data_type == "s"
            assert pin_cell.number_format == "@"
        assert found_names == set(dangerous_names)
    finally:
        wb.close()

    # Verify with data_only=True: values remain intact (real uncached formula cells return None)
    wb_data = openpyxl.load_workbook(io.BytesIO(resp.content), data_only=True)
    try:
        ws_data = wb_data.active
        assert ws_data is not None
        values = {ws_data.cell(row=r, column=1).value for r in range(3, ws_data.max_row + 1)}
        assert values == set(dangerous_names)
    finally:
        wb_data.close()

    # Verify raw OOXML contains zero formula (<f>) elements
    with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
        sheet_xml = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
        assert "<f>" not in sheet_xml and "<f " not in sheet_xml


def test_batch_export_filter_isolation_and_empty_result(demo_env):
    app, _clock, settings = demo_env
    admin_client = TestClient(app)
    assert _admin_login(admin_client, "demo_admin").status_code == 200

    with _db_session(app) as db:
        _add_coach(
            db,
            settings,
            staff_no="D008",
            name="二分校未改",
            phone="13800000008",
            branch="二分校",
            team="2队",
            status="active",
            pin="135790",
            pin_must_change=True,
        )

    # Export only 一分校 / 1队 -> 二分校未改 must remain untouched with pin 135790
    resp = admin_client.post(
        "/api/admin/coaches/initial-pins",
        json={"branch": "一分校", "team": "1队"},
        headers=CSRF_HEADERS,
    )
    assert resp.status_code == 200
    info_line, _, rows = _parse_initial_pins_xlsx(resp.content)
    assert "一分校 / 1队" in info_line
    assert [r[0] for r in rows] == ["测试丙"]

    # 二分校未改 still logs in with original initial PIN 135790
    assert _coach_login(TestClient(app), "13800000008", "二分校未改", "135790").status_code == 200

    # Non-matching filter returns valid empty workbook (Row 1 + Row 2, 0 data rows)
    empty_resp = admin_client.post(
        "/api/admin/coaches/initial-pins",
        json={"branch": "不存在分校"},
        headers=CSRF_HEADERS,
    )
    assert empty_resp.status_code == 200
    _, headers, empty_rows = _parse_initial_pins_xlsx(empty_resp.content)
    assert headers == list(INITIAL_PINS_HEADERS)
    assert empty_rows == []

    # Request without body also works (defaults to full scope)
    no_body_resp = admin_client.post(
        "/api/admin/coaches/initial-pins",
        headers=CSRF_HEADERS,
    )
    assert no_body_resp.status_code == 200
    _, _, all_rows = _parse_initial_pins_xlsx(no_body_resp.content)
    assert {r[0] for r in all_rows} == {"测试丙", "二分校未改"}


# ---------------------------------------------------------------------------
# 3. Single-coach PIN reset (R-02, R-03, R-05, R-07)
# ---------------------------------------------------------------------------


def test_single_coach_reset_revokes_session_unlocks_and_audits(demo_env):
    app, clock, _settings = demo_env
    admin_client = TestClient(app)
    coach_b_client = TestClient(app)
    assert _admin_login(admin_client, "demo_admin").status_code == 200

    with _db_session(app) as db:
        coach_b = db.scalar(select(Coach).where(Coach.name == "测试乙"))
        assert coach_b is not None
        coach_b_id = coach_b.id

    # 测试乙 logs in, then simulate failed attempts + active lock to test unlock on reset
    assert _coach_login(coach_b_client, "13800000002", "测试乙", "246810").status_code == 200
    assert coach_b_client.get("/api/me").status_code == 200

    with _db_session(app) as db:
        c = db.scalar(select(Coach).where(Coach.id == coach_b_id))
        assert c is not None
        c.failed_count = 5
        c.locked_until = clock.now() + timedelta(minutes=15)
        db.commit()

    # Locked coach cannot log in before reset
    locked_resp = _coach_login(TestClient(app), "13800000002", "测试乙", "246810")
    assert locked_resp.status_code == 423
    assert locked_resp.json()["error"]["code"] == "ACCOUNT_LOCKED"

    # Admin resets 测试乙's PIN
    reset_resp = admin_client.post(
        f"/api/admin/coaches/{coach_b_id}/reset-pin",
        headers=CSRF_HEADERS,
    )
    assert reset_resp.status_code == 200
    assert "no-store" in reset_resp.headers.get("cache-control", "").lower()
    new_pin = reset_resp.json()["initial_pin"]
    assert len(new_pin) == 6 and new_pin.isdigit()
    assert new_pin != "246810"
    assert not is_forbidden_pin(new_pin)

    # Previous active session is immediately revoked (R-07)
    me_resp = coach_b_client.get("/api/me")
    assert me_resp.status_code == 401
    assert me_resp.json()["error"]["code"] == "AUTH_REQUIRED"

    # Old PIN no longer works
    old_login = _coach_login(TestClient(app), "13800000002", "测试乙", "246810")
    assert old_login.status_code == 401
    assert old_login.json()["error"]["code"] == "AUTH_FAILED"

    # New PIN works immediately (lock cleared) and requires PIN change
    new_client = TestClient(app)
    new_login = _coach_login(new_client, "13800000002", "测试乙", new_pin)
    assert new_login.status_code == 200
    assert new_login.json()["must_change_pin"] is True

    # Verify DB state & audit log (no plaintext PIN)
    with _db_session(app) as db:
        c = db.scalar(select(Coach).where(Coach.id == coach_b_id))
        assert c is not None
        assert c.failed_count == 0
        assert c.locked_until is None
        assert c.pin_must_change is True

        audit = db.scalar(
            select(AuditLog).where(
                AuditLog.action == "coach.pin_reset",
                AuditLog.target_id == str(coach_b_id),
            )
        )
        assert audit is not None
        assert audit.detail["coach_name"] == "测试乙"
        assert audit.detail["unlocked"] is True
        assert audit.detail["phone_masked"] == "138****0002"
        assert new_pin not in str(audit.detail)
        assert "13800000002" not in str(audit.detail)


def test_reset_pin_rejects_unloginable_and_missing_coaches(demo_env):
    app, _clock, settings = demo_env
    admin_client = TestClient(app)
    assert _admin_login(admin_client, "demo_admin").status_code == 200

    with _db_session(app) as db:
        no_phone_id = db.scalar(select(Coach.id).where(Coach.name == "测试丁"))
        disabled_id = db.scalar(select(Coach.id).where(Coach.name == "测试戊"))
        leave_coach = _add_coach(
            db,
            settings,
            staff_no="D009",
            name="请假可重置",
            phone="13800000009",
            branch="一分校",
            team="1队",
            status="leave",
            pin=None,
            pin_must_change=True,
        )
        leave_id = leave_coach.id

    # No-phone coach -> 409 INVALID_STATE
    r_np = admin_client.post(f"/api/admin/coaches/{no_phone_id}/reset-pin", headers=CSRF_HEADERS)
    assert r_np.status_code == 409
    assert r_np.json()["error"]["code"] == "INVALID_STATE"

    # Disabled coach -> 409 INVALID_STATE
    r_dis = admin_client.post(f"/api/admin/coaches/{disabled_id}/reset-pin", headers=CSRF_HEADERS)
    assert r_dis.status_code == 409
    assert r_dis.json()["error"]["code"] == "INVALID_STATE"

    # Missing coach -> 404 NOT_FOUND
    r_404 = admin_client.post("/api/admin/coaches/999999/reset-pin", headers=CSRF_HEADERS)
    assert r_404.status_code == 404
    assert r_404.json()["error"]["code"] == "NOT_FOUND"

    # Leave coach with phone IS loginable (R-03) -> 200 OK
    r_leave = admin_client.post(f"/api/admin/coaches/{leave_id}/reset-pin", headers=CSRF_HEADERS)
    assert r_leave.status_code == 200
    leave_pin = r_leave.json()["initial_pin"]
    assert _coach_login(TestClient(app), "13800000009", "请假可重置", leave_pin).status_code == 200


# ---------------------------------------------------------------------------
# 4. Permissions & CSRF enforcement
# ---------------------------------------------------------------------------


def test_pin_endpoints_require_admin_role_and_csrf(demo_env):
    app, _clock, _settings = demo_env

    with _db_session(app) as db:
        coach_id = db.scalar(select(Coach.id).where(Coach.name == "测试甲"))
        assert coach_id is not None

    # Unauthenticated -> 401
    anon = TestClient(app)
    assert anon.post(f"/api/admin/coaches/{coach_id}/reset-pin", headers=CSRF_HEADERS).status_code == 401
    assert anon.post("/api/admin/coaches/initial-pins", json={}, headers=CSRF_HEADERS).status_code == 401

    # Missing CSRF header -> 403 CSRF_REJECTED
    admin_client = TestClient(app)
    assert _admin_login(admin_client, "demo_admin").status_code == 200
    r_csrf1 = admin_client.post(f"/api/admin/coaches/{coach_id}/reset-pin")
    assert r_csrf1.status_code == 403
    assert r_csrf1.json()["error"]["code"] == "CSRF_REJECTED"
    r_csrf2 = admin_client.post("/api/admin/coaches/initial-pins", json={})
    assert r_csrf2.status_code == 403
    assert r_csrf2.json()["error"]["code"] == "CSRF_REJECTED"

    # branch_head & team_lead -> 403 FORBIDDEN on both endpoints
    for username in ("demo_branch", "demo_team"):
        client = TestClient(app)
        assert _admin_login(client, username).status_code == 200

        r_reset = client.post(
            f"/api/admin/coaches/{coach_id}/reset-pin",
            headers=CSRF_HEADERS,
        )
        assert r_reset.status_code == 403
        assert r_reset.json()["error"]["code"] == "FORBIDDEN"

        r_export = client.post(
            "/api/admin/coaches/initial-pins",
            json={},
            headers=CSRF_HEADERS,
        )
        assert r_export.status_code == 403
        assert r_export.json()["error"]["code"] == "FORBIDDEN"
