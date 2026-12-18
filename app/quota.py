"""免费额度校验公共逻辑（API 与 Worker 共用）。"""
import oci

from . import oci_client

FREE_STORAGE_LIMIT_GB = 200
SINGLE_COMPARTMENT_CAP_GB = 50
AMD_LIMIT = 2


class QuotaError(Exception):
    def __init__(self, code: str, message: str, status: int = 400, extra: dict = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.extra = extra or {}

    def to_payload(self) -> dict:
        payload = {"error": self.code, "message": self.message}
        payload.update(self.extra)
        return payload


def profile_to_creds(profile_row, crypto) -> dict:
    """把数据库 profile 行转换为客户端需要的明文凭据字典（PEM 解密后仅在内存）。"""
    return {
        "id": profile_row["id"],
        "name": profile_row["name"],
        "user_ocid": profile_row["user_ocid"],
        "tenancy_ocid": profile_row["tenancy_ocid"],
        "fingerprint": profile_row["fingerprint"],
        "region": profile_row["region"],
        "home_region": profile_row["home_region"],
        "pem": crypto.decrypt(profile_row["pem_enc"]),
    }


def allowed_max_boot_gb(free_storage: dict) -> int:
    """返回当前允许的最大启动卷大小（GB）。"""
    remaining = int(free_storage.get("remaining_gb", 0) or 0)
    if free_storage.get("scope") == "single_compartment":
        return max(0, min(remaining, SINGLE_COMPARTMENT_CAP_GB))
    return max(0, min(remaining, FREE_STORAGE_LIMIT_GB))


def fetch_free_storage(profile_id, client, refresh: bool = False):
    """返回 (data, cached, cached_at)。data 已补充 cached/cached_at 字段。"""
    data, cached, cached_at = oci_client.cached_read(
        profile_id, "free-storage", {}, client.fetch_free_storage, refresh=refresh
    )
    out = dict(data)
    out["limit_gb"] = FREE_STORAGE_LIMIT_GB
    out["amd_limit"] = AMD_LIMIT
    out["cached"] = bool(cached)
    out["cached_at"] = _epoch_to_iso(cached_at)
    return out, cached, cached_at


def _epoch_to_iso(epoch: float) -> str:
    import datetime
    return datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _cached(profile_id, call_name, params, fn):
    value, _cached_flag, _ts = oci_client.cached_read(profile_id, call_name, params, fn)
    return value


def validate_task_creation(profile_row, payload: dict, client) -> dict:
    """严格按任务书第 9 章顺序校验；失败抛 QuotaError。返回校验后的字段。"""
    if profile_row is None:
        raise QuotaError("profile_not_found", "Profile 不存在")
    if profile_row["validation_status"] != "validated":
        raise QuotaError("profile_not_validated", "Profile 尚未通过 home region 校验，请先在凭据管理页重新校验")

    pid = profile_row["id"]

    # 2. 可用域
    ads = _cached(pid, "availability_domains", {}, client.list_availability_domains)
    ad = (payload.get("availability_domain") or "").strip()
    if ad not in ads:
        raise QuotaError("invalid_availability_domain",
                         "可用域 {} 不属于该 Profile 的可用域列表".format(ad))

    # 3. 镜像白名单
    images = _cached(pid, "images", {"shape": oci_client.SHAPE}, client.list_images)
    image = next((i for i in images if i["id"] == payload.get("image_id")), None)
    if image is None:
        raise QuotaError("invalid_image", "所选镜像不在免费合格镜像列表中")

    # 4. 启动卷不低于镜像默认值
    try:
        boot_gb = int(payload.get("boot_volume_gb"))
    except (TypeError, ValueError):
        raise QuotaError("invalid_boot_volume", "启动卷大小必须是整数 GB")
    if boot_gb < int(image["default_boot_gb"]):
        raise QuotaError(
            "boot_volume_below_default",
            "启动卷大小 {} GB 低于镜像默认值 {} GB".format(boot_gb, image["default_boot_gb"]),
        )

    # 5. 不超过剩余免费额度（含 single_compartment 收紧到 50GB）
    free_storage, _cached_flag, _ts = fetch_free_storage(pid, client, refresh=True)
    remaining = int(free_storage["remaining_gb"])
    max_allowed = allowed_max_boot_gb(free_storage)
    if boot_gb > max_allowed:
        if free_storage.get("scope") == "single_compartment" and remaining > SINGLE_COMPARTMENT_CAP_GB:
            raise QuotaError(
                "boot_volume_exceeds_tightened_limit",
                "统计范围不完整，已收紧可分配额度至 {} GB；当前启动卷 {} GB 超出限制".format(
                    SINGLE_COMPARTMENT_CAP_GB, boot_gb),
                extra={"max_allowed_gb": max_allowed, "scope": "single_compartment"},
            )
        raise QuotaError(
            "boot_volume_exceeds_remaining",
            "启动卷大小 {} GB 超过剩余免费存储 {} GB".format(boot_gb, remaining),
            extra={"remaining_gb": remaining, "max_allowed_gb": max_allowed},
        )

    # 6. AMD 配额
    if int(free_storage.get("amd_count", 0)) >= AMD_LIMIT:
        raise QuotaError("amd_quota_full", "AMD 免费实例配额已满（{}/{}）".format(AMD_LIMIT, AMD_LIMIT),
                         extra={"amd_count": free_storage.get("amd_count"), "amd_limit": AMD_LIMIT})

    return {
        "profile_id": pid,
        "display_name": (payload.get("display_name") or "").strip() or "amd-free",
        "availability_domain": ad,
        "image_id": image["id"],
        "boot_volume_gb": boot_gb,
        "subnet_id": (payload.get("subnet_id") or "").strip(),
        "retry_interval_secs": int(payload.get("retry_interval_secs") or 60),
        "notify_on_success": 1 if payload.get("notify_on_success", True) else 0,
        "assigned_public_ip": bool(payload.get("assign_public_ip", True)),
        "image": image,
        "free_storage": free_storage,
    }
