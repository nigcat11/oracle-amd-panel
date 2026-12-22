"""FastAPI 依赖：会话解析、鉴权、CSRF、页面守卫、模板。"""
import os

from fastapi import Request, HTTPException
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

from . import auth

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
templates = Jinja2Templates(directory=os.path.join(BASE_DIR, "app", "templates"))

COOKIE_NAME = "panel_session"


def get_db(request: Request):
    return request.app.state.db


def get_crypto(request: Request):
    return request.app.state.crypto


def get_settings(request: Request):
    return request.app.state.settings


def get_session(request: Request):
    settings = request.app.state.settings
    token = request.cookies.get(COOKIE_NAME)
    return auth.parse_session(token, settings.session_secret)


def is_initialized(request: Request) -> bool:
    return auth.is_initialized(request.app.state.db)


def require_api_auth(request: Request) -> dict:
    if not auth.is_initialized(request.app.state.db):
        raise HTTPException(status_code=401, detail="not_initialized")
    sess = get_session(request)
    if not sess:
        raise HTTPException(status_code=401, detail="not_authenticated")
    return sess


def require_csrf(request: Request, sess: dict) -> None:
    token = request.headers.get("X-CSRF-Token")
    if not token or not sess or token != sess.get("c"):
        raise HTTPException(status_code=403, detail="csrf_failed")


def guard_page(request: Request):
    """未初始化 -> /setup；未登录 -> /login。返回 RedirectResponse 或 None。"""
    if not auth.is_initialized(request.app.state.db):
        return RedirectResponse("/setup", status_code=303)
    if not get_session(request):
        return RedirectResponse("/login", status_code=303)
    return None


def template_context(request: Request, **extra):
    sess = get_session(request)
    ctx = {
        "request": request,
        "username": sess.get("u") if sess else None,
        "csrf_token": sess.get("c") if sess else "",
    }
    ctx.update(extra)
    return ctx
