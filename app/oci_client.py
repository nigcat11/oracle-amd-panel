"""OCI 客户端封装：RealOciClient / FakeOciClient，错误分类，只读缓存与限流。"""
import os
import time
import json
import time as _time
import hashlib
import tempfile
import threading
import collections
from contextlib import contextmanager

import oci

SHAPE_AMD = "VM.Standard.E2.1.Micro"
SHAPE_ARM = "VM.Standard.A1.Flex"
# 兼容旧引用：SHAPE 默认指向 AMD
SHAPE = SHAPE_AMD
FREE_STORAGE_LIMIT_GB = 200

# AMD：固定 1 OCPU / 1 GB，每租户最多 2 台
AMD_COUNT_LIMIT = 2
AMD_LIMIT = AMD_COUNT_LIMIT  # 兼容旧引用

# ARM（Ampere A1.Flex）：弹性，租户级合计上限 4 OCPU / 24 GB
ARM_OCPU_LIMIT = 4
ARM_MEM_LIMIT = 24
ARM_OCPU_MIN = 1
ARM_OCPU_MAX = 4
ARM_MEM_MIN = 1
ARM_MEM_MAX = 24

SHAPE_META = {
    SHAPE_AMD: {"instance_type": "amd", "label": "AMD Micro", "ocpus": 1, "memory_gb": 1},
    SHAPE_ARM: {"instance_type": "arm", "label": "Ampere A1.Flex",
                "ocpus_min": ARM_OCPU_MIN, "ocpus_max": ARM_OCPU_MAX,
                "memory_min": ARM_MEM_MIN, "memory_max": ARM_MEM_MAX},
}

# 启动卷 VPU（Volume Performance Units, VPUs/GB）
# 10 = Balanced（默认）；20 = Higher Performance；30–120 整数 = Ultra High。
# Lower Cost(0) 不适用于启动卷；高 VPU 非官方承诺免费，可能计费。
VPUS_DEFAULT = 10
VPUS_BALANCED = 10
VPUS_HIGHER = 20
VPUS_ULTRA_MIN = 30
VPUS_ULTRA_MAX = 120
# 允许集合：{10, 20} ∪ [30, 120] 的整数
VPUS_ALLOWED = frozenset((VPUS_BALANCED, VPUS_HIGHER)) | frozenset(range(VPUS_ULTRA_MIN, VPUS_ULTRA_MAX + 1))


def is_allowed_vpus(value) -> bool:
    """判断 vpus_per_gb 是否为允许的整数档位（10、20 或 30–120）。"""
    try:
        num = float(value)
    except (TypeError, ValueError):
        return False
    if num != int(num):
        return False
    return int(num) in VPUS_ALLOWED


def vpus_label(value) -> str:
    try:
        v = int(value)
    except (TypeError, ValueError):
        return ""
    if v == VPUS_BALANCED:
        return "Balanced"
    if v == VPUS_HIGHER:
        return "Higher Performance"
    if VPUS_ULTRA_MIN <= v <= VPUS_ULTRA_MAX:
        return "Ultra High"
    return ""


OS_WHITELIST = ("oracle linux", "ubuntu", "centos")


def _num(value):
    """把整数值的浮点数转成 int，方便展示与比较。"""
    try:
        value = float(value)
    except (TypeError, ValueError):
        return value
    return int(value) if value == int(value) else value

# 只读调用缓存 TTL 与速率上限：call_name -> (ttl_seconds, per_minute_limit)
READ_POLICY = {
    "home_region": (3600, 5),
    "availability_domains": (300, 10),
    "images": (600, 10),
    "free-storage": (60, 20),
    "amd-count": (60, 20),
}


class RateLimitExceeded(Exception):
    def __init__(self, retry_after: int, message: str = "操作过于频繁，请稍后再试"):
        super().__init__(message)
        self.retry_after = max(1, int(retry_after))
        self.message = message


# ------------------------- 缓存与限流 -------------------------
_cache = {}
_rate = collections.defaultdict(collections.deque)
_lock = threading.RLock()


def reset_state() -> None:
    with _lock:
        _cache.clear()
        _rate.clear()
        _clients.clear()
        global _TEST_CLIENT
        _TEST_CLIENT = None


