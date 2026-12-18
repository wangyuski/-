"""T-02 tests: migrations, ORM parity, schema constraints, and seed CLI safety."""

from __future__ import annotations

import hashlib
import hmac
import re
import subprocess
from dataclasses import replace

import pytest
from argon2 import PasswordHasher
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import func, inspect, select, text

from app.config import REPO_ROOT, Settings, get_settings
from app.db import Base, create_db_engine, create_session_factory
from app.migrate import MIGRATIONS_DIR, run_migrations
from app.models import (
    ALL_BUSINESS_TABLES,
    AdminUser,
    AppSetting,
    AuditLog,
    Coach,
    Course,
    CourseCategory,
    CourseTarget,
    Material,
    Question,
)
from app.seed import (
    DEMO_ADMIN_PASSWORD,
    compute_phone_hmac,
    main as seed_main,
)

TEST_DB_URL = "postgresql://127.0.0.1/wanlong_test"
_PH = PasswordHasher()


def _test_settings(*, app_env: str = "dev") -> Settings:
    return replace(get_settings(), app_env=app_env, database_url=TEST_DB_URL)


@pytest.fixture(scope="module")
def migrated_test_db() -> str:
    run_migrations(database_url=TEST_DB_URL)
    return TEST_DB_URL


def test_001_init_sql_matches_spec_verbatim() -> None:
    spec_bytes = (REPO_ROOT / "handoff" / "02-SPEC" / "data-model.sql").read_bytes()
    mig_bytes = (MIGRATIONS_DIR / "001_init.sql").read_bytes()
    assert mig_bytes == spec_bytes


def test_migrations_are_idempotent(migrated_test_db: str) -> None:
    # Running migrate repeatedly on an already-migrated DB must succeed and apply nothing new
    applied_again = run_migrations(database_url=migrated_test_db)
    assert applied_again == []

    engine = create_db_engine(migrated_test_db)
    try:
        with engine.connect() as conn:
            rows = conn.execute(text("SELECT filename FROM schema_migrations")).fetchall()
        assert [r[0] for r in rows] == ["001_init.sql"]
    finally:
        engine.dispose()


def test_schema_check_sql_passes(migrated_test_db: str) -> None:
    schema_check = REPO_ROOT / "handoff" / "verify" / "schema_check.sql"
    proc = subprocess.run(
        ["psql", migrated_test_db, "-v", "ON_ERROR_STOP=1", "-f", str(schema_check)],
        capture_output=True,
        text=True,
        check=False,
    )
    combined = proc.stdout + proc.stderr
    assert proc.returncode == 0, combined
    assert combined.count("SCHEMA_CHECK_PASS") == 1


def test_orm_models_match_database_tables_and_columns(migrated_test_db: str) -> None:
    assert len(ALL_BUSINESS_TABLES) == 20
    assert set(Base.metadata.tables.keys()) == set(ALL_BUSINESS_TABLES)

    engine = create_db_engine(migrated_test_db)
    try:
        inspector = inspect(engine)
        db_tables = set(inspector.get_table_names(schema="public"))
        assert set(ALL_BUSINESS_TABLES).issubset(db_tables)

        for table_name in ALL_BUSINESS_TABLES:
            model_table = Base.metadata.tables[table_name]
            db_cols = {col["name"]: col for col in inspector.get_columns(table_name, schema="public")}
            model_cols = {col.name: col for col in model_table.columns}

            assert set(model_cols.keys()) == set(db_cols.keys()), f"Column mismatch on {table_name}"
            for col_name, model_col in model_cols.items():
                assert model_col.nullable == db_cols[col_name]["nullable"], (
                    f"Nullability mismatch on {table_name}.{col_name}"
                )

            db_pk = inspector.get_pk_constraint(table_name, schema="public")["constrained_columns"]
            model_pk = [col.name for col in model_table.primary_key.columns]
            assert model_pk == db_pk, f"PK mismatch on {table_name}"
    finally:
        engine.dispose()


