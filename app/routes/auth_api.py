"""认证相关 API：首次初始化、登录、登出、会话信息。"""
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .. import auth
from ..deps import get_session, COOKIE_NAME, is_initialized as deps_is_initialized

router = APIRouter(prefix="/api")


def _set_cookie(response, token: str, request: Request):
    settings = request.app.state.settings
    response.set_cookie(
        COOKIE_NAME, token,
        max_age=settings.session_ttl_seconds,
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
        path="/",
    )
    return response


@router.get("/session")
def session_info(request: Request):
    initialized = auth.is_initialized(request.app.state.db)
    sess = get_session(request)
    return {
        "initialized": initialized,
        "authenticated": bool(sess),
        "username": sess.get("u") if sess else None,
        "csrf_token": sess.get("c") if sess else None,
    }


@router.post("/setup")
async def do_setup(request: Request):
    db = request.app.state.db
    if auth.is_initialized(db):
        return JSONResponse({"error": "already_initialized", "message": "系统已初始化"}, status_code=409)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "bad_request", "message": "请求体必须为 JSON"}, status_code=400)

    password = body.get("password") or ""
    confirm = body.get("confirm") if "confirm" in body else body.get("confirm_password", password)
    username = (body.get("username") or "admin").strip() or "admin"

    if len(password) < 8:
        return JSONResponse({"error": "weak_password", "message": "密码长度不得少于 8 位"}, status_code=400)
    if password != confirm:
        return JSONResponse({"error": "password_mismatch", "message": "两次输入的密码不一致"}, status_code=400)

    ok = auth.setup_admin(db, username, password)
    if not ok:
        # 并发初始化竞争失败 或 已经被其它请求初始化
        return JSONResponse({"error": "already_initialized", "message": "系统已初始化"}, status_code=409)

    token, payload = auth.create_session(
        username, request.app.state.settings.session_secret,
        request.app.state.settings.session_ttl_seconds,
    )
    resp = JSONResponse({"ok": True, "username": username, "csrf_token": payload["c"]})
    return _set_cookie(resp, token, request)


@router.post("/auth/login")
async def login(request: Request):
    db = request.app.state.db
    if not auth.is_initialized(db):
        return JSONResponse({"error": "not_initialized", "message": "系统尚未初始化"}, status_code=409)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "bad_request", "message": "请求体必须为 JSON"}, status_code=400)
    username = (body.get("username") or "admin").strip() or "admin"
    password = body.get("password") or ""
    if not auth.authenticate(db, username, password):
        return JSONResponse({"error": "invalid_credentials", "message": "用户名或密码错误"}, status_code=401)
    token, payload = auth.create_session(
        username, request.app.state.settings.session_secret,
        request.app.state.settings.session_ttl_seconds,
    )
    resp = JSONResponse({"ok": True, "username": username, "csrf_token": payload["c"]})
    return _set_cookie(resp, token, request)


@router.post("/auth/logout")
def logout(request: Request):
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(COOKIE_NAME, path="/")
    return resp
