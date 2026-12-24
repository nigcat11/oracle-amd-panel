"""邮件通知配置与发送记录 API（支持 password 与 OAuth2/XOAUTH2）。"""
from fastapi import APIRouter, Request, Depends
from fastapi.responses import JSONResponse

from ..notifier import (
    SmtpSender, GraphSender, SmtpSendError, build_message, build_authorize_url,
)
from ..oauth_state import create_state
from .. import settings_store
from ..deps import require_api_auth, require_csrf, get_crypto
from ..db import iso

router = APIRouter(prefix="/api/notifications", dependencies=[Depends(require_api_auth)])

GMAIL_TOKEN_URL = "https://oauth2.googleapis.com/token"
OUTLOOK_TOKEN_URL = "https://login.microsoftonline.com/common/oauth2/v2.0/token"

PROVIDER_DEFAULTS = {
    "outlook": {
        "authorize_url": "https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
        "token_url": OUTLOOK_TOKEN_URL,
        "scope": "https://outlook.office.com/SMTP.Send offline_access",
    },
    "gmail": {
        "authorize_url": "https://accounts.google.com/o/oauth2/v2/auth",
        "token_url": GMAIL_TOKEN_URL,
        "scope": "https://mail.google.com/",
    },
    "graph": {
        "authorize_url": "https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
        "token_url": OUTLOOK_TOKEN_URL,
        "scope": "https://graph.microsoft.com/Mail.Send offline_access",
    },
    "custom": {},
}


def _row_get(row, key, default=None):
    try:
        if row is None or key not in row.keys():
            return default
        value = row[key]
    except Exception:  # noqa: BLE001
        return default
    return default if value is None else value


def infer_token_url(host: str) -> str:
    """根据 SMTP 主机推断 OAuth2 token 端点（Gmail / Outlook）。"""
    h = (host or "").lower()
    if "gmail" in h:
        return GMAIL_TOKEN_URL
    if "outlook" in h or "office365" in h or "office" in h:
        return OUTLOOK_TOKEN_URL
    return ""


def _config_from_body(body, crypto, existing=None):
    delivery_method = (body.get("delivery_method") or "smtp").strip().lower()
    if delivery_method not in ("smtp", "graph"):
        delivery_method = "smtp"
    host = (body.get("host") or "").strip()
    port_raw = body.get("port")
    encryption = (body.get("encryption") or "").strip().lower()
    if delivery_method == "graph":
        host = host or "graph.microsoft.com"
        port = int(port_raw or 443)
        encryption = encryption or "none"
    else:
        port = int(port_raw or 587)
        encryption = encryption or "starttls"

    auth_method = (body.get("auth_method") or "password").strip().lower()
    if auth_method not in ("password", "oauth2"):
        auth_method = "password"

    if body.get("password"):
        password_enc = crypto.encrypt(body["password"])
    else:
        password_enc = _row_get(existing, "password_enc", "") if existing is not None else ""

    existing_secret = _row_get(existing, "oauth_client_secret_enc", "") if existing is not None else ""
    existing_refresh = _row_get(existing, "oauth_refresh_token_enc", "") if existing is not None else ""
    client_secret_enc = crypto.encrypt(body["oauth_client_secret"]) if body.get("oauth_client_secret") else (existing_secret or "")
    refresh_token_enc = crypto.encrypt(body["oauth_refresh_token"]) if body.get("oauth_refresh_token") else (existing_refresh or "")

    client_id = (body.get("oauth_client_id") or "").strip()
    if not client_id and existing is not None:
        client_id = _row_get(existing, "oauth_client_id", "") or ""
    token_url = (body.get("oauth_token_url") or "").strip()
    if not token_url:
        token_url = OUTLOOK_TOKEN_URL if delivery_method == "graph" else infer_token_url(host)
    if not token_url and existing is not None:
        token_url = _row_get(existing, "oauth_token_url", "") or ""

    return {
        "name": (body.get("name") or "default").strip() or "default",
        "delivery_method": delivery_method,
        "host": host,
        "port": port,
        "encryption": encryption,
        "username": (body.get("username") or "").strip(),
        "password_enc": password_enc,
        "auth_method": auth_method,
        "oauth_client_id": client_id,
        "oauth_client_secret_enc": client_secret_enc,
        "oauth_refresh_token_enc": refresh_token_enc,
        "oauth_token_url": token_url,
        "from_addr": (body.get("from_addr") or "").strip(),
        "to_addrs": (body.get("to_addrs") or "").strip(),
        "enabled": 1 if body.get("enabled") else 0,
    }


