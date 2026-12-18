"""T-11 tests: HTML sanitization, image upload/serving, admin material CRUD, R-45, video publish & retry."""

from __future__ import annotations

import io
import logging
import re
import secrets
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image, PngImagePlugin
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.main import create_app
from app.migrate import run_migrations
from app.models import AuditLog, Course, CourseCategory, Material, TranscodeJob
from app.seed import DEMO_ADMIN_PASSWORD, seed_demo_data
from app.services import materials as materials_service
from app.services.crypto import encrypt_bytes
from app.services.sanitize import is_safe_img_src, sanitize_html

TEST_DB_URL = "postgresql://127.0.0.1/wanlong_test"
CSRF_HEADERS = {"X-Requested-With": "wanlong"}


class FakeClock:
    def __init__(self, start: datetime | None = None) -> None:
        self.current = start or datetime(2026, 12, 20, 14, 0, 0, tzinfo=timezone.utc)

    def now(self) -> datetime:
        return self.current

    def advance(self, **kwargs: float) -> datetime:
        self.current = self.current + timedelta(**kwargs)
        return self.current


def _test_settings(tmp_path: Path) -> Settings:
    return replace(
        get_settings(),
        app_env="dev",
        database_url=TEST_DB_URL,
        cookie_secure=False,
        upload_dir=tmp_path / "uploads",
        hls_dir=tmp_path / "hls",
        image_dir=tmp_path / "images",
        min_free_gb=15,
    )


@pytest.fixture(scope="module")
def migrated_test_db() -> str:
    run_migrations(database_url=TEST_DB_URL)
    return TEST_DB_URL


@pytest.fixture()
def demo_env(migrated_test_db: str, tmp_path: Path):
    settings = _test_settings(tmp_path)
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
    username: str = "demo_admin",
    password: str = DEMO_ADMIN_PASSWORD,
) -> None:
    res = client.post(
        "/api/auth/admin/login",
        json={"username": username, "password": password},
        headers=CSRF_HEADERS,
    )
    assert res.status_code == 200, res.text


def _get_demo_course_and_cats(app) -> tuple[int, dict[str, int]]:
    with _db_session(app) as db:
        course = db.scalar(select(Course).where(Course.name == "演示课"))
        assert course is not None
        cats = db.scalars(
            select(CourseCategory).where(CourseCategory.course_id == course.id)
        ).all()
        return course.id, {c.name: c.id for c in cats}


def _make_image_bytes(
    fmt: str,
    *,
    size: tuple[int, int] = (32, 24),
    color: tuple[int, int, int] = (20, 120, 220),
    png_text: dict[str, str] | None = None,
    trailing: bytes = b"",
) -> bytes:
    buf = io.BytesIO()
    img = Image.new("RGB", size, color=color)
    try:
        if fmt == "PNG" and png_text:
            pnginfo = PngImagePlugin.PngInfo()
            for k, v in png_text.items():
                pnginfo.add_text(k, v)
            img.save(buf, format="PNG", pnginfo=pnginfo)
        else:
            img.save(buf, format=fmt)
    finally:
        img.close()
    return buf.getvalue() + trailing