def _param_hash(params) -> str:
    return hashlib.sha256(json.dumps(params, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def cached_read(profile_id, call_name, params, fn, refresh: bool = False):
    """返回 (value, cached: bool, cached_at_epoch: float)。

    缓存命中直接返回，不消耗速率；实际调用 OCI（缓存未命中或强制刷新）前检查速率，
    超过每分钟上限抛 RateLimitExceeded 且不调用 fn。
    """
    ttl, per_min = READ_POLICY.get(call_name, (60, 20))
    key = (profile_id, call_name, _param_hash(params or {}))
    now = time.time()
    with _lock:
        if not refresh:
            hit = _cache.get(key)
            if hit is not None and (now - hit[0]) < ttl:
                return hit[1], True, hit[0]
        dq = _rate[(profile_id, call_name)]
        while dq and (now - dq[0]) > 60:
            dq.popleft()
        if len(dq) >= per_min:
            retry_after = int(60 - (now - dq[0])) + 1
            raise RateLimitExceeded(retry_after)
        dq.append(now)
    # 真实调用放到锁外
    value = fn()
    with _lock:
        _cache[key] = (now, value)
    return value, False, now


# ------------------------- 错误分类 -------------------------
def classify_error(exc) -> str:
    if isinstance(exc, oci.exceptions.ServiceError):
        msg = (exc.message or "").lower()
        code = exc.code or ""
        if exc.status == 429 or code == "TooManyRequests":
            return "rate_limit"
        if "out of host capacity" in msg:
            return "capacity"
        if code == "LimitExceeded" and ("quota" in msg or "limit" in msg):
            return "quota"
        if exc.status in (401, 403):
            return "auth"
        if exc.status == 404:
            return "not_found"
        if exc.status >= 500:
            return "transient_5xx"
        return "hard"
    if isinstance(exc, (oci.exceptions.RequestException, TimeoutError, ConnectionError)):
        return "transient_network"
    return "hard"


def make_service_error(status: int, code: str, message: str):
    # oci.exceptions.ServiceError(status, code, headers, message)
    return oci.exceptions.ServiceError(status, code, {}, message)


# ------------------------- 真实客户端 -------------------------
class RealOciClient:
    def __init__(self, profile: dict):
        self.profile = profile

    @contextmanager
    def _config(self):
        pem = self.profile.get("pem") or ""
        fd, path = tempfile.mkstemp(prefix="oci_key_", suffix=".pem")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(pem)
            os.chmod(path, 0o600)
            cfg = {
                "user": self.profile["user_ocid"],
                "key_file": path,
                "fingerprint": self.profile["fingerprint"],
                "tenancy": self.profile["tenancy_ocid"],
                "region": self.profile["region"],
            }
            yield cfg
        finally:
            try:
                os.remove(path)
            except OSError:
                pass

    def get_home_region(self):
        with self._config() as cfg:
            # 注意：list_region_subscriptions() 属于 oci.identity.IdentityClient；
            # 该 SDK 中不存在独立的 Region 客户端类（原任务书示例为笔误）。
            rc = oci.identity.IdentityClient(cfg)
            subs = rc.list_region_subscriptions(self.profile["tenancy_ocid"]).data
            return next((s.region_name for s in subs if getattr(s, "is_home_region", False)), None)

    def list_availability_domains(self):
        with self._config() as cfg:
            ic = oci.identity.IdentityClient(cfg)
            resp = ic.list_availability_domains(self.profile["tenancy_ocid"])
            return [ad.name for ad in resp.data]

    def list_images(self, shape: str = SHAPE):
        with self._config() as cfg:
            cc = oci.core.ComputeClient(cfg)
            resp = oci.pagination.list_call_get_all_results(
                cc.list_images, self.profile["tenancy_ocid"], shape=shape
            )
            return _filter_images(resp.data)

    def _sum_storage(self, blockstorage_client, compartment_id):
        # 注意：list_boot_volumes / list_volumes 属于 oci.core.BlockstorageClient，
        # ComputeClient 并无这两个方法。
        used = 0
        boots = oci.pagination.list_call_get_all_results(
            blockstorage_client.list_boot_volumes, compartment_id
        )
        used += sum(int(getattr(v, "size_in_gbs", 0) or 0) for v in boots.data)
        vols = oci.pagination.list_call_get_all_results(
            blockstorage_client.list_volumes, compartment_id
        )
        used += sum(int(getattr(v, "size_in_gbs", 0) or 0) for v in vols.data)
        return used

    def fetch_free_storage(self):
        with self._config() as cfg:
            ic = oci.identity.IdentityClient(cfg)
            cc = oci.core.ComputeClient(cfg)
            bc = oci.core.BlockstorageClient(cfg)
            tenancy = self.profile["tenancy_ocid"]
            scope = "multi_compartment"
            warning = None
            try:
                comps = oci.pagination.list_call_get_all_results(
                    ic.list_compartments,
                    tenancy,
                    compartment_id_in_subtree=True,
                    access_level="ACCESSIBLE",
                )
                comp_ids = [tenancy] + [c.id for c in comps.data]
                used = sum(self._sum_storage(bc, cid) for cid in comp_ids)
            except oci.exceptions.ServiceError as exc:
                if exc.status in (401, 403, 404):
                    used = self._sum_storage(bc, tenancy)
                    scope = "single_compartment"
                    warning = ("当前凭据无权跨 compartment 查询，统计仅覆盖配置的 compartment，"
                               "可能不完整。请到 OCI 控制台确认总存储占用后再提交。")
                else:
                    raise
            stats = self._instance_stats(cc, tenancy)
            return {
                "used_gb": int(used),
                "remaining_gb": max(0, FREE_STORAGE_LIMIT_GB - int(used)),
                "limit_gb": FREE_STORAGE_LIMIT_GB,
                "scope": scope,
                "scope_warning": warning,
                "amd_count": stats["amd_count"],
                "amd_limit": AMD_COUNT_LIMIT,
                "arm_ocpus_used": stats["arm_ocpus_used"],
                "arm_mem_used": stats["arm_mem_used"],
                "arm_instance_count": stats["arm_instance_count"],
                "arm_ocpu_limit": ARM_OCPU_LIMIT,
                "arm_mem_limit": ARM_MEM_LIMIT,
            }

    def _instance_stats(self, compute_client, compartment_id):
        resp = oci.pagination.list_call_get_all_results(
            compute_client.list_instances, compartment_id
        )
        amd_count = 0
        arm_ocpus = 0.0
        arm_mem = 0.0
        arm_count = 0
        for inst in resp.data:
            if getattr(inst, "lifecycle_state", None) in ("TERMINATED", "TERMINATING"):
                continue
            shape = getattr(inst, "shape", None)
            if shape == SHAPE_AMD:
                amd_count += 1
            elif shape == SHAPE_ARM:
                sc = getattr(inst, "shape_config", None)
                if sc is not None:
                    arm_ocpus += float(getattr(sc, "ocpus", 0) or 0)
                    arm_mem += float(getattr(sc, "memory_in_gbs", 0) or 0)
                arm_count += 1
        return {
            "amd_count": amd_count,
            "arm_ocpus_used": _num(arm_ocpus),
            "arm_mem_used": _num(arm_mem),
            "arm_instance_count": arm_count,
        }

    def launch_instance(self, compartment_id, availability_domain, image_id,
                        boot_volume_gb, subnet_id, display_name, assign_public_ip=True,
                        shape=SHAPE_AMD, ocpus=None, memory_gb=None, vpus_per_gb=VPUS_DEFAULT):
        from oci.core.models import (
            LaunchInstanceDetails,
            InstanceSourceViaImageDetails,
            CreateVnicDetails,
            LaunchInstanceShapeConfigDetails,
        )
        with self._config() as cfg:
            cc = oci.core.ComputeClient(cfg)
            shape_config = None
            if shape == SHAPE_ARM:
                shape_config = LaunchInstanceShapeConfigDetails(
                    ocpus=float(ocpus or 1),
                    memory_in_gbs=float(memory_gb or 1),
                )
            details = LaunchInstanceDetails(
                compartment_id=compartment_id,
                availability_domain=availability_domain,
                shape=shape,
                shape_config=shape_config,
                display_name=display_name,
                subnet_id=subnet_id,
                source_details=InstanceSourceViaImageDetails(
                    image_id=image_id,
                    boot_volume_size_in_gbs=boot_volume_gb,
                    # 启动卷 VPU 性能档；字段名以实际安装的 oci SDK 为准
                    boot_volume_vpus_per_gb=vpus_per_gb,
                ),
                create_vnic_details=CreateVnicDetails(
                    subnet_id=subnet_id,
                    assign_public_ip=assign_public_ip,
                ),
            )
            return cc.launch_instance(details).data


def _filter_images(images) -> list:
    result = []
    for im in images:
        if getattr(im, "lifecycle_state", None) != "AVAILABLE":
            continue
        os_name = getattr(im, "operating_system", "") or ""
        reason = None
        tags = dict(getattr(im, "freeform_tags", {}) or {})
        defined = getattr(im, "defined_tags", {}) or {}
        flat_tags = " ".join(list(tags.keys()) + list(tags.values())).lower()
        flat_defined = json.dumps(defined, default=str).lower()
        if "always free" in flat_tags or "alwaysfree" in flat_tags or "always free" in flat_defined:
            reason = "Always Free 标记"
        elif os_name.strip().lower() in OS_WHITELIST:
            reason = "OS 白名单"
        else:
            continue
        size_mbs = int(getattr(im, "size_in_mbs", 0) or 0)
        default_gb = max(1, int(round(size_mbs / 1024.0))) if size_mbs else 50
        result.append({
            "id": getattr(im, "id", None),
            "display_name": getattr(im, "display_name", ""),
            "operating_system": os_name,
            "operating_system_version": getattr(im, "operating_system_version", ""),
            "default_boot_gb": default_gb,
            "filter_reason": reason,
        })
    return result


# ------------------------- Fake 客户端（仅测试/沙盒） -------------------------
class FakeOciClient:
    """可配置的假客户端，禁止发起任何真实网络请求。"""

    def __init__(self, home_region="us-ashburn-1", region="us-ashburn-1",
                 availability_domains=None, images=None, used_gb=0,
                 scope="multi_compartment", amd_count=0, launch_effects=None,
                 storage_error=None, success_ocid="ocid1.instance.oc1..fakeFIXTURE0001",
                 arm_images=None, arm_instances=None,
                 arm_ocpus_used=None, arm_mem_used=None, arm_instance_count=None):
        self.home_region = home_region
        self.region = region
        self.availability_domains = availability_domains or ["AD-1", "AD-2", "AD-3"]
        self.images = images or [
            {"id": "ocid1.image.oc1..fake_ol8", "display_name": "Oracle-Linux-8",
             "operating_system": "Oracle Linux", "operating_system_version": "8",
             "default_boot_gb": 50, "filter_reason": "OS 白名单"},
            {"id": "ocid1.image.oc1..fake_ubuntu22", "display_name": "Canonical-Ubuntu-22.04",
             "operating_system": "Ubuntu", "operating_system_version": "22.04",
             "default_boot_gb": 50, "filter_reason": "OS 白名单"},
        ]
        # ARM 架构兼容镜像；未提供时复用默认镜像（仅用于测试）
        self.arm_images = arm_images if arm_images is not None else self.images
        self.used_gb = used_gb
        self.scope = scope
        self.scope_warning = None
        if scope == "single_compartment":
            self.scope_warning = ("当前凭据无权跨 compartment 查询，统计仅覆盖配置的 compartment，"
                                  "可能不完整。请到 OCI 控制台确认总存储占用后再提交。")
        self.amd_count = amd_count
        # ARM 运行态实例（用于统计测试）：[{"ocpus":2,"memory_gb":12,"lifecycle_state":"RUNNING"}, ...]
        self.arm_instances = list(arm_instances or [])
        if arm_ocpus_used is not None:
            self.arm_ocpus_used = arm_ocpus_used
        else:
            self.arm_ocpus_used = sum(float(i.get("ocpus", 0) or 0) for i in self.arm_instances)
        if arm_mem_used is not None:
            self.arm_mem_used = arm_mem_used
        else:
            self.arm_mem_used = sum(float(i.get("memory_gb", 0) or 0) for i in self.arm_instances)
        if arm_instance_count is not None:
            self.arm_instance_count = arm_instance_count
        else:
            self.arm_instance_count = len(self.arm_instances)
        self.launch_effects = collections.deque(launch_effects) if launch_effects else collections.deque(["success"])
        self.storage_error = storage_error
        self.success_ocid = success_ocid
        self.calls = collections.Counter()
        self.last_launch = None
        self.last_images_shape = None

    def get_home_region(self):
        self.calls["get_home_region"] += 1
        return self.home_region

    def list_availability_domains(self):
        self.calls["availability_domains"] += 1
        return list(self.availability_domains)

    def list_images(self, shape=SHAPE):
        self.calls["images"] += 1
        self.last_images_shape = shape
        source = self.arm_images if shape == SHAPE_ARM else self.images
        return [dict(i) for i in source]

    def fetch_free_storage(self):
        self.calls["free_storage"] += 1
        if self.storage_error is not None:
            raise self.storage_error
        return {
            "used_gb": int(self.used_gb),
            "remaining_gb": max(0, FREE_STORAGE_LIMIT_GB - int(self.used_gb)),
            "limit_gb": FREE_STORAGE_LIMIT_GB,
            "scope": self.scope,
            "scope_warning": self.scope_warning,
            "amd_count": int(self.amd_count),
            "amd_limit": AMD_COUNT_LIMIT,
            "arm_ocpus_used": _num(self.arm_ocpus_used),
            "arm_mem_used": _num(self.arm_mem_used),
            "arm_instance_count": int(self.arm_instance_count),
            "arm_ocpu_limit": ARM_OCPU_LIMIT,
            "arm_mem_limit": ARM_MEM_LIMIT,
        }

    def launch_instance(self, **kwargs):
        self.calls["launch_instance"] += 1
        self.last_launch = dict(kwargs)
        if kwargs.get("shape") == SHAPE_ARM:
            # 模拟真实客户端的 shape_config（便于断言 ocpus/memory 透传）
            self.last_launch["shape_config"] = {
                "ocpus": kwargs.get("ocpus"),
                "memory_in_gbs": kwargs.get("memory_gb"),
            }
        # 记录启动卷 VPU（对应真实 SDK 的 InstanceSourceViaImageDetails.boot_volume_vpus_per_gb）
        self.last_launch["boot_volume_vpus_per_gb"] = kwargs.get(
            "vpus_per_gb", kwargs.get("boot_volume_vpus_per_gb", VPUS_DEFAULT)
        )
        effect = self.launch_effects.popleft() if self.launch_effects else "success"
        if isinstance(effect, BaseException):
            raise effect
        if effect == "capacity":
            raise make_service_error(400, "OutOfHostCapacity", "Out of host capacity.")
        if effect == "rate_limit":
            raise make_service_error(429, "TooManyRequests", "Too many requests")
        if effect == "quota":
            raise make_service_error(400, "LimitExceeded", "Quota limit exceeded")
        if effect == "auth":
            raise make_service_error(401, "NotAuthenticated", "Authentication failed")
        if effect == "not_found":
            raise make_service_error(404, "NotAuthorizedOrNotFound", "Resource not found")
        if effect == "transient":
            raise make_service_error(503, "ServiceUnavailable", "Service temporarily unavailable")
        return {"id": self.success_ocid, "lifecycle_state": "PROVISIONING"}


# ------------------------- 客户端工厂 -------------------------
_clients = {}
_TEST_CLIENT = None


def set_test_client(client) -> None:
    global _TEST_CLIENT
    _TEST_CLIENT = client


def get_client(profile: dict):
    if _TEST_CLIENT is not None:
        return _TEST_CLIENT
    pid = profile.get("id")
    if pid is not None and pid in _clients:
        return _clients[pid]
    client = RealOciClient(profile)
    if pid is not None:
        _clients[pid] = client
    return client


def invalidate_profile(pid) -> None:
    _clients.pop(pid, None)
