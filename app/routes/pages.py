"""Jinja2 页面路由：首次设置密码、登录、面板页面。"""
from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse

from .. import auth
from .. import oauth_state
from ..notifier import SmtpSendError, exchange_code_for_tokens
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


@router.get("/notifications/oauth")
def oauth_helper_page(request: Request):
    return _protected(request, "oauth_helper.html")


@router.get("/notifications/oauth/callback")
def oauth_callback(request: Request, code: str = None, state: str = None,
                   error: str = None, error_description: str = None):
    redirect = guard_page(request)
    if redirect:
        return redirect
    sess = get_session(request)

    def render_error(stage, message):
        return templates.TemplateResponse(
            request, "oauth_result.html",
            template_context(request, error=True, stage=stage, message=message),
        )

    if error:
        return render_error("provider", "服务商返回错误：{}".format(error_description or error))
    if not state:
        return render_error("state", "缺少 state 参数，请重新发起授权。")

    entry = oauth_state.take_state(state)
    if entry is None:
        return render_error("state", "state 失效或已过期（超过 15 分钟或已被使用），请重新发起授权。")
    if entry.get("csrf") != sess.get("c") or entry.get("username") != sess.get("u"):
        return render_error("state", "state 与当前登录会话不匹配，请重新发起授权。")
    if not code:
        return render_error("param", "缺少授权码 code，请重新发起授权。")

    cfg = entry["config"]
    try:
        tokens = exchange_code_for_tokens(
            cfg.get("token_url"), cfg.get("client_id"), cfg.get("client_secret"),
            code, cfg.get("redirect_uri"),
        )
    except SmtpSendError as exc:
        return render_error(exc.stage, exc.message)
    except Exception as exc:  # noqa: BLE001
        return render_error("token", "授权码换取 token 失败：{}".format(exc))

    return templates.TemplateResponse(
        request, "oauth_result.html",
        template_context(
            request, error=False, tokens=tokens, provider=cfg.get("provider"),
            client_id=cfg.get("client_id"), token_url=cfg.get("token_url"),
            redirect_uri=cfg.get("redirect_uri"),
        ),
    )
