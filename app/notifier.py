"""邮件通知：SMTP 发送、事件幂等、失败重试。

支持两种认证方式：
- password：用户名 + 应用专用密码 / 授权码（server.login）；
- oauth2：OAuth2 refresh_token 换取 access_token，再用 XOAUTH2 认证。
"""
import ssl
import json
import time
import base64
import smtplib
import sqlite3
import datetime
import urllib.parse
import urllib.request
import urllib.error
from email.message import EmailMessage

from .db import iso, utcnow


class SmtpSendError(Exception):
    def __init__(self, stage: str, message: str):
        super().__init__(message)
        self.stage = stage  # token/connect/auth/from/to/send
        self.message = message


def build_xoauth2_string(username: str, access_token: str) -> str:
    """构造 XOAUTH2 认证串（base64 编码的 ASCII str）。

    注意：smtplib.SMTP.auth() 会对认证回调的返回值执行 ``.encode('ascii')``，
    因此必须返回 str，不能在回调中返回 bytes（否则报
    ``'bytes' object has no attribute 'encode'``）。
    明文格式：user=<username>\\x01auth=Bearer <access_token>\\x01\\x01
    """
    raw = "user=" + (username or "") + "\x01auth=Bearer " + (access_token or "") + "\x01\x01"
    return base64.b64encode(raw.encode("utf-8")).decode("ascii")


def get_oauth_access_token(token_url: str, client_id: str, client_secret: str,
                           refresh_token: str, scope: str = None) -> str:
    """用 refresh_token 换取 OAuth2 access_token（仅标准库 urllib，无额外依赖）。

    scope 非空时加入 POST 表单（用于 Microsoft Graph 等需要指定 scope 的场景）；
    默认 None 时保持原有 SMTP / XOAUTH2 行为不变。
    """
    if not token_url:
        raise SmtpSendError("token", "缺少 OAuth2 Token URL")
    form = {
        "grant_type": "refresh_token",
        "client_id": client_id or "",
        "client_secret": client_secret or "",
        "refresh_token": refresh_token or "",
    }
    if scope:
        form["scope"] = scope
    data = urllib.parse.urlencode(form).encode("utf-8")
    request = urllib.request.Request(
        token_url,
        data=data,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            body = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:300]
        except Exception:  # noqa: BLE001
            pass
        raise SmtpSendError("token", "获取 OAuth2 access_token 失败（HTTP {}）：{}".format(exc.code, detail or exc))
    except Exception as exc:  # noqa: BLE001
        raise SmtpSendError("token", "获取 OAuth2 access_token 失败：{}".format(exc))

    try:
        payload = json.loads(body)
    except Exception:  # noqa: BLE001
        raise SmtpSendError("token", "OAuth2 token 响应不是合法 JSON：{}".format(body[:200]))

    token = payload.get("access_token")
    if not token:
        reason = payload.get("error_description") or payload.get("error") or body[:200]
        raise SmtpSendError("token", "OAuth2 token 响应缺少 access_token：{}".format(reason))
    return token


def build_authorize_url(authorize_url: str, client_id: str, redirect_uri: str,
                        scope: str, state: str, extra_params: dict = None) -> str:
    """拼接 OAuth2 授权码流程的 authorize URL（正确 URL 编码 scope 等）。"""
    if not authorize_url:
        raise SmtpSendError("authorize", "缺少 OAuth2 授权端点 authorize_url")
    params = {
        "client_id": client_id or "",
        "response_type": "code",
        "redirect_uri": redirect_uri or "",
        "scope": scope or "",
        "state": state or "",
    }
    if extra_params:
        for key, value in extra_params.items():
            if value is not None:
                params[key] = value
    separator = "&" if urllib.parse.urlparse(authorize_url).query else "?"
    return authorize_url + separator + urllib.parse.urlencode(params)


