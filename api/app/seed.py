"""CLI seeding tool: create initial admin (--admin) or reset dev demo data (--demo --reset)."""

from __future__ import annotations

import argparse
import hashlib
import hmac
import os
import secrets
import string
import sys
from datetime import datetime, timezone

from argon2 import PasswordHasher
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.config import Settings, load_settings
from app.db import create_db_engine, create_session_factory
from app.models import (
    ALL_BUSINESS_TABLES,
    AdminUser,
    Coach,
    Course,
    CourseCategory,
    CourseTarget,
    Material,
    Question,
)

DEMO_ADMIN_PASSWORD = "DemoAdmin#2026"
_PASSWORD_HASHER = PasswordHasher()
_SYS_RANDOM = secrets.SystemRandom()

_UPPER = string.ascii_uppercase
_LOWER = string.ascii_lowercase
_DIGITS = string.digits
_SYMBOLS = "!@#$%^&*-_=+"
_ALL_PW_CHARS = _UPPER + _LOWER + _DIGITS + _SYMBOLS


class SeedRefusedError(RuntimeError):
    """Raised when a seed operation is refused by safety policy (e.g. non-dev env)."""


def compute_phone_hmac(phone: str, phone_hmac_key: str) -> bytes:
    """Compute HMAC-SHA256 digest of a phone number for lookup."""
    return hmac.new(
        phone_hmac_key.encode("utf-8"),
        phone.encode("utf-8"),
        hashlib.sha256,
    ).digest()


def encrypt_phone(phone: str, data_enc_key_bytes: bytes) -> bytes:
    """Encrypt a phone number with AES-256-GCM (12-byte random nonce prefix)."""
    nonce = os.urandom(12)
    ciphertext = AESGCM(data_enc_key_bytes).encrypt(nonce, phone.encode("utf-8"), None)
    return nonce + ciphertext