@pytest.mark.parametrize("env_name", ["prod", "test"])
def test_demo_seed_refused_outside_dev(
    migrated_test_db: str,
    env_name: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Seed valid dev data first so we can prove a refused non-dev run doesn't wipe data
    assert seed_main(["--demo", "--reset"], settings=_test_settings(app_env="dev")) == 0
    capsys.readouterr()

    rc = seed_main(["--demo", "--reset"], settings=_test_settings(app_env=env_name))
    captured = capsys.readouterr()
    assert rc == 1
    assert "APP_ENV=dev" in captured.err

    # Also refused without --reset
    rc_no_reset = seed_main(["--demo"], settings=_test_settings(app_env=env_name))
    assert rc_no_reset == 1

    # Verify existing demo data was not modified
    engine = create_db_engine(migrated_test_db)
    try:
        with create_session_factory(engine)() as db:
            assert db.scalar(select(func.count(Coach.id))) == 5
    finally:
        engine.dispose()


def test_demo_seed_requires_reset_flag_in_dev(
    migrated_test_db: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc = seed_main(["--demo"], settings=_test_settings(app_env="dev"))
    captured = capsys.readouterr()
    assert rc == 1
    assert "--reset" in captured.err


def test_demo_seed_populates_expected_data_and_truncates_audit_logs(
    migrated_test_db: str,
) -> None:
    settings = _test_settings(app_env="dev")

    # Insert an audit log row first to prove --demo --reset truncates append-only audit_logs cleanly
    engine = create_db_engine(migrated_test_db)
    try:
        with create_session_factory(engine)() as db:
            db.add(AuditLog(actor_type="system", action="test.before_reset", detail={"ok": True}))
            db.commit()
    finally:
        engine.dispose()

    assert seed_main(["--demo", "--reset"], settings=settings) == 0

    engine = create_db_engine(migrated_test_db)
    try:
        with create_session_factory(engine)() as db:
            # audit_logs truncated; app_settings single row restored with NULL default_pass_pct
            assert db.scalar(select(func.count(AuditLog.id))) == 0
            app_setting = db.scalar(select(AppSetting))
            assert app_setting is not None
            assert app_setting.id is True
            assert app_setting.default_pass_pct is None

            # 3 demo admins
            admins = {a.username: a for a in db.scalars(select(AdminUser)).all()}
            assert set(admins.keys()) == {"demo_admin", "demo_branch", "demo_team"}
            assert admins["demo_admin"].role == "admin"
            assert admins["demo_admin"].scope_branch is None
            assert admins["demo_admin"].scope_team is None
            assert admins["demo_branch"].role == "branch_head"
            assert admins["demo_branch"].scope_branch == "一分校"
            assert admins["demo_branch"].scope_team is None
            assert admins["demo_team"].role == "team_lead"
            assert admins["demo_team"].scope_branch == "一分校"
            assert admins["demo_team"].scope_team == "1队"
            for admin in admins.values():
                assert admin.must_change_password is False
                assert admin.active is True
                assert _PH.verify(admin.password_hash, DEMO_ADMIN_PASSWORD)

            # 5 demo coaches + crypto checks + zero plaintext phone in coaches
            coaches = {c.name: c for c in db.scalars(select(Coach)).all()}
            assert set(coaches.keys()) == {"测试甲", "测试乙", "测试丙", "测试丁", "测试戊"}

            plaintext_hits = db.scalar(
                text(
                    "SELECT count(*) FROM coaches c "
                    "WHERE c::text LIKE '%13800000001%' "
                    "OR c::text LIKE '%13800000002%' "
                    "OR c::text LIKE '%13800000003%' "
                    "OR c::text LIKE '%13800000005%'"
                )
            )
            assert plaintext_hits == 0

            expected_coaches = [
                ("测试甲", "13800000001", "一分校", "1队", "snowboard", "246810", False, "active"),
                ("测试乙", "13800000002", "二分校", "2队", "ski", "246810", False, "active"),
                ("测试丙", "13800000003", "一分校", "1队", "snowboard", "135790", True, "active"),
                ("测试丁", None, "一分校", "2队", "snowboard", None, True, "active"),
                ("测试戊", "13800000005", "一分校", "1队", "snowboard", "246810", False, "disabled"),
            ]
            aesgcm = AESGCM(settings.data_enc_key_bytes)
            for name, phone, branch, team, board, pin, must_chg, status in expected_coaches:
                coach = coaches[name]
                assert coach.branch == branch
                assert coach.team == team
                assert coach.board == board
                assert coach.pin_must_change is must_chg
                assert coach.status == status
                if phone is None:
                    assert coach.phone_hmac is None
                    assert coach.phone_enc is None
                    assert coach.phone_last4 is None
                    assert coach.pin_hash is None
                else:
                    assert coach.phone_hmac == compute_phone_hmac(phone, settings.phone_hmac_key)
                    assert coach.phone_last4 == phone[-4:]
                    assert coach.phone_enc is not None
                    nonce, ct = coach.phone_enc[:12], coach.phone_enc[12:]
                    assert aesgcm.decrypt(nonce, ct, None).decode("utf-8") == phone
                    assert coach.pin_hash is not None
                    assert pin is not None
                    peppered = hmac.new(
                        settings.pin_pepper.encode("utf-8"),
                        pin.encode("utf-8"),
                        hashlib.sha256,
                    ).hexdigest()
                    assert _PH.verify(coach.pin_hash, peppered)

            # Demo course 「演示课」
            course = db.scalar(select(Course).where(Course.name == "演示课"))
            assert course is not None
            assert course.published is True
            assert course.published_at is not None
            assert course.pass_pct == 80
            assert course.draw_count == 4
            assert course.duration_min == 30
            assert course.relearn_mode == "linked"
            assert course.reveal_policy == "after_pass"

            targets = db.scalars(
                select(CourseTarget).where(CourseTarget.course_id == course.id)
            ).all()
            assert len(targets) == 1
            assert targets[0].branch is None
            assert targets[0].team is None
            assert targets[0].board is None

            cats = {
                c.name: c
                for c in db.scalars(
                    select(CourseCategory).where(CourseCategory.course_id == course.id)
                ).all()
            }
            assert set(cats.keys()) == {"教学理论", "滑行技术", "安全规范"}

            mats = db.scalars(
                select(Material).where(Material.course_id == course.id)
            ).all()
            assert len(mats) == 2
            assert {m.category_id for m in mats} == {cats["教学理论"].id, cats["安全规范"].id}
            for mat in mats:
                assert mat.type == "doc"
                assert mat.status == "published"
                assert mat.min_stay_sec == 1
                assert mat.body_html

            questions = db.scalars(
                select(Question).where(Question.course_id == course.id)
            ).all()
            assert len(questions) == 8
            assert all(q.status == "active" for q in questions)
            assert all(q.reviewed_by == admins["demo_admin"].id for q in questions)
            assert all(q.reviewed_at is not None for q in questions)
            assert sum(1 for q in questions if q.category_id == cats["教学理论"].id) == 4
            assert sum(1 for q in questions if q.category_id == cats["安全规范"].id) == 4
            assert sum(1 for q in questions if q.type == "single") == 6
            assert sum(1 for q in questions if q.type == "multiple") == 1
            assert sum(1 for q in questions if q.type == "judge") == 1
    finally:
        engine.dispose()


def test_seed_admin_creates_account_and_prints_password_once(
    migrated_test_db: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings = _test_settings(app_env="dev")
    assert seed_main(["--demo", "--reset"], settings=settings) == 0
    capsys.readouterr()

    rc = seed_main(["--admin", "root_init"], settings=settings)
    out = capsys.readouterr()
    assert rc == 0
    assert "root_init" in out.out

    match = re.search(r"初始密码（仅显示一次，首次登录须修改）：(\S+)", out.out)
    assert match is not None, out.out
    generated_pw = match.group(1)
    assert len(generated_pw) >= 16

    engine = create_db_engine(migrated_test_db)
    try:
        with create_session_factory(engine)() as db:
            admin = db.scalar(select(AdminUser).where(AdminUser.username == "root_init"))
            assert admin is not None
            assert admin.role == "admin"
            assert admin.must_change_password is True
            assert admin.scope_branch is None
            assert admin.scope_team is None
            assert _PH.verify(admin.password_hash, generated_pw)
    finally:
        engine.dispose()

    # Duplicate username must fail cleanly with exit code 1
    rc_dup = seed_main(["--admin", "root_init"], settings=settings)
    dup_out = capsys.readouterr()
    assert rc_dup == 1
    assert "已存在" in dup_out.err
