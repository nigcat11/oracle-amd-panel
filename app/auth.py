"""管理员认证：PBKDF2 密码哈希、首次初始化、会话签名、CSRF。"""
import os
import json
import time
import hmac
import base64
import sqlite3
import hashlib
import datetime

ITERATIONS = 260000


# ------------------------- 密码哈希 -------------------------
def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def hash_password(password: str, iterations: int = ITERATIONS) -> str:
    salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return "pbkdf2_sha256${}${}${}".format(iterations, _b64(salt), _b64(dk))


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, iters, salt_b64, hash_b64 = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(hash_b64)
        dk = hashlib.pbkdf2_hmac("sha256", (password or "").encode("utf-8"), salt, int(iters))
        return hmac.compare_digest(dk, expected)
    except Exception:
        return False


# ------------------------- 初始化状态 -------------------------
def is_initialized(db) -> bool:
    conn = db.connect()
    try:
        row = conn.execute("SELECT value FROM app_settings WHERE key='initialized'").fetchone()
        if row is not None:
            return True
        cnt = conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"]
        return cnt > 0
    finally:
        conn.close()


def setup_admin(db, username: str, password: str) -> bool:
    """原子初始化管理员。

    使用 BEGIN IMMEDIATE + 唯一约束（app_settings 主键 + users.username 唯一）
    保证并发首次初始化只有一个请求成功。
    """
    conn = db.connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        marker = conn.execute("SELECT value FROM app_settings WHERE key='initialized'").fetchone()
        if marker is not None:
            conn.rollback()
            return False
        cnt = conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"]
        if cnt > 0:
            conn.rollback()
            return False
        now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        conn.execute(
            "INSERT INTO users(username, password_hash, created_at) VALUES(?,?,?)",
            (username, hash_password(password), now),
        )
        conn.execute("INSERT INTO app_settings(key, value) VALUES('initialized','1')")
        conn.commit()
        return True
    except (sqlite3.IntegrityError, sqlite3.OperationalError):
        conn.rollback()
        return False
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def create_admin_from_env(db, username: str, password: str) -> bool:
    """若 .env 显式提供 PANEL_ADMIN_PASSWORD，则首次启动用它初始化。"""
    if not password:
        return False
    if is_initialized(db):
        return False
    return setup_admin(db, username or "admin", password)


def authenticate(db, username: str, password: str) -> bool:
    conn = db.connect()
    try:
        row = conn.execute("SELECT password_hash FROM users WHERE username=?", (username,)).fetchone()
        if row is None:
            return False
        return verify_password(password, row["password_hash"])
    finally:
        conn.close()


# ------------------------- 会话与 CSRF -------------------------
def _sign(body: bytes, secret: str) -> bytes:
    return hmac.new(secret.encode("utf-8"), body, hashlib.sha256).digest()


def sign_session(payload: dict, secret: str) -> str:
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    b64 = base64.urlsafe_b64encode(body).rstrip(b"=")
    sig = base64.urlsafe_b64encode(_sign(b64, secret)).rstrip(b"=")
    return b64.decode("ascii") + "." + sig.decode("ascii")


def parse_session(token: str, secret: str) -> dict:
    if not token or "." not in token:
        return None
    try:
        b64_str, sig_str = token.split(".", 1)
        b64 = b64_str.encode("ascii")
        expected = _sign(b64, secret)
        provided = base64.urlsafe_b64decode(sig_str + "=" * (-len(sig_str) % 4))
        if not hmac.compare_digest(expected, provided):
            return None
        body = base64.urlsafe_b64decode(b64_str + "=" * (-len(b64_str) % 4))
        payload = json.loads(body.decode("utf-8"))
        if int(payload.get("exp", 0)) < int(time.time()):
            return None
        return payload
    except Exception:
        return None


def new_csrf_token() -> str:
    return base64.urlsafe_b64encode(os.urandom(24)).rstrip(b"=").decode("ascii")


def create_session(username: str, secret: str, ttl: int):
    """返回 (cookie_value, payload)。cookie_value 已含签名。"""
    now = int(time.time())
    payload = {
        "u": username,
        "c": new_csrf_token(),
        "iat": now,
        "exp": now + int(ttl),
    }
    return sign_session(payload, secret), payload