def _create_ready_video_material(
    app,
    settings: Settings,
    *,
    course_id: int,
    category_id: int,
    title: str,
    now: datetime,
    create_720p: bool = True,
    create_540p: bool = True,
    status_val: str = "ready",
) -> tuple[int, Path]:
    rel_source = f"originals/{course_id}/{secrets.token_hex(8)}.mp4"
    source_file = settings.upload_dir / rel_source
    source_file.parent.mkdir(parents=True, exist_ok=True)
    source_file.write_bytes(b"fake-mp4-source-payload")

    hls_rel = f"{course_id}/{secrets.token_hex(16)}"
    hls_base = settings.hls_dir / hls_rel
    if create_720p:
        (hls_base / "720p").mkdir(parents=True, exist_ok=True)
        (hls_base / "720p" / "index.m3u8").write_text("#EXTM3U\n#EXT-X-ENDLIST\n", encoding="utf-8")
    if create_540p:
        (hls_base / "540p").mkdir(parents=True, exist_ok=True)
        (hls_base / "540p" / "index.m3u8").write_text("#EXTM3U\n#EXT-X-ENDLIST\n", encoding="utf-8")

    key_enc = encrypt_bytes(b"\x11" * 16, settings.data_enc_key_bytes)

    with _db_session(app) as db:
        mat = Material(
            course_id=course_id,
            category_id=category_id,
            type="video",
            title=title,
            sort=10,
            status=status_val,
            required_pct=95,
            min_stay_sec=30,
            duration_sec=Decimal("120.000"),
            body_html=None,
            source_path=rel_source,
            hls_dir=hls_rel if status_val in ("ready", "published", "archived") else None,
            hls_key_enc=key_enc if status_val in ("ready", "published", "archived") else None,
            published_at=now if status_val == "published" else None,
            created_at=now,
            updated_at=now,
        )
        db.add(mat)
        db.flush()
        job = TranscodeJob(
            material_id=mat.id,
            status="done" if status_val in ("ready", "published", "archived") else status_val,
            attempt=1 if status_val != "failed" else 3,
            error="ffmpeg exited 1" if status_val == "failed" else None,
            queued_at=now,
            finished_at=now if status_val in ("ready", "failed", "published", "archived") else None,
        )
        db.add(job)
        db.commit()
        return mat.id, source_file


# ==================== 1. HTML Whitelist Sanitization ====================


def test_sanitize_html_strips_scripts_events_and_external_images():
    """Required test: <script>, onerror, style, svg, iframe, and external/invalid img are stripped."""
    raw = (
        "<h2>章节标题</h2>"
        "<p style='color:red' onclick='steal()'>正常<strong>加粗</strong>与<em>斜体</em></p>"
        "<ul><li>条目1</li><li>条目2</li></ul>"
        "<table><thead><tr><th colspan='2'>表头</th></tr></thead>"
        "<tbody><tr><td>A</td><td>B</td></tr></tbody></table>"
        "<script>alert('xss')</script>"
        "<style>body{display:none}</style>"
        "<iframe src='https://evil.example/frame'></iframe>"
        "<svg onload='alert(1)'><script>evil()</script>svg-text</svg>"
        "<object data='evil.swf'>obj</object><embed src='evil.swf'>"
        "<img src=x onerror=y>"
        "<img src='https://evil.example/pic.png' alt='ext'>"
        "<img src='//evil.example/proto.png'>"
        "<img src='data:image/png;base64,AAAA'>"
        "<img src='javascript:alert(1)'>"
        "<img src='/img/../secret.png'>"
        "<img src='/img//double.png'>"
        "<img src='/img/.hidden.png'>"
        "<img src='/img/0123456789abcdef0123456789abcdef.png' alt='雪道示意图' onload='hack()'>"
    )
    cleaned = sanitize_html(raw)

    # Whitelisted structure preserved
    assert "<h2>章节标题</h2>" in cleaned
    assert "<p>正常<strong>加粗</strong>与<em>斜体</em></p>" in cleaned
    assert "<ul><li>条目1</li><li>条目2</li></ul>" in cleaned
    assert '<th colspan="2">表头</th>' in cleaned
    assert "<td>A</td><td>B</td>" in cleaned
    assert '<img src="/img/0123456789abcdef0123456789abcdef.png" alt="雪道示意图">' in cleaned

    # All dangerous content & attributes stripped
    lowered = cleaned.lower()
    for forbidden in (
        "script",
        "alert",
        "onerror",
        "onload",
        "onclick",
        "style",
        "iframe",
        "svg",
        "object",
        "embed",
        "evil.example",
        "javascript:",
        "data:image",
        "secret.png",
        "double.png",
        "hidden.png",
        "svg-text",
    ):
        assert forbidden not in lowered, f"Forbidden token {forbidden!r} leaked into: {cleaned}"

    # Only the single valid same-origin /img/ tag remains
    assert lowered.count("<img") == 1


