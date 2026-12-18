"""邮件通知配置与发送记录 API。"""
from fastapi import APIRouter, Request, Depends
from fastapi.responses import JSONResponse

from ..notifier import SmtpSender, SmtpSendError, build_message
from ..deps import require_api_auth, require_csrf, get_crypto
from ..db import iso

router = APIRouter(prefix="/api/notifications", dependencies=[Depends(require_api_auth)])


def _config_from_body(body, crypto, existing_password_enc=None):
    return {
        "name": (body.get("name") or "default").strip() or "default",
        "host": (body.get("host") or "").strip(),
        "port": int(body.get("port") or 587),
        "encryption": (body.get("encryption") or "starttls").strip().lower(),
        "username": (body.get("username") or "").strip(),
        "password_enc": crypto.encrypt(body["password"]) if body.get("password") else (existing_password_enc or ""),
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
    for field in ("host", "from_addr", "to_addrs"):
        if not (body.get(field) or "").strip():
            return JSONResponse({"error": "missing_field", "message": "缺少字段：{}".format(field)},
                                status_code=400)
    existing = db.one("SELECT * FROM smtp_configs WHERE name=?", ((body.get("name") or "default").strip(),))
    cfg = _config_from_body(body, crypto, existing["password_enc"] if existing else None)
    if not cfg["password_enc"]:
        return JSONResponse({"error": "missing_password", "message": "首次配置必须填写 SMTP 密码"}, status_code=400)
    now = iso()
    with db.session() as conn:
        if cfg["enabled"]:
            conn.execute("UPDATE smtp_configs SET enabled=0")
        conn.execute(
            "INSERT INTO smtp_configs(name,host,port,encryption,username,password_enc,from_addr,"
            "to_addrs,enabled,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(name) DO UPDATE SET host=excluded.host, port=excluded.port, "
            "encryption=excluded.encryption, username=excluded.username, "
            "password_enc=excluded.password_enc, from_addr=excluded.from_addr, "
            "to_addrs=excluded.to_addrs, enabled=excluded.enabled, updated_at=excluded.updated_at",
            (cfg["name"], cfg["host"], cfg["port"], cfg["encryption"], cfg["username"],
             cfg["password_enc"], cfg["from_addr"], cfg["to_addrs"], cfg["enabled"], now),
        )
    return {"ok": True}


@router.get("/smtp")
def get_smtp(request: Request):
    db = request.app.state.db
    rows = db.all("SELECT * FROM smtp_configs ORDER BY id ASC")
    return {"configs": [{
        "id": r["id"], "name": r["name"], "host": r["host"], "port": r["port"],
        "encryption": r["encryption"], "username": r["username"], "from_addr": r["from_addr"],
        "to_addrs": r["to_addrs"], "enabled": bool(r["enabled"]),
        "last_result": r["last_result"], "last_error": r["last_error"],
    } for r in rows]}


@router.post("/smtp/test")
async def test_smtp(request: Request, sess: dict = Depends(require_api_auth)):
    require_csrf(request, sess)
    crypto = get_crypto(request)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "bad_request", "message": "请求体必须为 JSON"}, status_code=400)
    cfg = _config_from_body(body, crypto)
    if body.get("password"):
        password = body["password"]
    else:
        existing = request.app.state.db.one("SELECT * FROM smtp_configs WHERE name=?", (cfg["name"],))
        password = crypto.decrypt(existing["password_enc"]) if existing else ""
    send_cfg = {
        "host": cfg["host"], "port": cfg["port"], "encryption": cfg["encryption"],
        "username": cfg["username"], "password": password, "from_addr": cfg["from_addr"],
        "to_addrs": [a.strip() for a in cfg["to_addrs"].split(",") if a.strip()],
    }
    subject, text, html = build_message("task_created", {
        "task_id": 0, "display_name": "测试邮件", "instance_ocid": "（测试）",
        "profile": "test", "availability_domain": "AD-1", "image_id": "（测试）", "boot_volume_gb": 50,
    })
    try:
        SmtpSender().send(send_cfg, "[OCI 面板] SMTP 测试邮件", text, html)
        return {"ok": True, "stage": "sent", "message": "测试邮件发送成功"}
    except SmtpSendError as exc:
        return {"ok": False, "stage": exc.stage, "message": exc.message}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "stage": "send", "message": str(exc)}


@router.get("/logs")
def logs(request: Request):
    db = request.app.state.db
    rows = db.all("SELECT * FROM notification_events ORDER BY id DESC LIMIT 50")
    return {"logs": [{
        "id": r["id"], "task_id": r["task_id"], "event_type": r["event_type"],
        "status": r["status"], "retry_count": r["retry_count"], "last_error": r["last_error"],
        "created_at": r["created_at"], "sent_at": r["sent_at"],
    } for r in rows]}