def exchange_code_for_tokens(token_url: str, client_id: str, client_secret: str,
                             code: str, redirect_uri: str) -> dict:
    """用授权码 code 换取 token（仅标准库 urllib）。

    返回 {access_token, refresh_token, expires_in, scope, token_type}；
    HTTP/网络/服务商错误/缺少 access_token 均抛 SmtpSendError(stage="token")。
    """
    if not token_url:
        raise SmtpSendError("token", "缺少 OAuth2 Token URL")
    if not code:
        raise SmtpSendError("token", "缺少授权码 code")
    data = urllib.parse.urlencode({
        "grant_type": "authorization_code",
        "code": code or "",
        "client_id": client_id or "",
        "client_secret": client_secret or "",
        "redirect_uri": redirect_uri or "",
    }).encode("utf-8")
    request = urllib.request.Request(
        token_url,
        data=data,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            body = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:300]
        except Exception:  # noqa: BLE001
            pass
        raise SmtpSendError("token", "授权码换取 token 失败（HTTP {}）：{}".format(exc.code, detail or exc))
    except Exception as exc:  # noqa: BLE001
        raise SmtpSendError("token", "授权码换取 token 失败：{}".format(exc))

    try:
        payload = json.loads(body)
    except Exception:  # noqa: BLE001
        raise SmtpSendError("token", "token 响应不是合法 JSON：{}".format(body[:200]))

    if payload.get("error"):
        code = payload.get("error")
        desc = payload.get("error_description")
        reason = "{}：{}".format(code, desc) if desc else code
        raise SmtpSendError("token", "服务商返回错误：{}".format(reason))
    if not payload.get("access_token"):
        raise SmtpSendError("token", "token 响应缺少 access_token：{}".format(body[:200]))
    return {
        "access_token": payload.get("access_token"),
        "refresh_token": payload.get("refresh_token"),
        "expires_in": payload.get("expires_in"),
        "scope": payload.get("scope"),
        "token_type": payload.get("token_type"),
    }


class SmtpSender:
    """真实 SMTP 发送，校验证书，按任务书 8.2 实现。"""

    def send(self, config: dict, subject: str, text: str, html: str):
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = config["from_addr"]
        msg["To"] = ", ".join(config["to_addrs"])
        msg.set_content(text)
        msg.add_alternative(html, subtype="html")

        host = config["host"]
        port = int(config["port"])
        encryption = (config.get("encryption") or "starttls").lower()
        username = config.get("username")
        password = config.get("password")
        auth_method = (config.get("auth_method") or "password").lower()
        context = ssl.create_default_context()
        if config.get("allow_insecure_tls"):
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE

        try:
            if encryption == "ssl":
                server = smtplib.SMTP_SSL(host, port, timeout=15, context=context)
            else:
                server = smtplib.SMTP(host, port, timeout=15)
        except Exception as exc:  # noqa: BLE001
            raise SmtpSendError("connect", "连接 SMTP 服务器失败：{}".format(exc))

        try:
            try:
                if encryption == "starttls":
                    server.ehlo()
                    server.starttls(context=context)
                    server.ehlo()
            except Exception as exc:  # noqa: BLE001
                raise SmtpSendError("connect", "SMTP 握手失败：{}".format(exc))

            try:
                if auth_method == "oauth2":
                    access_token = get_oauth_access_token(
                        config.get("oauth_token_url"),
                        config.get("oauth_client_id"),
                        config.get("oauth_client_secret"),
                        config.get("oauth_refresh_token"),
                    )
                    auth_string = build_xoauth2_string(username, access_token)
                    sent_once = [False]

                    def _xoauth2_authobj(challenge=None):
                        # 首次返回 ASCII str；若被再次带 challenge 调用（通常表示认证失败），
                        # 返回空串以触发 smtplib 抛出 SMTPAuthenticationError，避免重复发送同一串。
                        if sent_once[0]:
                            return ""
                        sent_once[0] = True
                        return auth_string

                    server.auth("XOAUTH2", _xoauth2_authobj)
                elif username:
                    server.login(username, password)
            except SmtpSendError:
                raise
            except smtplib.SMTPAuthenticationError as exc:
                if auth_method == "oauth2":
                    raise SmtpSendError("auth", "OAuth2 XOAUTH2 认证失败：{}".format(exc))
                raise SmtpSendError(
                    "auth",
                    "SMTP 认证失败：{}（若为 Gmail/Outlook，基础认证可能已关闭，请改用应用专用密码或 OAuth2）".format(exc),
                )
            except Exception as exc:  # noqa: BLE001
                raise SmtpSendError("auth", "SMTP 认证失败：{}".format(exc))

            try:
                server.send_message(msg)
            except smtplib.SMTPRecipientsRefused as exc:
                raise SmtpSendError("to", "收件人被拒绝：{}".format(exc))
            except smtplib.SMTPSenderRefused as exc:
                raise SmtpSendError("from", "发件人被拒绝：{}".format(exc))
            except Exception as exc:  # noqa: BLE001
                raise SmtpSendError("send", "发送失败：{}".format(exc))
        finally:
            try:
                server.quit()
            except Exception:  # noqa: BLE001
                pass


GRAPH_SENDMAIL_URL = "https://graph.microsoft.com/v1.0/me/sendMail"
GRAPH_TOKEN_SCOPE = "https://graph.microsoft.com/.default"


