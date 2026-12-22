"""Jinja2 页面路由：首次设置密码、登录、面板页面。"""
from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse

from .. import auth
from ..deps import (
    templates, template_context, guard_page, get_session, COOKIE_NAME,
)

router = APIRouter()


@router.get("/")
def index(request: Request):
    redirect = guard_page(request)
    if redirect:
        return redirect
    return RedirectResponse("/tasks", status_code=303)


@router.get("/setup")
def setup_page(request: Request):
    # 已初始化后禁止匿名访问 /setup
    if auth.is_initialized(request.app.state.db):
        if get_session(request):
            return RedirectResponse("/", status_code=303)
        return RedirectResponse("/login", status_code=303)
    return templates.TemplateResponse(request, "setup.html")


@router.get("/login")
def login_page(request: Request):
    if not auth.is_initialized(request.app.state.db):
        return RedirectResponse("/setup", status_code=303)
    if get_session(request):
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse(request, "login.html")


@router.get("/logout")
def logout_page(request: Request):
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(COOKIE_NAME, path="/")
    return response


def _protected(request: Request, template: str, extra=None):
    redirect = guard_page(request)
    if redirect:
        return redirect
    ctx = template_context(request, **(extra or {}))
    return templates.TemplateResponse(request, template, ctx)


@router.get("/profiles")
def profiles_page(request: Request):
    return _protected(request, "profiles.html")


@router.get("/profiles/guide")
def profiles_guide_page(request: Request):
    return _protected(request, "profiles_guide.html")


@router.get("/tasks")
def tasks_page(request: Request):
    return _protected(request, "tasks.html")


@router.get("/tasks/{task_id}")
def task_detail_page(request: Request, task_id: int):
    return _protected(request, "task_detail.html", {"task_id": task_id})


@router.get("/wizard")
def wizard_page(request: Request):
    return _protected(request, "wizard.html")


@router.get("/notifications")
def notifications_page(request: Request):
    return _protected(request, "notifications.html")