def test_is_safe_img_src_validation():
    assert is_safe_img_src("/img/abc123.png") is True
    assert is_safe_img_src("/img/sub/abc_1-2.webp") is True
    assert is_safe_img_src("") is False
    assert is_safe_img_src(None) is False
    assert is_safe_img_src("/img/") is False
    assert is_safe_img_src("https://example.com/img/a.png") is False
    assert is_safe_img_src("//example.com/img/a.png") is False
    assert is_safe_img_src("/img/../a.png") is False
    assert is_safe_img_src("/img//a.png") is False
    assert is_safe_img_src("/img/.env") is False
    assert is_safe_img_src("/other/a.png") is False


# ==================== 2. Image Upload & Serving ====================


def test_image_upload_reencodes_valid_formats_and_rejects_svg_and_oversized(demo_env):
    """JPEG/PNG/WebP are content-detected, re-encoded (metadata stripped), served via /img/; SVG & >5MB rejected."""
    app, _, settings = demo_env

    with TestClient(app) as client:
        _admin_login(client)

        # 1. PNG with tEXt metadata & trailing payload -> re-encoded cleanly without payload
        marker = b"SECRET_PAYLOAD_SHOULD_BE_STRIPPED"
        png_bytes = _make_image_bytes(
            "PNG",
            png_text={"Comment": marker.decode()},
            trailing=marker,
        )
        res_png = client.post(
            "/api/admin/images",
            files={"file": ("photo.png", png_bytes, "image/png")},
            headers=CSRF_HEADERS,
        )
        assert res_png.status_code == 201, res_png.text
        png_url = res_png.json()["url"]
        assert re.fullmatch(r"/img/[0-9a-f]{32}\.png", png_url)

        saved_png = settings.image_dir / Path(png_url).name
        assert saved_png.is_file()
        saved_png_bytes = saved_png.read_bytes()
        assert marker not in saved_png_bytes

        # Serve PNG via /img/{filename}
        get_png = client.get(png_url)
        assert get_png.status_code == 200
        assert get_png.headers["content-type"] == "image/png"
        assert get_png.headers["x-content-type-options"] == "nosniff"
        with Image.open(io.BytesIO(get_png.content)) as decoded:
            assert decoded.format == "PNG"
            assert decoded.size == (32, 24)

        # 2. JPEG & WebP (even when client sends mismatched filename/content-type!)
        jpg_bytes = _make_image_bytes("JPEG")
        res_jpg = client.post(
            "/api/admin/images",
            files={"file": ("weird.png", jpg_bytes, "application/octet-stream")},
            headers=CSRF_HEADERS,
        )
        assert res_jpg.status_code == 201, res_jpg.text
        jpg_url = res_jpg.json()["url"]
        assert re.fullmatch(r"/img/[0-9a-f]{32}\.jpg", jpg_url)
        get_jpg = client.get(jpg_url)
        assert get_jpg.status_code == 200
        assert get_jpg.headers["content-type"] == "image/jpeg"
        assert get_jpg.headers["x-content-type-options"] == "nosniff"

        webp_bytes = _make_image_bytes("WEBP")
        res_webp = client.post(
            "/api/admin/images",
            files={"file": ("anim.webp", webp_bytes, "image/webp")},
            headers=CSRF_HEADERS,
        )
        assert res_webp.status_code == 201, res_webp.text
        webp_url = res_webp.json()["url"]
        assert re.fullmatch(r"/img/[0-9a-f]{32}\.webp", webp_url)
        get_webp = client.get(webp_url)
        assert get_webp.status_code == 200
        assert get_webp.headers["content-type"] == "image/webp"

        before_files = set(settings.image_dir.iterdir())

        # 3. SVG rejected (both .svg and disguised .png)
        svg_payload = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
        for fname, ctype in [("icon.svg", "image/svg+xml"), ("fake.png", "image/png")]:
            res_svg = client.post(
                "/api/admin/images",
                files={"file": (fname, svg_payload, ctype)},
                headers=CSRF_HEADERS,
            )
            assert res_svg.status_code == 400
            assert res_svg.json()["error"]["code"] == "VALIDATION_FAILED"

        # 4. HTML & GIF rejected
        res_html = client.post(
            "/api/admin/images",
            files={"file": ("x.jpg", b"<html><script>1</script></html>", "image/jpeg")},
            headers=CSRF_HEADERS,
        )
        assert res_html.status_code == 400
        assert res_html.json()["error"]["code"] == "VALIDATION_FAILED"

        gif_bytes = _make_image_bytes("GIF")
        res_gif = client.post(
            "/api/admin/images",
            files={"file": ("x.gif", gif_bytes, "image/gif")},
            headers=CSRF_HEADERS,
        )
        assert res_gif.status_code == 400
        assert res_gif.json()["error"]["code"] == "VALIDATION_FAILED"

        # 5. Oversized (> 5 MiB) -> 413 FILE_TOO_LARGE
        oversized = b"\xff" * (5 * 1024 * 1024 + 1)
        res_big = client.post(
            "/api/admin/images",
            files={"file": ("huge.jpg", oversized, "image/jpeg")},
            headers=CSRF_HEADERS,
        )
        assert res_big.status_code == 413
        assert res_big.json()["error"]["code"] == "FILE_TOO_LARGE"

        # No rejected uploads leaked onto disk
        assert set(settings.image_dir.iterdir()) == before_files

        # 6. Path traversal / non-image names on /img/{filename} -> 404
        assert client.get("/img/nonexistent.png").status_code == 404
        assert client.get("/img/test.svg").status_code == 404
        assert client.get("/img/..%2Fsecret.png").status_code == 404