@router.post("/smtp")
async def save_smtp(request: Request, sess: dict = Depends(require_api_auth)):
    require_csrf(request, sess)
    db = request.app.state.db
    crypto = get_crypto(request)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "bad_request", "message": "请求体必须为 JSON"}, status_code=400)
    existing = db.one("SELECT * FROM smtp_configs WHERE name=?", ((body.get("name") or "default").strip(),))
    cfg = _config_from_body(body, crypto, existing)

    if not cfg["from_addr"]:
        return JSONResponse({"error": "missing_field", "message": "缺少字段：from_addr"}, status_code=400)
    if not cfg["to_addrs"]:
        return JSONResponse({"error": "missing_field", "message": "缺少字段：to_addrs"}, status_code=400)
    if cfg["delivery_method"] == "smtp" and not cfg["host"]:
        return JSONResponse({"error": "missing_field", "message": "缺少字段：host"}, status_code=400)

    if cfg["delivery_method"] == "graph":
        if not cfg["oauth_client_id"]:
            return JSONResponse({"error": "missing_oauth_client_id", "message": "Graph 需要填写 OAuth Client ID"}, status_code=400)
        if not cfg["oauth_client_secret_enc"]:
            return JSONResponse({"error": "missing_oauth_client_secret", "message": "Graph 需要填写 OAuth Client Secret"}, status_code=400)
        if not cfg["oauth_refresh_token_enc"]:
            return JSONResponse({"error": "missing_oauth_refresh_token", "message": "Graph 需要填写 Refresh Token（可在授权助手用 Microsoft Graph 获取）"}, status_code=400)
        if not cfg["oauth_token_url"]:
            return JSONResponse({"error": "missing_oauth_token_url", "message": "Graph 需要 Token URL"}, status_code=400)
    elif cfg["auth_method"] == "password":
        if not cfg["password_enc"]:
            return JSONResponse({"error": "missing_password", "message": "首次配置必须填写 SMTP 密码"}, status_code=400)
    else:
        if not cfg["oauth_client_id"]:
            return JSONResponse({"error": "missing_oauth_client_id", "message": "OAuth2 需要填写 OAuth Client ID"}, status_code=400)
        if not cfg["oauth_client_secret_enc"]:
            return JSONResponse({"error": "missing_oauth_client_secret", "message": "OAuth2 需要填写 OAuth Client Secret"}, status_code=400)
        if not cfg["oauth_refresh_token_enc"]:
            return JSONResponse({"error": "missing_oauth_refresh_token", "message": "OAuth2 需要填写 Refresh Token"}, status_code=400)
        if not cfg["oauth_token_url"]:
            return JSONResponse({"error": "missing_oauth_token_url",
                                 "message": "无法从主机推断 OAuth2 Token URL，请手动填写"}, status_code=400)

    now = iso()
    with db.session() as conn:
        if cfg["enabled"]:
            conn.execute("UPDATE smtp_configs SET enabled=0")
        conn.execute(
            "INSERT INTO smtp_configs(name,host,port,encryption,username,password_enc,from_addr,"
            "to_addrs,enabled,auth_method,oauth_client_id,oauth_client_secret_enc,"
            "oauth_refresh_token_enc,oauth_token_url,delivery_method,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(name) DO UPDATE SET host=excluded.host, port=excluded.port, "
            "encryption=excluded.encryption, username=excluded.username, "
            "password_enc=excluded.password_enc, from_addr=excluded.from_addr, "
            "to_addrs=excluded.to_addrs, enabled=excluded.enabled, auth_method=excluded.auth_method, "
            "oauth_client_id=excluded.oauth_client_id, "
            "oauth_client_secret_enc=excluded.oauth_client_secret_enc, "
            "oauth_refresh_token_enc=excluded.oauth_refresh_token_enc, "
            "oauth_token_url=excluded.oauth_token_url, delivery_method=excluded.delivery_method, "
            "updated_at=excluded.updated_at",
            (cfg["name"], cfg["host"], cfg["port"], cfg["encryption"], cfg["username"],
             cfg["password_enc"], cfg["from_addr"], cfg["to_addrs"], cfg["enabled"],
             cfg["auth_method"], cfg["oauth_client_id"], cfg["oauth_client_secret_enc"],
             cfg["oauth_refresh_token_enc"], cfg["oauth_token_url"], cfg["delivery_method"], now),
        )
    return {"ok": True}


