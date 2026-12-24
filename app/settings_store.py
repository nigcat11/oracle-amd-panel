"""app_settings 键值读取与「错误通知」设置。"""

ERROR_NOTIFY_DEFAULTS = {
    "error_notify_enabled": "1",
    "error_notify_min_errors": "3",
    "error_notify_interval_minutes": "30",
}


def _value(db, key, default):
    try:
        row = db.one("SELECT value FROM app_settings WHERE key=?", (key,))
    except Exception:  # noqa: BLE001
        return default
    return row["value"] if row is not None else default


def get_error_notify_settings(db) -> dict:
    enabled_raw = str(_value(db, "error_notify_enabled",
                             ERROR_NOTIFY_DEFAULTS["error_notify_enabled"])).strip().lower()
    enabled = enabled_raw in ("1", "true", "yes", "on")
    try:
        min_errors = int(_value(db, "error_notify_min_errors",
                                ERROR_NOTIFY_DEFAULTS["error_notify_min_errors"]) or 3)
    except (TypeError, ValueError):
        min_errors = 3
    try:
        interval = int(_value(db, "error_notify_interval_minutes",
                              ERROR_NOTIFY_DEFAULTS["error_notify_interval_minutes"]) or 30)
    except (TypeError, ValueError):
        interval = 30
    return {
        "enabled": enabled,
        "min_errors": max(1, min_errors),
        "interval": max(1, interval),
    }


def set_error_notify_settings(db, enabled, min_errors, interval) -> None:
    pairs = {
        "error_notify_enabled": "1" if enabled else "0",
        "error_notify_min_errors": str(int(min_errors)),
        "error_notify_interval_minutes": str(int(interval)),
    }
    with db.session() as conn:
        for key, value in pairs.items():
            conn.execute(
                "INSERT INTO app_settings(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )
