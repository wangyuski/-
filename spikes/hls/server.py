"""T-03 standalone mobile encrypted HLS verification server.

Run from repo root:
    api/.venv/bin/python spikes/hls/server.py

Environment variables:
    HOST  Bind address (default: 0.0.0.0)
    PORT  Bind port (default: 8090)
"""

from __future__ import annotations

import collections
import datetime as dt
import json
import os
import secrets
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse

BASE_DIR = Path(__file__).resolve().parent
MEDIA_DIR = BASE_DIR / "media"
KEYS_DIR = MEDIA_DIR / "keys"
HLS_ROOT = MEDIA_DIR / "hls"
META_FILE = MEDIA_DIR / "meta.json"
STATIC_DIR = BASE_DIR / "static"
TEMPLATES_DIR = BASE_DIR / "templates"

COOKIE_NAME = "spike_session"

app = FastAPI(title="T-03 HLS Spike Server", docs_url=None, redoc_url=None)

# In-memory session store (spike only; never log token values)
_ACTIVE_SESSIONS: set[str] = set()

# Recent server-side observations of /api/hls/keys/1 (for on-device verification)
_KEY_REQUEST_LOG: collections.deque[dict[str, Any]] = collections.deque(maxlen=50)


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).astimezone().strftime("%H:%M:%S.%f")[:-3]


def _load_meta() -> dict[str, Any] | None:
    if not META_FILE.is_file():
        return None
    try:
        return json.loads(META_FILE.read_text(encoding="utf-8"))
    except Exception:
        return None


def _is_logged_in(request: Request) -> bool:
    token = request.cookies.get(COOKIE_NAME)
    return bool(token and token in _ACTIVE_SESSIONS)


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _set_no_store(response: Response) -> Response:
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    response.headers["Pragma"] = "no-cache"
    return response


@app.get("/", response_class=HTMLResponse)
async def login_page() -> HTMLResponse:
    html = (TEMPLATES_DIR / "login.html").read_text(encoding="utf-8")
    return HTMLResponse(content=html, headers={"Cache-Control": "no-store"})


@app.get("/player", response_class=HTMLResponse)
async def player_page() -> HTMLResponse:
    html = (TEMPLATES_DIR / "player.html").read_text(encoding="utf-8")
    return HTMLResponse(content=html, headers={"Cache-Control": "no-store"})


@app.post("/api/spike/login")
async def spike_login(request: Request) -> Response:
    token = secrets.token_urlsafe(32)
    _ACTIVE_SESSIONS.add(token)

    accept = request.headers.get("accept", "")
    wants_json = "application/json" in accept or request.headers.get("x-requested-with") == "fetch"
    if wants_json:
        resp: Response = JSONResponse({"ok": True, "redirect": "/player"})
    else:
        resp = RedirectResponse(url="/player", status_code=303)

    resp.set_cookie(
        key=COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        path="/",
        max_age=7 * 24 * 3600,
    )
    return _set_no_store(resp)


@app.post("/api/spike/logout")
async def spike_logout(request: Request) -> Response:
    token = request.cookies.get(COOKIE_NAME)
    if token:
        _ACTIVE_SESSIONS.discard(token)
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(key=COOKIE_NAME, path="/")
    return _set_no_store(resp)


@app.get("/api/spike/status")
async def spike_status(request: Request) -> Response:
    meta = _load_meta()
    key_exists = (KEYS_DIR / "1.key").is_file()
    payload = {
        "logged_in": _is_logged_in(request),
        "media_ready": bool(meta and key_exists),
        "meta": meta,
        "client_ip": _client_ip(request),
        "user_agent": request.headers.get("user-agent", ""),
        "server_time": _now_iso(),
    }
    return _set_no_store(JSONResponse(payload))


@app.get("/api/spike/key-log")
async def spike_key_log() -> Response:
    return _set_no_store(JSONResponse({"items": list(_KEY_REQUEST_LOG)}))


@app.post("/api/spike/key-log/clear")
async def spike_key_log_clear() -> Response:
    _KEY_REQUEST_LOG.clear()
    return _set_no_store(JSONResponse({"ok": True}))


@app.get("/api/hls/keys/{material_id}")
async def get_hls_key(material_id: int, request: Request) -> Response:
    raw_cookie = request.cookies.get(COOKIE_NAME)
    has_cookie = raw_cookie is not None and len(raw_cookie) > 0
    cookie_valid = bool(raw_cookie and raw_cookie in _ACTIVE_SESSIONS)
    client_ip = _client_ip(request)
    ua = request.headers.get("user-agent", "")

    if not cookie_valid:
        entry = {
            "time": _now_iso(),
            "material_id": material_id,
            "status": 401,
            "has_cookie": has_cookie,
            "cookie_valid": False,
            "client_ip": client_ip,
            "user_agent": ua,
        }
        _KEY_REQUEST_LOG.appendleft(entry)
        print(
            f"[KEY 401] id={material_id} has_cookie={has_cookie} ip={client_ip} ua={ua[:80]}",
            flush=True,
        )
        resp = JSONResponse(
            status_code=401,
            content={"code": "AUTH_REQUIRED", "message": "未登录或会话无效"},
        )
        resp.headers["Vary"] = "Cookie"
        return _set_no_store(resp)

    key_path = (KEYS_DIR / f"{material_id}.key").resolve()
    if not key_path.is_relative_to(KEYS_DIR.resolve()) or not key_path.is_file():
        return _set_no_store(
            JSONResponse(status_code=404, content={"code": "NOT_FOUND", "message": "密钥不存在"})
        )

    key_bytes = key_path.read_bytes()
    if len(key_bytes) != 16:
        return _set_no_store(
            JSONResponse(status_code=500, content={"code": "INVALID_KEY", "message": "密钥长度异常"})
        )

    entry = {
        "time": _now_iso(),
        "material_id": material_id,
        "status": 200,
        "has_cookie": True,
        "cookie_valid": True,
        "client_ip": client_ip,
        "user_agent": ua,
    }
    _KEY_REQUEST_LOG.appendleft(entry)
    print(
        f"[KEY 200] id={material_id} has_cookie=True bytes=16 ip={client_ip} ua={ua[:80]}",
        flush=True,
    )
    resp = Response(content=key_bytes, media_type="application/octet-stream")
    resp.headers["Vary"] = "Cookie"
    return _set_no_store(resp)


@app.api_route("/hls/{file_path:path}", methods=["GET", "HEAD"])
async def serve_hls(file_path: str) -> Response:
    # Never serve raw key files or key.info under any circumstances
    lower_name = file_path.lower()
    if lower_name.endswith(".key") or lower_name.endswith("key.info"):
        return JSONResponse(status_code=404, content={"code": "NOT_FOUND", "message": "禁止访问"})

    hls_root_resolved = HLS_ROOT.resolve()
    target = (hls_root_resolved / file_path).resolve()
    if not target.is_relative_to(hls_root_resolved) or not target.is_file():
        return JSONResponse(status_code=404, content={"code": "NOT_FOUND", "message": "文件不存在"})

    suffix = target.suffix.lower()
    if suffix == ".m3u8":
        return FileResponse(
            path=target,
            media_type="application/vnd.apple.mpegurl",
            headers={"Cache-Control": "no-cache"},
        )
    if suffix == ".ts":
        return FileResponse(
            path=target,
            media_type="video/mp2t",
            headers={"Cache-Control": "private, max-age=3600"},
        )
    return JSONResponse(status_code=404, content={"code": "NOT_FOUND", "message": "不支持的文件类型"})


@app.api_route("/static/{file_path:path}", methods=["GET", "HEAD"])
async def serve_static(file_path: str) -> Response:
    static_root = STATIC_DIR.resolve()
    target = (static_root / file_path).resolve()
    if not target.is_relative_to(static_root) or not target.is_file():
        return JSONResponse(status_code=404, content={"code": "NOT_FOUND", "message": "静态文件不存在"})

    media_type = "application/javascript" if target.suffix.lower() == ".js" else "text/plain"
    return FileResponse(path=target, media_type=media_type)


def main() -> None:
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8090"))
    print(f"T-03 HLS Spike Server listening on http://{host}:{port}", flush=True)
    if not META_FILE.is_file():
        print(
            "WARNING: spikes/hls/media/meta.json not found. Run spikes/hls/prepare_video.sh first.",
            flush=True,
        )
    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    main()