def hash_pin(pin: str, pin_pepper: str) -> str:
    """Hash a 6-digit PIN with HMAC-SHA256(pepper) followed by Argon2id."""
    peppered = hmac.new(
        pin_pepper.encode("utf-8"),
        pin.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return _PASSWORD_HASHER.hash(peppered)


def hash_password(password: str) -> str:
    """Hash an admin password directly with Argon2id."""
    return _PASSWORD_HASHER.hash(password)


def generate_initial_password(length: int = 16) -> str:
    """Generate a high-entropy initial admin password meeting complexity requirements."""
    if length < 12:
        raise ValueError("初始密码长度至少为 12 位")
    chars = [
        secrets.choice(_UPPER),
        secrets.choice(_LOWER),
        secrets.choice(_DIGITS),
        secrets.choice(_SYMBOLS),
        *(secrets.choice(_ALL_PW_CHARS) for _ in range(length - 4)),
    ]
    _SYS_RANDOM.shuffle(chars)
    return "".join(chars)


def create_admin_user(
    settings: Settings,
    username: str,
    display_name: str | None = None,
) -> tuple[AdminUser, str]:
    """Create a top-level admin account with a random initial password."""
    clean_username = username.strip()
    if not clean_username:
        raise ValueError("管理员用户名不能为空")
    clean_display = (display_name or clean_username).strip() or clean_username
    initial_password = generate_initial_password()

    engine = create_db_engine(settings.sqlalchemy_database_url)
    try:
        session_factory = create_session_factory(engine)
        with session_factory() as db:
            admin = AdminUser(
                username=clean_username,
                display_name=clean_display,
                password_hash=hash_password(initial_password),
                must_change_password=True,
                role="admin",
                scope_branch=None,
                scope_team=None,
                active=True,
            )
            db.add(admin)
            db.commit()
            db.refresh(admin)
            return admin, initial_password
    finally:
        engine.dispose()


def _build_coach(
    settings: Settings,
    *,
    staff_no: str,
    name: str,
    phone: str | None,
    branch: str,
    team: str | None,
    board_raw: str,
    board: str,
    pin: str | None,
    pin_must_change: bool,
    status: str = "active",
) -> Coach:
    if phone is not None:
        phone_hmac = compute_phone_hmac(phone, settings.phone_hmac_key)
        phone_enc = encrypt_phone(phone, settings.data_enc_key_bytes)
        phone_last4 = phone[-4:]
    else:
        phone_hmac = None
        phone_enc = None
        phone_last4 = None

    pin_hash = hash_pin(pin, settings.pin_pepper) if pin is not None else None
    return Coach(
        staff_no=staff_no,
        name=name,
        phone_hmac=phone_hmac,
        phone_enc=phone_enc,
        phone_last4=phone_last4,
        branch=branch,
        team=team,
        board_raw=board_raw,
        board=board,
        status=status,
        pin_hash=pin_hash,
        pin_must_change=pin_must_change,
    )


def seed_demo_data(settings: Settings, *, reset: bool) -> dict[str, int]:
    """Reset all 20 business tables and seed deterministic demo data (dev only)."""
    if settings.app_env != "dev":
        raise SeedRefusedError(
            f"仅当 APP_ENV=dev 时允许写入演示数据（当前 APP_ENV={settings.app_env}）"
        )
    if not reset:
        raise SeedRefusedError("写入演示数据会清空业务表，必须显式传入 --reset")

    now = datetime.now(timezone.utc)
    engine = create_db_engine(settings.sqlalchemy_database_url)
    try:
        session_factory = create_session_factory(engine)
        with session_factory() as db:
            # 1. Clear all 20 business tables cleanly (TRUNCATE bypasses audit_logs row trigger)
            truncate_sql = (
                "TRUNCATE TABLE "
                + ", ".join(ALL_BUSINESS_TABLES)
                + " RESTART IDENTITY CASCADE"
            )
            db.execute(text(truncate_sql))

            # 2. Restore the single app_settings row (default_pass_pct remains NULL per D-02)
            db.execute(text("INSERT INTO app_settings DEFAULT VALUES"))

            # 3. Demo admin accounts (password: DemoAdmin#2026, must_change_password=False)
            demo_admin = AdminUser(
                username="demo_admin",
                display_name="演示管理员",
                password_hash=hash_password(DEMO_ADMIN_PASSWORD),
                must_change_password=False,
                role="admin",
                scope_branch=None,
                scope_team=None,
                active=True,
            )
            demo_branch = AdminUser(
                username="demo_branch",
                display_name="演示分校长",
                password_hash=hash_password(DEMO_ADMIN_PASSWORD),
                must_change_password=False,
                role="branch_head",
                scope_branch="一分校",
                scope_team=None,
                active=True,
            )
            demo_team = AdminUser(
                username="demo_team",
                display_name="演示队长",
                password_hash=hash_password(DEMO_ADMIN_PASSWORD),
                must_change_password=False,
                role="team_lead",
                scope_branch="一分校",
                scope_team="1队",
                active=True,
            )
            db.add_all([demo_admin, demo_branch, demo_team])
            db.flush()

            # 4. Demo coaches (5 coaches matching T-02 specification)
            coaches = [
                _build_coach(
                    settings,
                    staff_no="D001",
                    name="测试甲",
                    phone="13800000001",
                    branch="一分校",
                    team="1队",
                    board_raw="单板",
                    board="snowboard",
                    pin="246810",
                    pin_must_change=False,
                    status="active",
                ),
                _build_coach(
                    settings,
                    staff_no="D002",
                    name="测试乙",
                    phone="13800000002",
                    branch="二分校",
                    team="2队",
                    board_raw="双板",
                    board="ski",
                    pin="246810",
                    pin_must_change=False,
                    status="active",
                ),
                _build_coach(
                    settings,
                    staff_no="D003",
                    name="测试丙",
                    phone="13800000003",
                    branch="一分校",
                    team="1队",
                    board_raw="单板",
                    board="snowboard",
                    pin="135790",
                    pin_must_change=True,
                    status="active",
                ),
                _build_coach(
                    settings,
                    staff_no="D004",
                    name="测试丁",
                    phone=None,
                    branch="一分校",
                    team="2队",
                    board_raw="单板",
                    board="snowboard",
                    pin=None,
                    pin_must_change=True,
                    status="active",
                ),
                _build_coach(
                    settings,
                    staff_no="D005",
                    name="测试戊",
                    phone="13800000005",
                    branch="一分校",
                    team="1队",
                    board_raw="单板",
                    board="snowboard",
                    pin="246810",
                    pin_must_change=False,
                    status="disabled",
                ),
            ]
            db.add_all(coaches)
            db.flush()

            # 5. Demo course 「演示课」 + all-staff target + 3 preset categories (R-13)
            course = Course(
                name="演示课",
                sort=1,
                pass_pct=80,
                draw_count=4,
                duration_min=30,
                relearn_mode="linked",
                reveal_policy="after_pass",
                published=True,
                published_at=now,
            )
            db.add(course)
            db.flush()

            db.add(CourseTarget(course_id=course.id, branch=None, team=None, board=None))

            cat_theory = CourseCategory(course_id=course.id, name="教学理论", sort=1, active=True)
            cat_skill = CourseCategory(course_id=course.id, name="滑行技术", sort=2, active=True)
            cat_safety = CourseCategory(course_id=course.id, name="安全规范", sort=3, active=True)
            db.add_all([cat_theory, cat_skill, cat_safety])
            db.flush()

            # 6. Two published doc materials (min_stay_sec=1) in 教学理论 and 安全规范
            materials = [
                Material(
                    course_id=course.id,
                    category_id=cat_theory.id,
                    type="doc",
                    title="教学理论基础要点",
                    sort=1,
                    status="published",
                    min_stay_sec=1,
                    body_html=(
                        "<h2>教学理论基础要点</h2>"
                        "<p>滑雪教学应遵循目标明确、示范清晰、分层练习与及时反馈的教学循环，"
                        "结合学员的视觉、听觉与动觉偏好灵活调整表达方式。</p>"
                    ),
                    published_at=now,
                ),
                Material(
                    course_id=course.id,
                    category_id=cat_safety.id,
                    type="doc",
                    title="雪场教学安全规范",
                    sort=2,
                    status="published",
                    min_stay_sec=1,
                    body_html=(
                        "<h2>雪场教学安全规范</h2>"
                        "<p>开课前须检查学员头盔、护具与雪板固定器状态；滑行中遵守前方优先原则，"
                        "停靠时选择雪道边缘且视野开阔处，确保全过程处于安全可控范围。</p>"
                    ),
                    published_at=now,
                ),
            ]
            db.add_all(materials)
            db.flush()

            # 7. Eight active reviewed questions:
            #    4 in 教学理论 (3 single + 1 multiple), 4 in 安全规范 (3 single + 1 judge)
            #    Total: 6 single, 1 multiple, 1 judge
            questions = [
                Question(
                    course_id=course.id,
                    category_id=cat_theory.id,
                    version=1,
                    type="single",
                    stem="滑雪教学循环中，向学员建立动作表象最直接的环节是哪一项？",
                    options=[
                        {"key": "A", "text": "清晰规范的动作示范"},
                        {"key": "B", "text": "课后书面总结"},
                        {"key": "C", "text": "直接进入高级道滑行"},
                        {"key": "D", "text": "完全由学员自由探索"},
                    ],
                    answer=["A"],
                    analysis="标准、清晰的示范能帮助学员快速形成正确的动作表象。",
                    status="active",
                    source_ref="演示-理论-1",
                    reviewed_by=demo_admin.id,
                    reviewed_at=now,
                ),
                Question(
                    course_id=course.id,
                    category_id=cat_theory.id,
                    version=1,
                    type="single",
                    stem="面对初次接触雪板的零基础学员，教学目标的设定原则应为？",
                    options=[
                        {"key": "A", "text": "一次讲完所有进阶转弯技巧"},
                        {"key": "B", "text": "循序渐进、由简入繁并可达成"},
                        {"key": "C", "text": "仅追求滑行速度提升"},
                        {"key": "D", "text": "忽略热身直接练习换刃"},
                    ],
                    answer=["B"],
                    analysis="零基础教学应循序渐进，确保每一步目标清晰且可达成。",
                    status="active",
                    source_ref="演示-理论-2",
                    reviewed_by=demo_admin.id,
                    reviewed_at=now,
                ),
                Question(
                    course_id=course.id,
                    category_id=cat_theory.id,
                    version=1,
                    type="single",
                    stem="在教学反馈阶段，以下哪种做法更有利于学员巩固动作？",
                    options=[
                        {"key": "A", "text": "一次性指出全部十个问题"},
                        {"key": "B", "text": "只说做得不好但不给改进方法"},
                        {"key": "C", "text": "先肯定亮点，再聚焦一个关键改进点"},
                        {"key": "D", "text": "课后再统一发消息提醒"},
                    ],
                    answer=["C"],
                    analysis="正向鼓励结合单一关键纠错点，能显著提高学员吸收效率。",
                    status="active",
                    source_ref="演示-理论-3",
                    reviewed_by=demo_admin.id,
                    reviewed_at=now,
                ),
                Question(
                    course_id=course.id,
                    category_id=cat_theory.id,
                    version=1,
                    type="multiple",
                    stem="针对儿童学员组织滑雪课程时，以下哪些教学策略是恰当的？",
                    options=[
                        {"key": "A", "text": "采用游戏化情景激发兴趣"},
                        {"key": "B", "text": "控制单次讲解时长，多练少讲"},
                        {"key": "C", "text": "关注体力与保暖，适时安排休息"},
                        {"key": "D", "text": "使用大量专业力学公式进行推导"},
                    ],
                    answer=["A", "B", "C"],
                    analysis="儿童教学应注重趣味性、简短指令和体能保暖，避免抽象枯燥的理论灌输。",
                    status="active",
                    source_ref="演示-理论-4",
                    reviewed_by=demo_admin.id,
                    reviewed_at=now,
                ),
                Question(
                    course_id=course.id,
                    category_id=cat_safety.id,
                    version=1,
                    type="single",
                    stem="雪道滑行中遇到前方滑行速度较慢的雪友时，应遵循哪项通行原则？",
                    options=[
                        {"key": "A", "text": "前方优先，后方主动控制速度并预留安全距离避让"},
                        {"key": "B", "text": "速度快的一方优先通行"},
                        {"key": "C", "text": "在雪道正中急停等待对方让行"},
                        {"key": "D", "text": "贴近对方板尾快速切线超越"},
                    ],
                    answer=["A"],
                    analysis="雪场安全准则明确规定前方优先，后方滑行者负有主动避让责任。",
                    status="active",
                    source_ref="演示-安全-1",
                    reviewed_by=demo_admin.id,
                    reviewed_at=now,
                ),
                Question(
                    course_id=course.id,
                    category_id=cat_safety.id,
                    version=1,
                    type="single",
                    stem="教学过程中需要集合讲解时，最安全的停靠位置是？",
                    options=[
                        {"key": "A", "text": "陡坡坡顶正下方的视觉盲区"},
                        {"key": "B", "text": "雪道边缘、视野开阔且上方可见处"},
                        {"key": "C", "text": "两条雪道交汇处中央"},
                        {"key": "D", "text": "魔毯出口正前方"},
                    ],
                    answer=["B"],
                    analysis="集合停靠必须避开盲区、交汇口和出入口，应选在雪道一侧视野良好处。",
                    status="active",
                    source_ref="演示-安全-2",
                    reviewed_by=demo_admin.id,
                    reviewed_at=now,
                ),
                Question(
                    course_id=course.id,
                    category_id=cat_safety.id,
                    version=1,
                    type="single",
                    stem="开课前教练对学员装备进行安全检查，以下哪项属于必须确认的内容？",
                    options=[
                        {"key": "A", "text": "雪服颜色是否统一"},
                        {"key": "B", "text": "雪镜品牌是否相同"},
                        {"key": "C", "text": "手套是否为新款"},
                        {"key": "D", "text": "头盔卡扣扣紧且固定器锁紧正常"},
                    ],
                    answer=["D"],
                    analysis="头盔佩戴稳固与雪板固定器完好是开课前最关键的基础安全检查项。",
                    status="active",
                    source_ref="演示-安全-3",
                    reviewed_by=demo_admin.id,
                    reviewed_at=now,
                ),
                Question(
                    course_id=course.id,
                    category_id=cat_safety.id,
                    version=1,
                    type="judge",
                    stem="当雪道上发生摔倒事故时，教练应先确认现场环境安全，避免二次碰撞，再评估伤情并按流程呼叫巡逻队。",
                    options=[
                        {"key": "A", "text": "对"},
                        {"key": "B", "text": "错"},
                    ],
                    answer=["A"],
                    analysis="事故处置首先要做好上方警示与防护，防止二次撞击，再开展评估和求助。",
                    status="active",
                    source_ref="演示-安全-4",
                    reviewed_by=demo_admin.id,
                    reviewed_at=now,
                ),
            ]
            db.add_all(questions)
            db.commit()

            return {
                "admins": 3,
                "coaches": len(coaches),
                "courses": 1,
                "categories": 3,
                "materials": len(materials),
                "questions": len(questions),
            }
    finally:
        engine.dispose()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="初始化管理员账号或写入开发环境演示数据")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--admin",
        metavar="USERNAME",
        help="创建一个管理员账号并打印一次性随机初始密码",
    )
    mode.add_argument(
        "--demo",
        action="store_true",
        help="写入演示数据（仅限 APP_ENV=dev，须与 --reset 同用）",
    )
    parser.add_argument(
        "--display-name",
        default=None,
        help="配合 --admin 使用，指定管理员显示姓名（默认同用户名）",
    )
    parser.add_argument(
        "--reset",
        action="store_true",
        help="配合 --demo 使用，清空全部业务表后重新写入演示数据",
    )
    return parser