# ==================== 3. Doc Material CRUD, List & Role Access ====================


def test_doc_material_crud_sanitization_and_category_validation(demo_env):
    """Create doc sanitizes HTML, requires active course category, supports list/filter/update & audit."""
    app, _, _ = demo_env
    course_id, cats = _get_demo_course_and_cats(app)

    with TestClient(app) as client:
        _admin_login(client)

        # Missing category_id -> 400 VALIDATION_FAILED
        res_missing = client.post(
            "/api/admin/materials",
            json={"course_id": course_id, "title": "缺类别", "body_html": "<p>x</p>"},
            headers=CSRF_HEADERS,
        )
        assert res_missing.status_code == 400
        assert res_missing.json()["error"]["code"] == "VALIDATION_FAILED"

        # Deactivate 滑行技术 -> creating material in inactive category must fail
        res_deact = client.patch(
            f"/api/admin/categories/{cats['滑行技术']}",
            json={"active": False},
            headers=CSRF_HEADERS,
        )
        assert res_deact.status_code == 200

        res_inactive = client.post(
            "/api/admin/materials",
            json={
                "course_id": course_id,
                "category_id": cats["滑行技术"],
                "title": "停用类别图文",
                "body_html": "<p>ok</p>",
            },
            headers=CSRF_HEADERS,
        )
        assert res_inactive.status_code == 400
        assert res_inactive.json()["error"]["code"] == "VALIDATION_FAILED"

        # Re-activate 滑行技术
        assert (
            client.patch(
                f"/api/admin/categories/{cats['滑行技术']}",
                json={"active": True},
                headers=CSRF_HEADERS,
            ).status_code
            == 200
        )

        # Create doc with XSS payload + external img + safe /img/
        res_create = client.post(
            "/api/admin/materials",
            json={
                "course_id": course_id,
                "category_id": cats["滑行技术"],
                "title": "清洗测试",
                "body_html": (
                    "<p>好</p><script>x</script>"
                    "<img src=x onerror=y>"
                    "<img src='https://evil.example/a.png'>"
                    "<img src='/img/valid123.png' alt='图'>"
                ),
                "min_stay_sec": 15,
            },
            headers=CSRF_HEADERS,
        )
        assert res_create.status_code == 201, res_create.text
        created = res_create.json()
        assert created["type"] == "doc"
        assert created["status"] == "ready"
        assert created["min_stay_sec"] == 15
        assert created["category_name"] == "滑行技术"
        assert "script" not in created["body_html"].lower()
        assert "onerror" not in created["body_html"].lower()
        assert "evil.example" not in created["body_html"].lower()
        assert "/img/valid123.png" in created["body_html"]
        mat_id = created["id"]

        # List with filters
        res_list = client.get(
            "/api/admin/materials",
            params={"course_id": course_id, "category_id": cats["滑行技术"], "status": "ready"},
        )
        assert res_list.status_code == 200
        body = res_list.json()
        assert body["total"] == 1
        assert body["items"][0]["id"] == mat_id
        assert body["items"][0]["job"] is None

        # PATCH re-sanitizes body_html and updates sort/min_stay_sec/required_pct
        res_patch = client.patch(
            f"/api/admin/materials/{mat_id}",
            json={
                "title": "清洗测试-更新",
                "sort": 5,
                "min_stay_sec": 20,
                "required_pct": 90,
                "body_html": "<p>新正文</p><script>boom()</script><img src='http://bad.com/a.jpg'>",
            },
            headers=CSRF_HEADERS,
        )
        assert res_patch.status_code == 200, res_patch.text
        updated = res_patch.json()
        assert updated["title"] == "清洗测试-更新"
        assert updated["sort"] == 5
        assert updated["min_stay_sec"] == 20
        assert updated["required_pct"] == 90
        assert updated["body_html"] == "<p>新正文</p>"

        # Verify audit logs written for create and update
        with _db_session(app) as db:
            actions = list(
                db.scalars(
                    select(AuditLog.action)
                    .where(AuditLog.target_type == "material", AuditLog.target_id == str(mat_id))
                    .order_by(AuditLog.id.asc())
                ).all()
            )
            assert actions == ["material.create", "material.update"]