@router.get("/smtp")
def get_smtp(request: Request):
    db = request.app.state.db
    rows = db.all("SELECT * FROM smtp_configs ORDER BY id ASC")
    result = []
    for r in rows:
        item = {
            "id": r["id"], "name": r["name"], "host": r["host"], "port": r["port"],
            "encryption": r["encryption"], "username": r["username"], "from_addr": r["from_addr"],
            "to_addrs": r["to_addrs"], "enabled": bool(r["enabled"]),
            "last_result": r["last_result"], "last_error": r["last_error"],
            "delivery_method": _row_get(r, "delivery_method", "smtp"),
            "auth_method": _row_get(r, "auth_method", "password"),
            "oauth_client_id": _row_get(r, "oauth_client_id", ""),
            "oauth_token_url": _row_get(r, "oauth_token_url", ""),
            "updated_at": _row_get(r, "updated_at", ""),
        }
        result.append(item)
    return {"configs": result}


@router.get("/settings")
def get_error_notify_settings(request: Request):
    return settings_store.get_error_notify_settings(request.app.state.db)


@router.post("/settings")
async def save_error_notify_settings(request: Request, sess: dict = Depends(require_api_auth)):
    require_csrf(request, sess)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "bad_request", "message": "请求体必须为 JSON"}, status_code=400)

    raw_enabled = body.get("error_notify_enabled", body.get("enabled", True))
    if isinstance(raw_enabled, str):
        enabled = raw_enabled.strip().lower() in ("1", "true", "yes", "on")
    else:
        enabled = bool(raw_enabled)
    try:
        min_errors = int(body.get("error_notify_min_errors", body.get("min_errors", 3)))
    except (TypeError, ValueError):
        return JSONResponse({"error": "invalid_min_errors", "message": "每累计错误数必须为整数"}, status_code=400)
    try:
        interval = int(body.get("error_notify_interval_minutes", body.get("interval", 30)))
    except (TypeError, ValueError):
        return JSONResponse({"error": "invalid_interval", "message": "提醒间隔分钟必须为整数"}, status_code=400)
    if min_errors < 1:
        return JSONResponse({"error": "invalid_min_errors", "message": "每累计错误数必须 ≥ 1"}, status_code=400)
    if interval < 1:
        return JSONResponse({"error": "invalid_interval", "message": "提醒间隔分钟必须 ≥ 1"}, status_code=400)

    settings_store.set_error_notify_settings(request.app.state.db, enabled, min_errors, interval)
    return settings_store.get_error_notify_settings(request.app.state.db)