class GraphSender:
    """通过 Microsoft Graph（委派 Mail.Send）发送邮件，仅用标准库 urllib。"""

    def send(self, config: dict, subject: str, text: str, html: str):
        access_token = get_oauth_access_token(
            config.get("oauth_token_url"),
            config.get("oauth_client_id"),
            config.get("oauth_client_secret"),
            config.get("oauth_refresh_token"),
            scope=GRAPH_TOKEN_SCOPE,
        )
        to_addrs = config.get("to_addrs") or []
        message = {
            "message": {
                "subject": subject,
                "body": {"contentType": "HTML", "content": html},
                "toRecipients": [{"emailAddress": {"address": addr}} for addr in to_addrs],
            },
            "saveToSentItems": True,
        }
        data = json.dumps(message).encode("utf-8")
        request = urllib.request.Request(
            GRAPH_SENDMAIL_URL,
            data=data,
            headers={
                "Authorization": "Bearer " + (access_token or ""),
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                response.read()
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")[:300]
            except Exception:  # noqa: BLE001
                pass
            if exc.code == 401:
                raise SmtpSendError("auth", "Graph 认证失败(401)：token 无效或过期。{}".format(detail))
            if exc.code == 403:
                raise SmtpSendError("auth", "Graph 权限不足(403)：需要委派权限 Mail.Send。{}".format(detail))
            raise SmtpSendError("send", "Graph 发送失败(HTTP {})：{}".format(exc.code, detail or exc))
        except SmtpSendError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise SmtpSendError("send", "Graph 发送失败：{}".format(exc))


class FakeSender:
    """测试用假发送器，不发起任何真实网络请求。"""

    def __init__(self, fail: bool = False, stage: str = "connect"):
        self.fail = fail
        self.stage = stage
        self.sent = []

    def send(self, config, subject, text, html):
        if self.fail:
            raise SmtpSendError(self.stage, "mock SMTP failure")
        self.sent.append({"config": config, "subject": subject, "text": text, "html": html})


ERROR_KIND_CN = {
    "capacity": "容量不足",
    "rate_limit": "限流",
    "transient": "瞬时",
    "transient_5xx": "瞬时",
    "transient_network": "瞬时",
    "hard": "硬错误",
    "quota": "配额",
    "auth": "认证",
    "not_found": "资源不存在",
}


def build_message(event_type: str, payload: dict):
    if event_type == "task_created":
        subject = "[OCI 面板] 免费 AMD 实例创建成功 #{}".format(payload.get("task_id"))
        lines = [
            "免费 AMD 实例创建成功。",
            "任务 ID：{}".format(payload.get("task_id")),
            "实例名称：{}".format(payload.get("display_name")),
            "实例 OCID：{}".format(payload.get("instance_ocid")),
            "Profile：{}".format(payload.get("profile")),
            "可用域：{}".format(payload.get("availability_domain")),
            "镜像：{}".format(payload.get("image_id")),
            "启动卷：{} GB".format(payload.get("boot_volume_gb")),
            "",
            "提示：终止实例默认保留启动卷，请确认总存储未超过 200 GB。",
        ]
    elif event_type == "task_error":
        kind = payload.get("error_kind") or ""
        kind_cn = payload.get("error_kind_cn") or ERROR_KIND_CN.get(kind, kind or "未知")
        subject = "[OCI 面板] 任务错误提醒 #{}（{}）".format(
            payload.get("task_id"), payload.get("display_name") or "-")
        lines = [
            "任务错误提醒（多次重试中出现错误，仍在重试）。",
            "任务 ID：{}".format(payload.get("task_id")),
            "实例名称：{}".format(payload.get("display_name", "")),
            "实例类型：{}".format(payload.get("instance_type", "")),
            "可用域：{}".format(payload.get("availability_domain", "")),
            "镜像：{}".format(payload.get("image_id", "")),
            "当前状态：{}".format(payload.get("state", "")),
            "已尝试次数：{}".format(payload.get("attempts", "-")),
            "错误分类：{}".format(kind_cn),
            "OCI 错误码：{}".format(payload.get("oci_code", "")),
            "错误信息：{}".format(payload.get("message", "")),
            "建议操作：{}".format(payload.get("suggestion", "")),
            "下次重试时间：{}".format(payload.get("next_retry_at", "-")),
            "发生时间：{}".format(payload.get("occurred_at", "")),
        ]
    else:
        subject = "[OCI 面板] 免费 AMD 实例创建失败 #{}".format(payload.get("task_id"))
        lines = [
            "免费 AMD 实例任务失败。",
            "任务 ID：{}".format(payload.get("task_id")),
            "实例名称：{}".format(payload.get("display_name")),
            "错误码：{}".format(payload.get("oci_code")),
            "错误信息：{}".format(payload.get("message")),
            "建议操作：{}".format(payload.get("suggestion", "")),
        ]
    text = "\n".join(lines)
    html = "<h3>{}</h3><ul>{}</ul>".format(
        subject, "".join("<li>{}</li>".format(line) for line in lines if line)
    )
    return subject, text, html


def _row_get(row, key, default=None):
    try:
        if key not in row.keys():
            return default
        value = row[key]
    except Exception:  # noqa: BLE001
        return default
    return default if value is None else value


class Notifier:
    def __init__(self, db, crypto, sender=None, graph_sender=None, max_retries: int = 3):
        self.db = db
        self.crypto = crypto
        self.sender = sender or SmtpSender()
        self.graph_sender = graph_sender or GraphSender()
        self.max_retries = max_retries

    def enqueue(self, task_id, event_type: str, payload: dict) -> str:
        if event_type == "task_error":
            # 错误提醒为节流多次通知，需保证每次唯一（避免唯一键去重）
            key = "{}:task_error:{}".format(task_id, time.time_ns())
        else:
            key = "{}:{}".format(task_id, event_type)
        now = iso()
        try:
            with self.db.session() as conn:
                conn.execute(
                    "INSERT INTO notification_events(task_id, event_type, idempotency_key, "
                    "payload_json, status, retry_count, created_at) VALUES(?,?,?,?,'pending',0,?)",
                    (task_id, event_type, key, _json_dumps(payload), now),
                )
        except sqlite3.IntegrityError:
            pass  # 幂等：已存在
        return key

    def _active_config(self):
        row = self.db.one(
            "SELECT * FROM smtp_configs WHERE enabled=1 ORDER BY updated_at DESC LIMIT 1"
        )
        if row is None:
            return None
        password_enc = _row_get(row, "password_enc", "")
        secret_enc = _row_get(row, "oauth_client_secret_enc", "")
        refresh_enc = _row_get(row, "oauth_refresh_token_enc", "")
        return {
            "delivery_method": _row_get(row, "delivery_method", "smtp"),
            "host": row["host"],
            "port": row["port"],
            "encryption": row["encryption"],
            "username": row["username"],
            "password": self.crypto.decrypt(password_enc) if password_enc else "",
            "auth_method": _row_get(row, "auth_method", "password"),
            "oauth_client_id": _row_get(row, "oauth_client_id", ""),
            "oauth_client_secret": self.crypto.decrypt(secret_enc) if secret_enc else "",
            "oauth_refresh_token": self.crypto.decrypt(refresh_enc) if refresh_enc else "",
            "oauth_token_url": _row_get(row, "oauth_token_url", ""),
            "from_addr": row["from_addr"],
            "to_addrs": [a.strip() for a in (row["to_addrs"] or "").split(",") if a.strip()],
        }

    def process_pending(self, now=None) -> int:
        now_dt = now or utcnow()
        now_iso = iso(now_dt)
        cfg = self._active_config()
        if cfg is None:
            return 0
        rows = self.db.all(
            "SELECT * FROM notification_events WHERE status='pending' "
            "AND (next_retry_at IS NULL OR next_retry_at <= ?) ORDER BY id ASC",
            (now_iso,),
        )
        sent = 0
        for ev in rows:
            import json
            payload = json.loads(ev["payload_json"])
            subject, text, html = build_message(ev["event_type"], payload)
            sender = self.graph_sender if cfg.get("delivery_method") == "graph" else self.sender
            try:
                sender.send(cfg, subject, text, html)
                with self.db.session() as conn:
                    conn.execute(
                        "UPDATE notification_events SET status='sent', sent_at=?, last_error=NULL "
                        "WHERE id=?", (iso(), ev["id"]),
                    )
                sent += 1
            except Exception as exc:  # noqa: BLE001
                rc = int(ev["retry_count"]) + 1
                if rc >= self.max_retries:
                    status = "failed"
                    next_retry = None
                else:
                    status = "pending"
                    next_retry = iso(utcnow() + datetime.timedelta(seconds=60 * rc))
                with self.db.session() as conn:
                    conn.execute(
                        "UPDATE notification_events SET status=?, retry_count=?, next_retry_at=?, "
                        "last_error=? WHERE id=?",
                        (status, rc, next_retry, str(exc)[:500], ev["id"]),
                    )
        return sent


def _json_dumps(obj) -> str:
    import json
    return json.dumps(obj, ensure_ascii=False, default=str)