def test_non_admin_roles_forbidden_on_materials_and_images(demo_env):
    """branch_head and team_lead receive 403 FORBIDDEN on admin materials & images endpoints."""
    app, _, _ = demo_env

    for username in ("demo_branch", "demo_team"):
        with TestClient(app) as client:
            _admin_login(client, username)
            assert client.get("/api/admin/materials").status_code == 403
            res_img = client.post(
                "/api/admin/images",
                files={"file": ("a.png", _make_image_bytes("PNG"), "image/png")},
                headers=CSRF_HEADERS,
            )
            assert res_img.status_code == 403


# ==================== 4. R-45 Archive & Category Change ====================


def test_archive_and_category_change_enforce_r45_publish_blockers(demo_env):
    """Required test: archiving or moving the last published material of a referenced category is rejected (409)."""
    app, _, _ = demo_env
    course_id, cats = _get_demo_course_and_cats(app)

    with _db_session(app) as db:
        theory_doc = db.scalar(
            select(Material).where(
                Material.course_id == course_id,
                Material.category_id == cats["教学理论"],
                Material.status == "published",
            )
        )
        assert theory_doc is not None
        theory_doc_id = theory_doc.id

    with TestClient(app) as client:
        _admin_login(client)

        # 1. Archiving the sole published material of 教学理论 (which has 4 active questions) -> 409 COURSE_RULE_VIOLATED
        res_arch = client.post(
            f"/api/admin/materials/{theory_doc_id}/archive",
            headers=CSRF_HEADERS,
        )
        assert res_arch.status_code == 409
        assert res_arch.json()["error"]["code"] == "COURSE_RULE_VIOLATED"
        assert "CATEGORY_WITHOUT_MATERIAL" in res_arch.json()["error"]["details"]["reasons"]

        # Verify status rolled back to published
        assert client.get(f"/api/admin/materials/{theory_doc_id}").json()["status"] == "published"

        # 2. Moving the sole published material of 教学理论 to 滑行技术 -> 409 COURSE_RULE_VIOLATED
        res_move = client.patch(
            f"/api/admin/materials/{theory_doc_id}",
            json={"category_id": cats["滑行技术"]},
            headers=CSRF_HEADERS,
        )
        assert res_move.status_code == 409
        assert res_move.json()["error"]["code"] == "COURSE_RULE_VIOLATED"
        assert "CATEGORY_WITHOUT_MATERIAL" in res_move.json()["error"]["details"]["reasons"]

        # Verify category_id rolled back
        assert (
            client.get(f"/api/admin/materials/{theory_doc_id}").json()["category_id"]
            == cats["教学理论"]
        )

        # 3. Create & publish a second material in 教学理论 -> now archiving the first succeeds!
        res_doc2 = client.post(
            "/api/admin/materials",
            json={
                "course_id": course_id,
                "category_id": cats["教学理论"],
                "title": "教学理论补充",
                "body_html": "<p>补充内容</p>",
            },
            headers=CSRF_HEADERS,
        )
        assert res_doc2.status_code == 201
        doc2_id = res_doc2.json()["id"]

        # Archiving a 'ready' doc -> 409 INVALID_STATE
        res_bad_arch = client.post(
            f"/api/admin/materials/{doc2_id}/archive",
            headers=CSRF_HEADERS,
        )
        assert res_bad_arch.status_code == 409
        assert res_bad_arch.json()["error"]["code"] == "INVALID_STATE"

        # Publish doc2 -> 200
        res_pub2 = client.post(
            f"/api/admin/materials/{doc2_id}/publish",
            headers=CSRF_HEADERS,
        )
        assert res_pub2.status_code == 200
        assert res_pub2.json()["status"] == "published"

        # Now archive original theory_doc -> 200!
        res_arch_ok = client.post(
            f"/api/admin/materials/{theory_doc_id}/archive",
            headers=CSRF_HEADERS,
        )
        assert res_arch_ok.status_code == 200
        assert res_arch_ok.json()["status"] == "archived"

        # Re-publish archived doc -> 200!
        res_repub = client.post(
            f"/api/admin/materials/{theory_doc_id}/publish",
            headers=CSRF_HEADERS,
        )
        assert res_repub.status_code == 200
        assert res_repub.json()["status"] == "published"

        # Publishing an already-published doc -> 409 INVALID_STATE
        res_pub_again = client.post(
            f"/api/admin/materials/{theory_doc_id}/publish",
            headers=CSRF_HEADERS,
        )
        assert res_pub_again.status_code == 409
        assert res_pub_again.json()["error"]["code"] == "INVALID_STATE"