def main(argv: list[str] | None = None, settings: Settings | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    active_settings = settings or load_settings()

    if args.admin is not None:
        if args.reset:
            print("错误：--reset 不能与 --admin 同时使用。", file=sys.stderr)
            return 1
        try:
            admin, initial_password = create_admin_user(
                active_settings,
                username=args.admin,
                display_name=args.display_name,
            )
        except IntegrityError:
            print(f"错误：管理员用户名已存在：{args.admin}", file=sys.stderr)
            return 1
        except Exception as exc:
            print(f"创建管理员失败：{exc}", file=sys.stderr)
            return 1

        print(
            f"已创建管理员账号：{admin.username}（角色：{admin.role}）\n"
            f"初始密码（仅显示一次，首次登录须修改）：{initial_password}"
        )
        return 0

    if args.demo:
        try:
            counts = seed_demo_data(active_settings, reset=args.reset)
        except SeedRefusedError as exc:
            print(f"拒绝执行：{exc}", file=sys.stderr)
            return 1
        except Exception as exc:
            print(f"写入演示数据失败：{exc}", file=sys.stderr)
            return 1

        print(
            "演示数据写入完成："
            f"后台账号 {counts['admins']} 个，"
            f"教练 {counts['coaches']} 人，"
            f"课程 {counts['courses']} 门，"
            f"类别 {counts['categories']} 个，"
            f"资料 {counts['materials']} 份，"
            f"启用题 {counts['questions']} 道。"
        )
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