@router.post("/smtp/test")
async def test_smtp(request: Request, sess: dict = Depends(require_api_auth)):
    require_csrf(request, sess)
    db = request.app.state.db
    crypto = get_crypto(request)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "bad_request", "message": "请求体必须为 JSON"}, status_code=400)

    existing = db.one("SELECT * FROM smtp_configs WHERE name=?", ((body.get("name") or "default").strip(),))
    cfg = _config_from_body(body, crypto, existing)
    to_addrs = [a.strip() for a in (cfg["to_addrs"] or "").split(",") if a.strip()]

    client_secret = body.get("oauth_client_secret") or (
        crypto.decrypt(_row_get(existing, "oauth_client_secret_enc", ""))
        if existing is not None and _row_get(existing, "oauth_client_secret_enc", "") else "")
    refresh_token = body.get("oauth_refresh_token") or (
        crypto.decrypt(_row_get(existing, "oauth_refresh_token_enc", ""))
        if existing is not None and _row_get(existing, "oauth_refresh_token_enc", "") else "")

    if cfg["delivery_method"] == "graph":
        if not (cfg["oauth_client_id"] and client_secret and refresh_token and cfg["oauth_token_url"]):
            return {"ok": False, "stage": "config",
                    "message": "Graph 配置不完整：需要 Client ID、Client Secret、Refresh Token 与 Token URL"}
        send_cfg = {
            "from_addr": cfg["from_addr"], "to_addrs": to_addrs,
            "oauth_client_id": cfg["oauth_client_id"], "oauth_client_secret": client_secret,
            "oauth_refresh_token": refresh_token, "oauth_token_url": cfg["oauth_token_url"],
        }
        sender = GraphSender()
        test_subject = "[OCI 面板] Graph 测试邮件"
    elif cfg["auth_method"] == "oauth2":
        client_id = cfg["oauth_client_id"]
        token_url = cfg["oauth_token_url"]
        if not (client_id and client_secret and refresh_token and token_url):
            return {"ok": False, "stage": "config",
                    "message": "OAuth2 配置不完整：需要 Client ID、Client Secret、Refresh Token 与 Token URL"}
        send_cfg = {
            "host": cfg["host"], "port": cfg["port"], "encryption": cfg["encryption"],
            "username": cfg["username"], "from_addr": cfg["from_addr"], "to_addrs": to_addrs,
            "auth_method": "oauth2", "oauth_client_id": client_id,
            "oauth_client_secret": client_secret, "oauth_refresh_token": refresh_token,
            "oauth_token_url": token_url,
        }
        sender = SmtpSender()
        test_subject = "[OCI 面板] SMTP 测试邮件"
    else:
        if body.get("password"):
            password = body["password"]
        elif existing is not None and _row_get(existing, "password_enc", ""):
            password = crypto.decrypt(existing["password_enc"])
        else:
            password = ""
        send_cfg = {
            "host": cfg["host"], "port": cfg["port"], "encryption": cfg["encryption"],
            "username": cfg["username"], "password": password, "from_addr": cfg["from_addr"],
            "to_addrs": to_addrs, "auth_method": "password",
        }
        sender = SmtpSender()
        test_subject = "[OCI 面板] SMTP 测试邮件"

    subject, text, html = build_message("task_created", {
        "task_id": 0, "display_name": "测试邮件", "instance_ocid": "（测试）",
        "profile": "test", "availability_domain": "AD-1", "image_id": "（测试）", "boot_volume_gb": 50,
    })
    try:
        sender.send(send_cfg, test_subject, text, html)
        return {"ok": True, "stage": "sent", "message": "测试邮件发送成功"}
    except SmtpSendError as exc:
        return {"ok": False, "stage": exc.stage, "message": exc.message}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "stage": "send", "message": str(exc)}