# ==================== 5. Video Publish, HLS Verification & Source Deletion ====================


def test_publish_video_requires_both_hls_renditions_and_deletes_source_after_commit(
    demo_env,
    monkeypatch: pytest.MonkeyPatch,
):
    """Required test: video publish verifies both 720p & 540p, commits first, then deletes source & clears source_path."""
    app, clock, settings = demo_env
    course_id, cats = _get_demo_course_and_cats(app)

    # Case A: Missing 540p rendition -> 409 INVALID_STATE, source file untouched
    vid_missing_id, src_missing = _create_ready_video_material(
        app,
        settings,
        course_id=course_id,
        category_id=cats["滑行技术"],
        title="缺540p视频",
        now=clock.now(),
        create_720p=True,
        create_540p=False,
    )

    # Case B: Both 720p & 540p exist -> publish commits first, then deletes source file & clears source_path
    vid_ok_id, src_ok = _create_ready_video_material(
        app,
        settings,
        course_id=course_id,
        category_id=cats["滑行技术"],
        title="完整转码视频",
        now=clock.now(),
        create_720p=True,
        create_540p=True,
    )

    with TestClient(app) as client:
        _admin_login(client)

        # Case A rejected
        res_missing = client.post(
            f"/api/admin/materials/{vid_missing_id}/publish",
            headers=CSRF_HEADERS,
        )
        assert res_missing.status_code == 409
        assert res_missing.json()["error"]["code"] == "INVALID_STATE"
        assert src_missing.exists()
        with _db_session(app) as db:
            m_missing = db.scalar(select(Material).where(Material.id == vid_missing_id))
            assert m_missing is not None
            assert m_missing.status == "ready"
            assert m_missing.source_path is not None

        # Spy on delete_video_source_file to prove DB transaction was ALREADY committed before unlink
        commit_observed_before_delete: list[tuple[str, str | None]] = []
        real_delete = materials_service.delete_video_source_file

        def _spy_delete(path: Path) -> bool:
            # Query via a completely fresh session -> only sees committed DB state!
            with _db_session(app) as verify_db:
                row = verify_db.scalar(select(Material).where(Material.id == vid_ok_id))
                assert row is not None
                commit_observed_before_delete.append((row.status, row.source_path))
            return real_delete(path)

        monkeypatch.setattr(materials_service, "delete_video_source_file", _spy_delete)

        # Case B succeeds
        assert src_ok.exists()
        res_ok = client.post(
            f"/api/admin/materials/{vid_ok_id}/publish",
            headers=CSRF_HEADERS,
        )
        assert res_ok.status_code == 200, res_ok.text
        assert res_ok.json()["status"] == "published"
        assert res_ok.json()["published_at"] is not None

        # Commit happened BEFORE delete_video_source_file was invoked
        assert commit_observed_before_delete == [("published", None)]

        # Source file deleted and DB source_path is NULL
        assert not src_ok.exists()
        with _db_session(app) as db:
            m_ok = db.scalar(select(Material).where(Material.id == vid_ok_id))
            assert m_ok is not None
            assert m_ok.status == "published"
            assert m_ok.source_path is None

            audit = db.scalar(
                select(AuditLog).where(
                    AuditLog.action == "material.publish",
                    AuditLog.target_id == str(vid_ok_id),
                )
            )
            assert audit is not None
            assert audit.detail["source_cleared"] is True


