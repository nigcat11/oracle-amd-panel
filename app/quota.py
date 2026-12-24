"""免费额度校验公共逻辑（API 与 Worker 共用）。"""
import oci

from . import oci_client

FREE_STORAGE_LIMIT_GB = oci_client.FREE_STORAGE_LIMIT_GB
SINGLE_COMPARTMENT_CAP_GB = 50
AMD_LIMIT = oci_client.AMD_COUNT_LIMIT
ARM_OCPU_LIMIT = oci_client.ARM_OCPU_LIMIT
ARM_MEM_LIMIT = oci_client.ARM_MEM_LIMIT


def _fmt_num(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return str(value)
    return str(int(value)) if value == int(value) else str(value)


def _parse_int_field(payload, key, lo, hi, err_code, label):
    raw = payload.get(key)
    if raw is None or raw == "":
        raise QuotaError(err_code, "{} 必填且为 {}-{} 的整数".format(label, lo, hi))
    try:
        val = float(raw)
    except (TypeError, ValueError):
        raise QuotaError(err_code, "{} 必须为 {}-{} 的整数".format(label, lo, hi))
    if val != int(val) or int(val) < lo or int(val) > hi:
        raise QuotaError(err_code, "{} 必须为 {}-{} 的整数".format(label, lo, hi))
    return int(val)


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


def _profile_get(row, key, default=None):
    try:
        if key not in row.keys():
            return default
        value = row[key]
    except Exception:  # noqa: BLE001
        return default
    return default if value is None else value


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


def allowed_max_boot_gb(free_storage: dict):
    """返回当前允许的最大启动卷大小（GB）；存储未知时返回 None。"""
    remaining = free_storage.get("remaining_gb")
    if remaining is None:
        return None
    remaining = int(remaining)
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
    out.setdefault("arm_ocpu_limit", ARM_OCPU_LIMIT)
    out.setdefault("arm_mem_limit", ARM_MEM_LIMIT)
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
    """严格顺序校验；失败抛 QuotaError。返回校验后的字段（含 instance_type/shape/ocpus/memory_gb）。"""
    if profile_row is None:
        raise QuotaError("profile_not_found", "Profile 不存在")
    if profile_row["validation_status"] != "validated":
        raise QuotaError("profile_not_validated", "Profile 尚未通过 home region 校验，请先在凭据管理页重新校验")

    pid = profile_row["id"]

    # 1.0 SSH 公钥：向导传入优先，否则回退 Profile 默认公钥
    ssh_public_key = (payload.get("ssh_public_key") or "").strip()
    if not ssh_public_key:
        ssh_public_key = (_profile_get(profile_row, "ssh_public_key", "") or "").strip()
    if not ssh_public_key:
        raise QuotaError("missing_ssh_key", "请填写或生成 SSH 公钥（也可在 Profile 中设置默认公钥）")
    if not ssh_public_key.startswith(("ssh-rsa", "ssh-ed25519", "ecdsa-sha2-")):
        raise QuotaError("invalid_ssh_key", "SSH 公钥格式非法：需以 ssh-rsa / ssh-ed25519 / ecdsa-sha2- 开头")
    assign_ipv6 = 1 if payload.get("assign_ipv6") else 0

    # 1. 实例类型与规格
    instance_type = (payload.get("instance_type") or "amd").strip().lower()
    if instance_type not in ("amd", "arm"):
        raise QuotaError("invalid_instance_type", "instance_type 只能是 amd 或 arm")
    if instance_type == "arm":
        shape = oci_client.SHAPE_ARM
        ocpus = _parse_int_field(payload, "ocpus", oci_client.ARM_OCPU_MIN, oci_client.ARM_OCPU_MAX,
                                 "invalid_arm_ocpus", "ARM OCPU")
        memory_gb = _parse_int_field(payload, "memory_gb", oci_client.ARM_MEM_MIN, oci_client.ARM_MEM_MAX,
                                     "invalid_arm_memory", "ARM 内存(GB)")
    else:
        shape = oci_client.SHAPE_AMD
        ocpus = None
        memory_gb = None

    # 2. 可用域
    ads = _cached(pid, "availability_domains", {}, client.list_availability_domains)
    ad = (payload.get("availability_domain") or "").strip()
    if ad not in ads:
        raise QuotaError("invalid_availability_domain",
                         "可用域 {} 不属于该 Profile 的可用域列表".format(ad))

    # 3. 镜像白名单（按所选 shape 拉取架构兼容镜像）
    images = _cached(pid, "images", {"shape": shape}, lambda: client.list_images(shape))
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

    # 4.1 启动卷 VPU 性能档（默认 10；允许 10、20 或 30–120 的整数）
    raw_vpus = payload.get("vpus_per_gb", oci_client.VPUS_DEFAULT)
    if raw_vpus is None or raw_vpus == "":
        vpus_per_gb = oci_client.VPUS_DEFAULT
    else:
        try:
            vpus_num = float(raw_vpus)
        except (TypeError, ValueError):
            raise QuotaError("invalid_vpus", "VPU 性能档非法：仅支持 10、20 或 30–120")
        if vpus_num != int(vpus_num) or int(vpus_num) not in oci_client.VPUS_ALLOWED:
            raise QuotaError("invalid_vpus", "VPU 性能档非法：仅支持 10、20 或 30–120")
        vpus_per_gb = int(vpus_num)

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

    # 6. 配额（AMD 台数 / ARM 租户级 OCPU 与内存合计）
    if instance_type == "amd":
        if int(free_storage.get("amd_count", 0)) >= AMD_LIMIT:
            raise QuotaError("amd_quota_full", "AMD 免费实例配额已满（{}/{}）".format(AMD_LIMIT, AMD_LIMIT),
                             extra={"amd_count": free_storage.get("amd_count"), "amd_limit": AMD_LIMIT})
    else:
        used_ocpus = float(free_storage.get("arm_ocpus_used", 0) or 0)
        used_mem = float(free_storage.get("arm_mem_used", 0) or 0)
        if used_ocpus + ocpus > ARM_OCPU_LIMIT or used_mem + memory_gb > ARM_MEM_LIMIT:
            raise QuotaError(
                "arm_quota_full",
                "ARM 免费额度不足：已用 OCPU {}/{}、内存 {}/{} GB；本次申请 {} OCPU / {} GB".format(
                    _fmt_num(used_ocpus), ARM_OCPU_LIMIT, _fmt_num(used_mem), ARM_MEM_LIMIT, ocpus, memory_gb),
                extra={
                    "arm_ocpus_used": oci_client._num(used_ocpus),
                    "arm_mem_used": oci_client._num(used_mem),
                    "arm_ocpu_limit": ARM_OCPU_LIMIT,
                    "arm_mem_limit": ARM_MEM_LIMIT,
                    "requested_ocpus": ocpus,
                    "requested_memory_gb": memory_gb,
                },
            )

    return {
        "profile_id": pid,
        "instance_type": instance_type,
        "shape": shape,
        "ocpus": ocpus,
        "memory_gb": memory_gb,
        "display_name": (payload.get("display_name") or "").strip() or "free-instance",
        "availability_domain": ad,
        "image_id": image["id"],
        "boot_volume_gb": boot_gb,
        "vpus_per_gb": vpus_per_gb,
        "ssh_public_key": ssh_public_key,
        "assign_ipv6": assign_ipv6,
        "subnet_id": (payload.get("subnet_id") or "").strip(),
        "retry_interval_secs": int(payload.get("retry_interval_secs") or 60),
        "notify_on_success": 1 if payload.get("notify_on_success", True) else 0,
        "assigned_public_ip": bool(payload.get("assign_public_ip", True)),
        "image": image,
        "free_storage": free_storage,
    }
