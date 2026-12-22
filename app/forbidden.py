# SELFCHECK-ALLOW-DENYLIST
"""防绕过字段拒绝清单，集中维护。

本文件是唯一允许出现这些字段名的位置；selfcheck 跳过本文件。
任何创建请求若携带这些字段，后端一律返回 400 并拒绝创建。
"""
FORBIDDEN_FIELDS = (
    "force",
    "override",
    "skip_validation",
    "ignore_quota",
    "ignore_free_tier",
    "allow_paid",
    "confirm_paid",
    "bypass",
    "unsafe",
)


def find_forbidden(payload: dict):
    if not isinstance(payload, dict):
        return []
    return [key for key in payload.keys() if key in FORBIDDEN_FIELDS]
