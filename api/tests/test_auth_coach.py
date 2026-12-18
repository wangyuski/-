"""T-04 tests: coach login, single-device sessions, lockout, IP rate limit, PIN change."""

from __future__ import annotations

import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi import Depends
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.deps import CoachAuth, require_coach
from app.main import create_app
from app.migrate import run_migrations
from app.models import AdminUser, AuthSession, Coach, Course, Exam, LoginAttempt
from app.seed import seed_demo_data
from app.services import auth as auth_service
from app.services.crypto import (
    compute_phone_hmac,
    decrypt_bytes,
    decrypt_phone,
    encrypt_bytes,
    encrypt_phone,
    generate_session_token,
    hash_password,
    hash_pin,
    hash_token,
    mask_encrypted_phone,
    mask_phone,
    verify_password,
    verify_pin,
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


def _test_settings(*, cookie_secure: bool = False) -> Settings:
    return replace(
        get_settings(),
        app_env="dev",
        database_url=TEST_DB_URL,
        cookie_secure=cookie_secure,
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

    @test_app.get("/api/_test/coach-protected")
    def coach_protected(auth: CoachAuth = Depends(require_coach)) -> dict[str, int]:
        return {"coach_id": auth.coach.id}

    yield test_app, clock, settings

    test_app.state.engine.dispose()


def _db_session(app) -> Session:
    return app.state.session_factory()


def _login(
    client: TestClient,
    phone: str,
    name: str,
    pin: str,
    device_id: str = "dev-1",
    extra_headers: dict[str, str] | None = None,
):
    headers = dict(CSRF_HEADERS)
    if extra_headers:
        headers.update(extra_headers)
    return client.post(
        "/api/auth/coach/login",
        json={"phone": phone, "name": name, "pin": pin, "device_id": device_id},
        headers=headers,
    )


def test_crypto_helpers_roundtrip_and_masking() -> None:
    settings = _test_settings()
    phone = "13800000001"
    enc = encrypt_phone(phone, settings.data_enc_key_bytes)
    assert decrypt_phone(enc, settings.data_enc_key_bytes) == phone
    assert mask_phone(phone) == "138****0001"
    assert mask_encrypted_phone(enc, settings.data_enc_key_bytes) == "138****0001"
    assert mask_encrypted_phone(None, settings.data_enc_key_bytes) is None

    raw = b"binary-secret-payload"
    blob = encrypt_bytes(raw, settings.data_enc_key_bytes)
    assert decrypt_bytes(blob, settings.data_enc_key_bytes) == raw

    pin_h = hash_pin("246810", settings.pin_pepper)
    assert verify_pin("246810", pin_h, settings.pin_pepper) is True
    assert verify_pin("000000", pin_h, settings.pin_pepper) is False

    pw_h = hash_password("StrongPass#2026")
    assert verify_password("StrongPass#2026", pw_h) is True
    assert verify_password("WrongPass#2026", pw_h) is False

    tok = generate_session_token()
    assert len(tok) >= 40
    digest = hash_token(tok)
    assert len(digest) == 32
    assert compute_phone_hmac(phone, settings.phone_hmac_key) != phone.encode("utf-8")


def test_login_success_name_trim_leave_status_and_cookie_attributes(demo_env) -> None:
    test_app, _clock, _settings = demo_env

    # Set 测试乙 status to 'leave' to verify R-03 permits on-leave coaches
    with _db_session(test_app) as db:
        coach_b = db.scalar(select(Coach).where(Coach.name == "测试乙"))
        assert coach_b is not None
        coach_b.status = "leave"
        db.commit()

    with TestClient(test_app) as client:
        # Name with leading/trailing spaces must succeed (R-01)
        resp = _login(client, "13800000001", "  测试甲  ", "246810", device_id="phone-a")
        assert resp.status_code == 200
        body = resp.json()
        assert body["must_change_pin"] is False
        assert body["coach"]["name"] == "测试甲"
        assert body["coach"]["branch"] == "一分校"
        assert body["coach"]["team"] == "1队"
        assert "phone" not in str(body)

        set_cookie = resp.headers.get("set-cookie", "")
        assert "wl_coach=" in set_cookie
        assert "HttpOnly" in set_cookie
        assert "SameSite=lax" in set_cookie or "SameSite=Lax" in set_cookie
        assert "Path=/" in set_cookie
        assert "; Secure" not in set_cookie

        me_resp = client.get("/api/me")
        assert me_resp.status_code == 200
        me_body = me_resp.json()
        assert me_body["coach"]["name"] == "测试甲"
        assert me_body["must_change_pin"] is False
        assert me_body["open_exam_id"] is None

    # On-leave coach can log in (R-03)
    with TestClient(test_app) as client_b:
        resp_b = _login(client_b, "13800000002", "测试乙", "246810")
        assert resp_b.status_code == 200
        assert resp_b.json()["coach"]["name"] == "测试乙"

    # COOKIE_SECURE=true sets Secure attribute
    secure_app = create_app(_test_settings(cookie_secure=True))
    try:
        with TestClient(secure_app) as secure_client:
            resp_s = _login(secure_client, "13800000001", "测试甲", "246810")
            assert resp_s.status_code == 200
            assert "Secure" in resp_s.headers.get("set-cookie", "")
    finally:
        secure_app.state.engine.dispose()


def test_nonexistent_disabled_and_no_pin_return_same_auth_failed_and_run_dummy_hash(
    demo_env,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    test_app, _clock, _settings = demo_env

    # Remove pin_hash from 测试乙 to test no-PIN coach
    with _db_session(test_app) as db:
        coach_b = db.scalar(select(Coach).where(Coach.name == "测试乙"))
        assert coach_b is not None
        coach_b.pin_hash = None
        db.commit()

    dummy_calls = 0
    real_dummy = auth_service.verify_dummy_pin

    def spy_dummy(pin: str, pepper: str) -> bool:
        nonlocal dummy_calls
        dummy_calls += 1
        return real_dummy(pin, pepper)

    monkeypatch.setattr(auth_service, "verify_dummy_pin", spy_dummy)

    with TestClient(test_app) as client:
        r_missing = _login(client, "13999999999", "不存在", "246810")
        r_disabled = _login(client, "13800000005", "测试戊", "246810")
        r_no_pin = _login(client, "13800000002", "测试乙", "246810")
        r_wrong_pin = _login(client, "13800000001", "测试甲", "999999")
        r_wrong_name = _login(client, "13800000001", "错名字", "246810")

    assert dummy_calls == 3
    for r in (r_missing, r_disabled, r_no_pin, r_wrong_pin, r_wrong_name):
        assert r.status_code == 401
        assert r.json()["error"]["code"] == "AUTH_FAILED"
        assert "不存在" not in r.json()["error"]["message"]
        assert "停用" not in r.json()["error"]["message"]
    # Identical error payload across missing, disabled, no-pin, wrong-pin, wrong-name
    assert r_missing.json() == r_disabled.json() == r_no_pin.json() == r_wrong_pin.json() == r_wrong_name.json()


def test_account_locks_after_5_failures_and_recovers_after_15_minutes(demo_env) -> None:
    test_app, clock, _settings = demo_env

    with TestClient(test_app) as client:
        for i in range(5):
            r = _login(client, "13800000002", "测试乙", "000000")
            assert r.status_code == 401, f"attempt {i + 1}"
            assert r.json()["error"]["code"] == "AUTH_FAILED"

        # 6th attempt even with correct PIN must return 423 ACCOUNT_LOCKED
        locked = _login(client, "13800000002", "测试乙", "246810")
        assert locked.status_code == 423
        err = locked.json()["error"]
        assert err["code"] == "ACCOUNT_LOCKED"
        assert 890 <= err["details"]["retry_after_sec"] <= 900

        # Still locked at 14m59s
        clock.advance(minutes=14, seconds=59)
        still_locked = _login(client, "13800000002", "测试乙", "246810")
        assert still_locked.status_code == 423
        assert still_locked.json()["error"]["code"] == "ACCOUNT_LOCKED"
        assert still_locked.json()["error"]["details"]["retry_after_sec"] == 1

        # At 15m00s, lock expires: a failed attempt resets counter to 1 (not immediately locked)
        clock.advance(seconds=1)
        one_fail = _login(client, "13800000002", "测试乙", "000000")
        assert one_fail.status_code == 401
        assert one_fail.json()["error"]["code"] == "AUTH_FAILED"

        with _db_session(test_app) as db:
            coach_b = db.scalar(select(Coach).where(Coach.name == "测试乙"))
            assert coach_b is not None
            assert coach_b.failed_count == 1
            assert coach_b.locked_until is None

        # Successful login clears failed_count and locked_until
        ok = _login(client, "13800000002", "测试乙", "246810")
        assert ok.status_code == 200

        with _db_session(test_app) as db:
            coach_b = db.scalar(select(Coach).where(Coach.name == "测试乙"))
            assert coach_b is not None
            assert coach_b.failed_count == 0
            assert coach_b.locked_until is None


def test_single_device_replacement_and_logout(demo_env) -> None:
    test_app, _clock, _settings = demo_env

    with TestClient(test_app) as client_a, TestClient(test_app) as client_b:
        assert _login(client_a, "13800000001", "测试甲", "246810", device_id="a").status_code == 200
        assert client_a.get("/api/me").status_code == 200

        # Device B logs in -> Device A session immediately replaced
        assert _login(client_b, "13800000001", "测试甲", "246810", device_id="b").status_code == 200
        rep = client_a.get("/api/me")
        assert rep.status_code == 401
        assert rep.json()["error"]["code"] == "SESSION_REPLACED"

        # Device B works, then logs out
        assert client_b.get("/api/me").status_code == 200
        b_cookie = client_b.cookies.get("wl_coach")
        assert b_cookie is not None

        out = client_b.post("/api/auth/coach/logout", headers=CSRF_HEADERS)
        assert out.status_code == 200
        assert out.json() == {"ok": True}

        # Replaying logged-out token returns AUTH_REQUIRED (not SESSION_REPLACED)
        client_b.cookies.set("wl_coach", b_cookie)
        replay = client_b.get("/api/me")
        assert replay.status_code == 401
        assert replay.json()["error"]["code"] == "AUTH_REQUIRED"


def test_concurrent_logins_leave_exactly_one_active_session(demo_env) -> None:
    test_app, _clock, _settings = demo_env
    num_threads = 4
    barrier = threading.Barrier(num_threads)

    def do_login(idx: int) -> tuple[int, str | None]:
        with TestClient(test_app) as client:
            barrier.wait()
            resp = _login(client, "13800000001", "测试甲", "246810", device_id=f"conc-{idx}")
            return resp.status_code, resp.cookies.get("wl_coach")

    with ThreadPoolExecutor(max_workers=num_threads) as pool:
        results = list(pool.map(do_login, range(num_threads)))

    assert all(status == 200 and token for status, token in results)

    with _db_session(test_app) as db:
        coach_a = db.scalar(select(Coach).where(Coach.name == "测试甲"))
        assert coach_a is not None
        active_sessions = db.scalars(
            select(AuthSession).where(
                AuthSession.coach_id == coach_a.id,
                AuthSession.revoked_at.is_(None),
            )
        ).all()
        revoked_sessions = db.scalars(
            select(AuthSession).where(
                AuthSession.coach_id == coach_a.id,
                AuthSession.revoked_at.is_not(None),
            )
        ).all()
        assert len(active_sessions) == 1
        assert len(revoked_sessions) == num_threads - 1
        assert all(s.revoke_reason == "replaced" for s in revoked_sessions)

    # Exactly 1 token works on /api/me; the remaining tokens get SESSION_REPLACED
    ok_count = 0
    replaced_count = 0
    for _status, token in results:
        assert token is not None
        with TestClient(test_app) as probe:
            probe.cookies.set("wl_coach", token)
            r = probe.get("/api/me")
        if r.status_code == 200:
            ok_count += 1
        else:
            assert r.status_code == 401
            assert r.json()["error"]["code"] == "SESSION_REPLACED"
            replaced_count += 1
    assert ok_count == 1
    assert replaced_count == num_threads - 1


def test_session_creation_retries_once_on_unique_index_integrity_error(
    demo_env,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    test_app, clock, settings = demo_env

    with _db_session(test_app) as db:
        coach_a = db.scalar(select(Coach).where(Coach.name == "测试甲"))
        assert coach_a is not None
        real_commit = db.commit
        call_count = 0

        def flaky_commit() -> None:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise IntegrityError(
                    "INSERT INTO sessions ...",
                    {},
                    Exception('duplicate key value violates unique constraint "sessions_one_per_coach"'),
                )
            real_commit()

        monkeypatch.setattr(db, "commit", flaky_commit)
        coach, session_obj, token = auth_service._create_coach_session_with_retry(
            db,
            coach_id=coach_a.id,
            phone_digest=compute_phone_hmac("13800000001", settings.phone_hmac_key),
            device_id="retry-test",
            client_ip="127.0.0.1",
            user_agent="pytest",
            now=clock.now(),
        )
        assert call_count == 2
        assert coach.id == coach_a.id
        assert session_obj.coach_id == coach_a.id
        assert len(token) >= 40


def test_pin_must_change_blocks_other_coach_routes_until_changed(demo_env) -> None:
    test_app, _clock, _settings = demo_env

    with TestClient(test_app) as client:
        # Login as 测试丙 (pin_must_change=True)
        login_resp = _login(client, "13800000003", "测试丙", "135790")
        assert login_resp.status_code == 200
        assert login_resp.json()["must_change_pin"] is True

        # /api/me is allowed before PIN change (R-02)
        me_before = client.get("/api/me")
        assert me_before.status_code == 200
        assert me_before.json()["must_change_pin"] is True

        # Other coach routes using require_coach return 403 PIN_CHANGE_REQUIRED
        blocked = client.get("/api/_test/coach-protected")
        assert blocked.status_code == 403
        assert blocked.json()["error"]["code"] == "PIN_CHANGE_REQUIRED"

        # Change PIN succeeds and preserves session
        chg = client.post(
            "/api/auth/coach/pin",
            json={"old_pin": "135790", "new_pin": "864209"},
            headers=CSRF_HEADERS,
        )
        assert chg.status_code == 200
        assert chg.json() == {"ok": True}

        # Now /api/me reports must_change_pin=False and protected route succeeds
        me_after = client.get("/api/me")
        assert me_after.status_code == 200
        assert me_after.json()["must_change_pin"] is False

        allowed = client.get("/api/_test/coach-protected")
        assert allowed.status_code == 200
        assert allowed.json()["coach_id"] == me_after.json()["coach"]["id"]

    # Also confirm logout is permitted while pin_must_change=True (R-02)
    with _db_session(test_app) as db:
        coach_c = db.scalar(select(Coach).where(Coach.name == "测试丙"))
        assert coach_c is not None
        coach_c.pin_must_change = True
        db.commit()

    with TestClient(test_app) as client2:
        assert _login(client2, "13800000003", "测试丙", "864209").status_code == 200
        assert client2.get("/api/_test/coach-protected").status_code == 403
        out = client2.post("/api/auth/coach/logout", headers=CSRF_HEADERS)
        assert out.status_code == 200
        assert out.json() == {"ok": True}


@pytest.mark.parametrize(
    "bad_pin",
    [
        "111111",
        "000000",
        "999999",
        "123456",
        "654321",
        "135790",  # same as old_pin
        "12345",   # too short
        "1234567", # too long
        "12345a",  # non-digit
        "１２３４５６",  # non-ASCII fullwidth digits
    ],
)
def test_change_pin_rejects_weak_invalid_or_same_pin(demo_env, bad_pin: str) -> None:
    test_app, _clock, _settings = demo_env

    with TestClient(test_app) as client:
        assert _login(client, "13800000003", "测试丙", "135790").status_code == 200

        resp = client.post(
            "/api/auth/coach/pin",
            json={"old_pin": "135790", "new_pin": bad_pin},
            headers=CSRF_HEADERS,
        )
        assert resp.status_code == 400
        err = resp.json()["error"]
        assert err["code"] == "VALIDATION_FAILED"
        assert err["details"]["fields"][0]["field"] == "new_pin"
        assert bad_pin not in resp.text

        # Wrong old_pin with a valid new_pin returns 401 AUTH_FAILED
        wrong_old = client.post(
            "/api/auth/coach/pin",
            json={"old_pin": "999999", "new_pin": "864209"},
            headers=CSRF_HEADERS,
        )
        assert wrong_old.status_code == 401
        assert wrong_old.json()["error"]["code"] == "AUTH_FAILED"


def test_session_expires_after_7_days_inactivity_and_throttles_last_seen(demo_env) -> None:
    test_app, clock, _settings = demo_env

    with TestClient(test_app) as client:
        assert _login(client, "13800000001", "测试甲", "246810").status_code == 200
        t0 = clock.now()

        # Request 30 seconds later must NOT update last_seen_at (60s throttle)
        clock.advance(seconds=30)
        assert client.get("/api/me").status_code == 200
        with _db_session(test_app) as db:
            sess = db.scalar(select(AuthSession).where(AuthSession.revoked_at.is_(None)))
            assert sess is not None
            assert sess.last_seen_at == t0

        # Request at 60 seconds DOES update last_seen_at and slides expires_at
        clock.advance(seconds=30)
        t_refresh = clock.now()
        assert client.get("/api/me").status_code == 200
        with _db_session(test_app) as db:
            sess = db.scalar(select(AuthSession).where(AuthSession.revoked_at.is_(None)))
            assert sess is not None
            assert sess.last_seen_at == t_refresh
            assert sess.expires_at == t_refresh + timedelta(days=7)

        # Active again at 6 days 23 hours -> still valid, slides window forward
        clock.advance(days=6, hours=23)
        t_slide = clock.now()
        assert client.get("/api/me").status_code == 200
        with _db_session(test_app) as db:
            sess = db.scalar(select(AuthSession).where(AuthSession.revoked_at.is_(None)))
            assert sess is not None
            assert sess.last_seen_at == t_slide

        # Idle for 7 full days -> session expired with 401 AUTH_REQUIRED
        clock.advance(days=7)
        expired = client.get("/api/me")
        assert expired.status_code == 401
        assert expired.json()["error"]["code"] == "AUTH_REQUIRED"


@pytest.mark.anyio
async def test_ip_rate_limit_blocks_after_60_failures_and_recovers_after_15_minutes(demo_env) -> None:
    test_app, clock, settings = demo_env
    blocked_ip = "203.0.113.42"
    other_ip = "203.0.113.99"

    # Seed 59 failed coach attempts from blocked_ip within the last 15 minutes
    dummy_hash = compute_phone_hmac("13900000000", settings.phone_hmac_key)
    with _db_session(test_app) as db:
        for sec in range(59):
            db.add(
                LoginAttempt(
                    kind="coach",
                    identifier_hash=dummy_hash,
                    ip=blocked_ip,
                    success=False,
                    at=clock.now() - timedelta(seconds=59 - sec),
                )
            )
        db.commit()

    transport = httpx.ASGITransport(app=test_app, client=("127.0.0.1", 50000))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # 60th failure succeeds in being processed as 401 and pushes count to 60
        r60 = await client.post(
            "/api/auth/coach/login",
            json={"phone": "13900000000", "name": "无人", "pin": "000000", "device_id": "x"},
            headers={**CSRF_HEADERS, "X-Forwarded-For": f"{blocked_ip}:51234"},
        )
        assert r60.status_code == 401

        # 61st attempt (even with valid coach credentials!) must be 429 RATE_LIMITED
        r61 = await client.post(
            "/api/auth/coach/login",
            json={"phone": "13800000001", "name": "测试甲", "pin": "246810", "device_id": "x"},
            headers={**CSRF_HEADERS, "X-Forwarded-For": f"{blocked_ip}:51235"},
        )
        assert r61.status_code == 429
        err = r61.json()["error"]
        assert err["code"] == "RATE_LIMITED"
        assert err["details"]["retry_after_sec"] > 0

        # A different IP is unaffected
        r_other = await client.post(
            "/api/auth/coach/login",
            json={"phone": "13800000001", "name": "测试甲", "pin": "246810", "device_id": "x"},
            headers={**CSRF_HEADERS, "X-Forwarded-For": other_ip},
        )
        assert r_other.status_code == 200

        # After 15 minutes pass, blocked_ip can log in again
        clock.advance(minutes=15)
        r_after = await client.post(
            "/api/auth/coach/login",
            json={"phone": "13800000001", "name": "测试甲", "pin": "246810", "device_id": "x"},
            headers={**CSRF_HEADERS, "X-Forwarded-For": blocked_ip},
        )
        assert r_after.status_code == 200


def test_disabled_mid_session_admin_cookie_isolation_and_open_exam_id(demo_env) -> None:
    test_app, clock, _settings = demo_env

    # Admin session token must never work on coach endpoints
    admin_token = generate_session_token()
    with _db_session(test_app) as db:
        admin = db.scalar(select(AdminUser).where(AdminUser.username == "demo_admin"))
        assert admin is not None
        db.add(
            AuthSession(
                token_hash=hash_token(admin_token),
                coach_id=None,
                admin_id=admin.id,
                ip="127.0.0.1",
                created_at=clock.now(),
                last_seen_at=clock.now(),
                expires_at=clock.now() + timedelta(hours=8),
            )
        )
        db.commit()

    with TestClient(test_app) as admin_probe:
        admin_probe.cookies.set("wl_coach", admin_token)
        r_admin_as_coach = admin_probe.get("/api/me")
        assert r_admin_as_coach.status_code == 401
        assert r_admin_as_coach.json()["error"]["code"] == "AUTH_REQUIRED"

    with TestClient(test_app) as client:
        # Coach logs in and has an open exam -> /api/me returns open_exam_id
        assert _login(client, "13800000001", "测试甲", "246810").status_code == 200
        with _db_session(test_app) as db:
            coach_a = db.scalar(select(Coach).where(Coach.name == "测试甲"))
            course = db.scalar(select(Course).where(Course.name == "演示课"))
            assert coach_a is not None and course is not None
            exam = Exam(
                coach_id=coach_a.id,
                course_id=course.id,
                round=1,
                attempt_no=1,
                pass_pct=80,
                reveal_policy="after_pass",
                total_count=4,
                started_at=clock.now(),
                deadline_at=clock.now() + timedelta(minutes=30),
            )
            db.add(exam)
            db.commit()
            expected_exam_id = exam.id

        me_with_exam = client.get("/api/me")
        assert me_with_exam.status_code == 200
        assert me_with_exam.json()["open_exam_id"] == expected_exam_id

        # Disabling coach immediately invalidates existing session (R-07)
        with _db_session(test_app) as db:
            coach_a = db.scalar(select(Coach).where(Coach.name == "测试甲"))
            assert coach_a is not None
            coach_a.status = "disabled"
            db.commit()

        after_disable = client.get("/api/me")
        assert after_disable.status_code == 401
        assert after_disable.json()["error"]["code"] == "AUTH_REQUIRED"


def test_no_plaintext_phone_pin_or_token_in_db_responses_or_logs(
    demo_env,
    caplog: pytest.LogCaptureFixture,
) -> None:
    test_app, _clock, _settings = demo_env
    phone = "13800000003"
    old_pin = "135790"
    new_pin = "864209"

    with caplog.at_level(logging.DEBUG), TestClient(test_app) as client:
        r_login = _login(client, phone, "测试丙", old_pin, device_id="audit-dev")
        assert r_login.status_code == 200
        token = r_login.cookies.get("wl_coach")
        assert token is not None

        r_me = client.get("/api/me")
        assert r_me.status_code == 200

        r_pin = client.post(
            "/api/auth/coach/pin",
            json={"old_pin": old_pin, "new_pin": new_pin},
            headers=CSRF_HEADERS,
        )
        assert r_pin.status_code == 200

        r_out = client.post("/api/auth/coach/logout", headers=CSRF_HEADERS)
        assert r_out.status_code == 200

    # Check responses never expose plaintext phone, PIN, or raw token in JSON body
    for resp in (r_login, r_me, r_pin, r_out):
        for secret in (phone, old_pin, new_pin, token):
            assert secret not in resp.text

    # Check captured logs never contain plaintext phone, PIN, or token
    log_text = "\n".join(rec.getMessage() for rec in caplog.records)
    for secret in (phone, old_pin, new_pin, token):
        assert secret not in log_text

    # Check DB tables never contain plaintext phone, PIN, or token
    with _db_session(test_app) as db:
        for table in ("coaches", "sessions", "login_attempts"):
            for secret in (phone, old_pin, new_pin, token):
                hits = db.scalar(
                    text(f"SELECT count(*) FROM {table} t WHERE t::text LIKE :pat"),
                    {"pat": f"%{secret}%"},
                )
                assert hits == 0, f"Plaintext secret leaked in {table}"
        assert db.scalar(select(func.count(LoginAttempt.id))) == 1