def test_publish_video_source_delete_failure_logs_without_rollback(
    demo_env,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    """If unlinking source file fails after commit, log error for cleanup retry and keep published state."""
    app, clock, settings = demo_env
    course_id, cats = _get_demo_course_and_cats(app)

    vid_id, src_file = _create_ready_video_material(
        app,
        settings,
        course_id=course_id,
        category_id=cats["滑行技术"],
        title="删原片失败测试",
        now=clock.now(),
        create_720p=True,
        create_540p=True,
    )

    real_unlink = Path.unlink

    def _failing_unlink(self: Path, missing_ok: bool = False) -> None:
        if self == src_file:
            raise PermissionError("simulated Windows file lock")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", _failing_unlink)

    with TestClient(app) as client:
        _admin_login(client)
        with caplog.at_level(logging.ERROR, logger="app.services.materials"):
            res = client.post(
                f"/api/admin/materials/{vid_id}/publish",
                headers=CSRF_HEADERS,
            )

    assert res.status_code == 200
    assert res.json()["status"] == "published"
    assert any("Failed to delete original video source file" in rec.message for rec in caplog.records)

    # DB state remains published & source_path cleared (not rolled back)
    with _db_session(app) as db:
        mat = db.scalar(select(Material).where(Material.id == vid_id))
        assert mat is not None
        assert mat.status == "published"
        assert mat.source_path is None


def test_publish_video_commit_failure_does_not_delete_source_file(
    demo_env,
    monkeypatch: pytest.MonkeyPatch,
):
    """If DB commit fails during publish, the original video file MUST remain untouched on disk."""
    app, clock, settings = demo_env
    course_id, cats = _get_demo_course_and_cats(app)

    vid_id, src_file = _create_ready_video_material(
        app,
        settings,
        course_id=course_id,
        category_id=cats["滑行技术"],
        title="提交失败不删原片",
        now=clock.now(),
        create_720p=True,
        create_540p=True,
    )

    with _db_session(app) as db:
        def _boom_commit() -> None:
            raise RuntimeError("simulated DB commit failure")

        monkeypatch.setattr(db, "commit", _boom_commit)
        with pytest.raises(RuntimeError, match="simulated DB commit failure"):
            materials_service.publish_material(
                db,
                settings=settings,
                material_id=vid_id,
                admin_id=1,
                client_ip="127.0.0.1",
                now=clock.now(),
            )
        db.rollback()

    assert src_file.exists()
    with _db_session(app) as db:
        mat = db.scalar(select(Material).where(Material.id == vid_id))
        assert mat is not None
        assert mat.status == "ready"
        assert mat.source_path is not None


# ==================== 6. Video Retry & Video-only Guard ====================


def test_retry_failed_video_creates_new_job_and_audits(demo_env):
    """Retrying a failed video transitions failed -> queued with a brand-new TranscodeJob."""
    app, clock, settings = demo_env
    course_id, cats = _get_demo_course_and_cats(app)

    vid_id, _ = _create_ready_video_material(
        app,
        settings,
        course_id=course_id,
        category_id=cats["滑行技术"],
        title="失败视频重试",
        now=clock.now(),
        create_720p=False,
        create_540p=False,
        status_val="failed",
    )

    with TestClient(app) as client:
        _admin_login(client)

        # Updating body_html on a video material is rejected
        res_bad_patch = client.patch(
            f"/api/admin/materials/{vid_id}",
            json={"body_html": "<p>nope</p>"},
            headers=CSRF_HEADERS,
        )
        assert res_bad_patch.status_code == 400
        assert res_bad_patch.json()["error"]["code"] == "VALIDATION_FAILED"

        # List shows failed job details
        res_list = client.get("/api/admin/materials", params={"status": "failed"})
        assert res_list.status_code == 200
        assert res_list.json()["total"] == 1
        assert res_list.json()["items"][0]["job"] == {
            "status": "failed",
            "attempt": 3,
            "error": "ffmpeg exited 1",
        }

        # Retry transitions failed -> queued and creates a new job
        res_retry = client.post(
            f"/api/admin/materials/{vid_id}/retry",
            headers=CSRF_HEADERS,
        )
        assert res_retry.status_code == 200, res_retry.text
        retried = res_retry.json()
        assert retried["status"] == "queued"
        assert retried["job"] == {"status": "queued", "attempt": 0, "error": None}

        # Retrying again while queued -> 409 INVALID_STATE
        res_retry_again = client.post(
            f"/api/admin/materials/{vid_id}/retry",
            headers=CSRF_HEADERS,
        )
        assert res_retry_again.status_code == 409
        assert res_retry_again.json()["error"]["code"] == "INVALID_STATE"

        # Verify 2 transcode_jobs rows exist (old failed + new queued) and audit logged
        with _db_session(app) as db:
            jobs = list(
                db.scalars(
                    select(TranscodeJob)
                    .where(TranscodeJob.material_id == vid_id)
                    .order_by(TranscodeJob.id.asc())
                ).all()
            )
            assert len(jobs) == 2
            assert jobs[0].status == "failed"
            assert jobs[1].status == "queued"
            assert jobs[1].attempt == 0

            audit = db.scalar(
                select(AuditLog).where(
                    AuditLog.action == "material.retry",
                    AuditLog.target_id == str(vid_id),
                )
            )
            assert audit is not None