@router.post("/oauth/authorize-url")
async def oauth_authorize_url(request: Request, sess: dict = Depends(require_api_auth)):
    """生成 OAuth2 授权码流程的 authorize URL；client_secret 仅存服务端临时表。"""
    require_csrf(request, sess)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "bad_request", "message": "请求体必须为 JSON"}, status_code=400)

    provider = (body.get("provider") or "custom").strip().lower()
    defaults = PROVIDER_DEFAULTS.get(provider, {})
    client_id = (body.get("client_id") or "").strip()
    client_secret = body.get("client_secret") or ""
    redirect_uri = (body.get("redirect_uri") or "").strip()
    scope = (body.get("scope") or "").strip() or defaults.get("scope", "")
    authorize_url = (body.get("authorize_url") or "").strip() or defaults.get("authorize_url", "")
    token_url = (body.get("token_url") or "").strip() or defaults.get("token_url", "")

    if not client_id:
        return JSONResponse({"error": "missing_client_id", "message": "请填写 OAuth Client ID"}, status_code=400)
    if not client_secret:
        return JSONResponse({"error": "missing_client_secret", "message": "请填写 OAuth Client Secret"}, status_code=400)
    if not redirect_uri:
        return JSONResponse({"error": "missing_redirect_uri", "message": "请填写回调地址 redirect_uri"}, status_code=400)
    if not authorize_url:
        return JSONResponse({"error": "missing_authorize_url", "message": "请填写授权端点 authorize_url"}, status_code=400)
    if not token_url:
        return JSONResponse({"error": "missing_token_url", "message": "请填写 Token 端点 token_url"}, status_code=400)

    config = {
        "provider": provider,
        "client_id": client_id,
        "client_secret": client_secret,
        "token_url": token_url,
        "redirect_uri": redirect_uri,
        "scope": scope,
        "authorize_url": authorize_url,
    }
    state = create_state(config, sess.get("c"), sess.get("u"))
    extra_params = {"access_type": "offline", "prompt": "consent"} if provider == "gmail" else {"response_mode": "query"}
    try:
        url = build_authorize_url(authorize_url, client_id, redirect_uri, scope, state, extra_params)
    except SmtpSendError as exc:
        return JSONResponse({"error": "bad_authorize_url", "message": exc.message}, status_code=400)
    return {"authorize_url": url}


@router.post("/oauth/save-refresh-token")
async def oauth_save_refresh_token(request: Request, sess: dict = Depends(require_api_auth)):
    """把授权助手拿到的 refresh_token 加密保存到当前 SMTP 配置（auth_method=oauth2）。"""
    require_csrf(request, sess)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "bad_request", "message": "请求体必须为 JSON"}, status_code=400)
    refresh_token = (body.get("refresh_token") or "").strip()
    if not refresh_token:
        return JSONResponse({"error": "missing_refresh_token", "message": "缺少 refresh_token"}, status_code=400)

    db = request.app.state.db
    crypto = get_crypto(request)
    row = db.one("SELECT * FROM smtp_configs WHERE enabled=1 ORDER BY updated_at DESC LIMIT 1")
    if row is None:
        row = db.one("SELECT * FROM smtp_configs ORDER BY id ASC LIMIT 1")
    if row is None:
        return JSONResponse({"error": "no_smtp_config", "message": "请先在“通知设置”保存一份 SMTP 配置"}, status_code=400)

    client_id = (body.get("oauth_client_id") or body.get("client_id") or "").strip()
    delivery_method = (body.get("delivery_method") or "").strip().lower()
    token_url = (body.get("oauth_token_url") or body.get("token_url") or "").strip()
    if not token_url:
        token_url = OUTLOOK_TOKEN_URL if delivery_method == "graph" else infer_token_url(row["host"])
    now = iso()
    with db.session() as conn:
        if delivery_method == "graph":
            conn.execute(
                "UPDATE smtp_configs SET delivery_method='graph', auth_method='oauth2', "
                "oauth_refresh_token_enc=?, oauth_client_id=COALESCE(NULLIF(?, ''), oauth_client_id), "
                "oauth_token_url=COALESCE(NULLIF(?, ''), oauth_token_url), updated_at=? WHERE id=?",
                (crypto.encrypt(refresh_token), client_id, token_url, now, row["id"]),
            )
        else:
            conn.execute(
                "UPDATE smtp_configs SET auth_method='oauth2', oauth_refresh_token_enc=?, "
                "oauth_client_id=COALESCE(NULLIF(?, ''), oauth_client_id), "
                "oauth_token_url=COALESCE(NULLIF(?, ''), oauth_token_url), updated_at=? WHERE id=?",
                (crypto.encrypt(refresh_token), client_id, token_url, now, row["id"]),
            )
    return {"ok": True}


@router.get("/logs")
def logs(request: Request):
    db = request.app.state.db
    rows = db.all("SELECT * FROM notification_events ORDER BY id DESC LIMIT 50")
    return {"logs": [{
        "id": r["id"], "task_id": r["task_id"], "event_type": r["event_type"],
        "status": r["status"], "retry_count": r["retry_count"], "last_error": r["last_error"],
        "created_at": r["created_at"], "sent_at": r["sent_at"],
    } for r in rows]}
