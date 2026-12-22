"""邮件通知：SMTP 发送、事件幂等、失败重试。"""
import ssl
import smtplib
import sqlite3
import datetime
from email.message import EmailMessage

from .db import iso, utcnow


class SmtpSendError(Exception):
    def __init__(self, stage: str, message: str):
        super().__init__(message)
        self.stage = stage  # connect/auth/from/to/send
        self.message = message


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
                if username:
                    server.login(username, password)
            except smtplib.SMTPAuthenticationError as exc:
                raise SmtpSendError("auth", "SMTP 认证失败：{}".format(exc))
            except Exception as exc:  # noqa: BLE001
                raise SmtpSendError("connect", "SMTP 握手失败：{}".format(exc))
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


class Notifier:
    def __init__(self, db, crypto, sender=None, max_retries: int = 3):
        self.db = db
        self.crypto = crypto
        self.sender = sender or SmtpSender()
        self.max_retries = max_retries

    def enqueue(self, task_id, event_type: str, payload: dict) -> str:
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
        import json
        return {
            "host": row["host"],
            "port": row["port"],
            "encryption": row["encryption"],
            "username": row["username"],
            "password": self.crypto.decrypt(row["password_enc"]),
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
            try:
                self.sender.send(cfg, subject, text, html)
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
