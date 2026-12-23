"""OAuth2 授权码流程的进程内 state 临时存储。

- key = 随机 state；value = 本次授权所需的私有配置（含 client_secret）+ 会话绑定信息；
- TTL 约 15 分钟；state 一次性使用（callback 时取出即删除，防重放）。
"""
import time
import secrets
import threading

TTL_SECONDS = 900

_STORE = {}
_LOCK = threading.Lock()


def _purge_locked(now: float) -> None:
    expired = [k for k, v in _STORE.items() if (now - v.get("created_at", 0)) >= TTL_SECONDS]
    for key in expired:
        _STORE.pop(key, None)


def create_state(config: dict, csrf: str, username: str) -> str:
    now = time.time()
    state = secrets.token_urlsafe(24)
    with _LOCK:
        _purge_locked(now)
        _STORE[state] = {
            "config": dict(config),
            "csrf": csrf,
            "username": username,
            "created_at": now,
        }
    return state


def take_state(state: str):
    """取出并删除 state（一次性）。不存在或过期返回 None。"""
    if not state:
        return None
    now = time.time()
    with _LOCK:
        _purge_locked(now)
        entry = _STORE.pop(state, None)
    if entry is None:
        return None
    if (now - entry.get("created_at", 0)) >= TTL_SECONDS:
        return None
    return entry


def reset() -> None:
    with _LOCK:
        _STORE.clear()
