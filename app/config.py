"""读取系统级 .env 配置。

.env 只放系统级配置（加密主密钥、会话密钥、监听地址/端口、可选初始管理员密码、
数据库路径），绝不放 OCI 凭据或 SMTP 密码。
"""
import os
import base64
from dataclasses import dataclass
from typing import Optional

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENV_PATH = os.path.join(BASE_DIR, ".env")


def load_env_file(path: str = ENV_PATH) -> None:
    """极简 .env 解析器（不依赖 python-dotenv）。

    已存在于真实环境中的变量优先级更高，不会被 .env 覆盖。
    """
    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            os.environ.setdefault(key, val)


def _as_bool(value: Optional[str], default: bool = False) -> bool:
    if value is None:
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "on")


@dataclass
class Settings:
    encryption_key_b64: str
    session_secret: str
    admin_username: str = "admin"
    admin_password: Optional[str] = None
    db_path: str = os.path.join(BASE_DIR, "data", "panel.db")
    host: str = "127.0.0.1"
    port: int = 8000
    start_worker: bool = True
    start_notifier: bool = True
    session_ttl_seconds: int = 86400
    cookie_secure: bool = False

    @property
    def encryption_key(self) -> bytes:
        try:
            key = base64.b64decode(self.encryption_key_b64, validate=True)
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError("PANEL_ENCRYPTION_KEY 不是合法的 base64 字符串") from exc
        if len(key) != 32:
            raise RuntimeError("PANEL_ENCRYPTION_KEY 必须是 32 字节的 base64")
        return key


def load_settings() -> Settings:
    load_env_file()
    key = (os.environ.get("PANEL_ENCRYPTION_KEY") or "").strip()
    secret = (os.environ.get("PANEL_SESSION_SECRET") or "").strip()
    if not key:
        raise RuntimeError("缺少 PANEL_ENCRYPTION_KEY，拒绝启动")
    if not secret:
        raise RuntimeError("缺少 PANEL_SESSION_SECRET，拒绝启动")
    admin_password = (os.environ.get("PANEL_ADMIN_PASSWORD") or "").strip() or None
    settings = Settings(
        encryption_key_b64=key,
        session_secret=secret,
        admin_username=(os.environ.get("PANEL_ADMIN_USERNAME") or "admin").strip() or "admin",
        admin_password=admin_password,
        db_path=os.environ.get("PANEL_DB_PATH") or os.path.join(BASE_DIR, "data", "panel.db"),
        host=os.environ.get("PANEL_HOST") or "127.0.0.1",
        port=int(os.environ.get("PANEL_PORT") or 8000),
        start_worker=_as_bool(os.environ.get("PANEL_START_WORKER"), True),
        start_notifier=_as_bool(os.environ.get("PANEL_START_NOTIFIER"), True),
        session_ttl_seconds=int(os.environ.get("PANEL_SESSION_TTL") or 86400),
        cookie_secure=_as_bool(os.environ.get("PANEL_COOKIE_SECURE"), False),
    )
    # 提前校验加密密钥，密钥缺失/非法时拒绝启动
    settings.encryption_key
    return settings
