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


# 无授权费的免费 OS（排除 Windows / Red Hat 等可能计费 OS）
OS_WHITELIST = ("oracle linux", "ubuntu", "centos", "almalinux", "rocky", "debian")
# 明确排除的付费 OS 关键字
OS_EXCLUDED = ("windows", "red hat", "rhel")


def _num(value):
    """把整数值的浮点数转成 int，方便展示与比较。"""
    try:
        value = float(value)
    except (TypeError, ValueError):
        return value
    return int(value) if value == int(value) else value


def _img_get(image, key, default=None):
    """统一读取 SDK Image 对象或测试用 dict 的字段。"""
    if isinstance(image, dict):
        value = image.get(key, default)
    else:
        value = getattr(image, key, default)
    return value


def _err_summary(exc) -> str:
    """把异常转成简短可读摘要（用于 scope_warning）。"""
    if isinstance(exc, oci.exceptions.ServiceError):
        msg = getattr(exc, "message", None) or getattr(exc, "code", "")
        text = "{} (status {})".format(msg, getattr(exc, "status", ""))
    else:
        text = str(exc)
    return (text or exc.__class__.__name__)[:200]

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
            # 不按 shape 硬过滤（否则 Ubuntu 等会被 OCI 过滤掉）；
            # 取该 tenancy 可见的全部镜像，再在本地按 OS 白名单 + 架构过滤。
            resp = oci.pagination.list_call_get_all_results(
                cc.list_images, self.profile["tenancy_ocid"]
            )
            return _filter_images(resp.data, shape)

    def _sum_storage(self, blockstorage_client, compartment_id):
        # 注意：list_boot_volumes / list_volumes 属于 oci.core.BlockstorageClient，
        # ComputeClient 并无这两个方法；且 oci 2.167.3 中这两个方法只接受关键字参数，
        # compartment_id 必须用关键字传入（位置传参会报 "takes 1 positional argument"）。
        used = 0
        boots = oci.pagination.list_call_get_all_results(
            blockstorage_client.list_boot_volumes, compartment_id=compartment_id
        )
        used += sum(int(getattr(v, "size_in_gbs", 0) or 0) for v in boots.data)
        vols = oci.pagination.list_call_get_all_results(
            blockstorage_client.list_volumes, compartment_id=compartment_id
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

            # 1) 列出 compartment；失败则降级为只统计配置 compartment
            comp_ids = [tenancy]
            try:
                comps = oci.pagination.list_call_get_all_results(
                    ic.list_compartments,
                    tenancy,
                    compartment_id_in_subtree=True,
                    access_level="ACCESSIBLE",
                )
                comp_ids = [tenancy] + [c.id for c in comps.data]
            except Exception as exc:  # noqa: BLE001
                scope = "single_compartment"
                warning = ("无法列出所有 compartment（{}），统计仅覆盖配置的 compartment，"
                           "可能不完整。请到 OCI 控制台确认总存储占用后再提交。").format(_err_summary(exc))

            # 2) 逐个 compartment 求和；单个失败跳过，不阻塞其它
            used = 0
            any_success = False
            failures = []
            for cid in comp_ids:
                try:
                    used += self._sum_storage(bc, cid)
                    any_success = True
                except Exception as exc:  # noqa: BLE001
                    failures.append(exc)

            if not any_success:
                used = None
                scope = "unknown"
                first = _err_summary(failures[0]) if failures else "未知错误"
                warning = ("无法获取存储配额：{}。请到 OCI 控制台确认总占用后手动设置启动卷大小。"
                           ).format(first)
            elif failures:
                extra = "部分 compartment 查询失败（{} 个），统计可能不完整：{}".format(
                    len(failures), _err_summary(failures[0]))
                warning = (warning + " " + extra).strip() if warning else extra

            # 3) 实例统计失败不影响主流程，置 0 并附加警告
            try:
                stats = self._instance_stats(cc, tenancy)
            except Exception as exc:  # noqa: BLE001
                stats = {"amd_count": 0, "arm_ocpus_used": 0,
                         "arm_mem_used": 0, "arm_instance_count": 0}
                extra = "实例统计获取失败：{}".format(_err_summary(exc))
                warning = (warning + " " + extra).strip() if warning else extra

            used_gb = None if used is None else int(used)
            remaining_gb = None if used_gb is None else max(0, FREE_STORAGE_LIMIT_GB - used_gb)
            return {
                "used_gb": used_gb,
                "remaining_gb": remaining_gb,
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
                        shape=SHAPE_AMD, ocpus=None, memory_gb=None, vpus_per_gb=VPUS_DEFAULT,
                        ssh_public_key=None, assign_ipv6_ip=False):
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
            metadata = {"ssh_authorized_keys": ssh_public_key} if ssh_public_key else None
            details = LaunchInstanceDetails(
                compartment_id=compartment_id,
                availability_domain=availability_domain,
                shape=shape,
                shape_config=shape_config,
                display_name=display_name,
                subnet_id=subnet_id,
                metadata=metadata,
                source_details=InstanceSourceViaImageDetails(
                    image_id=image_id,
                    boot_volume_size_in_gbs=boot_volume_gb,
                    # 启动卷 VPU 性能档；字段名以实际安装的 oci SDK 为准
                    boot_volume_vpus_per_gb=vpus_per_gb,
                ),
                create_vnic_details=CreateVnicDetails(
                    subnet_id=subnet_id,
                    assign_public_ip=assign_public_ip,
                    assign_ipv6_ip=assign_ipv6_ip,
                ),
            )
            return cc.launch_instance(details).data

    def get_instance_public_ip(self, instance_ocid):
        """best-effort 获取实例主网卡公网 IP；拿不到返回 None。"""
        with self._config() as cfg:
            cc = oci.core.ComputeClient(cfg)
            vn = oci.core.VirtualNetworkClient(cfg)
            tenancy = self.profile["tenancy_ocid"]
            resp = oci.pagination.list_call_get_all_results(
                cc.list_vnic_attachments, compartment_id=tenancy, instance_id=instance_ocid
            )
            for att in resp.data:
                vnic_id = getattr(att, "vnic_id", None)
                if not vnic_id:
                    continue
                vnic = vn.get_vnic(vnic_id).data
                public_ip = getattr(vnic, "public_ip", None)
                if public_ip:
                    return public_ip
        return None


def _filter_images(images, shape=None) -> list:
    """按可用状态、免费 OS 白名单与架构过滤镜像。

    - 保留 lifecycle_state == "AVAILABLE"；
    - 免费 OS 白名单：oracle linux / ubuntu / centos / almalinux / rocky / debian；
      排除 windows / red hat 等可能计费 OS；
    - ARM(shape==SHAPE_ARM)：只保留 display_name/version 含 aarch64/arm 的镜像；
      AMD：排除 display_name 含 aarch64 的镜像（取不到架构信息则保留）。
    """
    result = []
    for im in images:
        if _img_get(im, "lifecycle_state") != "AVAILABLE":
            continue
        os_name = _img_get(im, "operating_system", "") or ""
        os_lower = os_name.strip().lower()
        display_name = _img_get(im, "display_name", "") or ""
        display_lower = display_name.lower()
        version = _img_get(im, "operating_system_version", "") or ""

        # 排除可能计费 OS
        if any(word in os_lower for word in OS_EXCLUDED):
            continue

        # 架构适配
        arch_blob = display_lower + " " + version.lower()
        if shape == SHAPE_ARM:
            if not ("aarch64" in arch_blob or "arm" in arch_blob):
                continue
        elif shape is not None:
            if "aarch64" in display_lower:
                continue

        # Always Free 标签优先；否则免费 OS 白名单
        tags = dict(_img_get(im, "freeform_tags", {}) or {})
        defined = _img_get(im, "defined_tags", {}) or {}
        flat_tags = " ".join(list(tags.keys()) + list(tags.values())).lower()
        flat_defined = json.dumps(defined, default=str).lower()
        if "always free" in flat_tags or "alwaysfree" in flat_tags or "always free" in flat_defined:
            reason = "Always Free 标记"
        elif any(word in os_lower for word in OS_WHITELIST):
            reason = "OS 白名单（免费 OS）"
        else:
            continue

        size_mbs = int(_img_get(im, "size_in_mbs", 0) or 0)
        default_gb = max(1, int(round(size_mbs / 1024.0))) if size_mbs else 50
        result.append({
            "id": _img_get(im, "id"),
            "display_name": display_name,
            "operating_system": os_name,
            "operating_system_version": version,
            "default_boot_gb": default_gb,
            "filter_reason": reason,
            "shape": shape,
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
                 arm_ocpus_used=None, arm_mem_used=None, arm_instance_count=None,
                 public_ip=None):
        self.home_region = home_region
        self.region = region
        self.availability_domains = availability_domains or ["AD-1", "AD-2", "AD-3"]
        self.images = images or [
            {"id": "ocid1.image.oc1..fake_ol8", "display_name": "Oracle-Linux-8",
             "operating_system": "Oracle Linux", "operating_system_version": "8",
             "size_in_mbs": 51200, "lifecycle_state": "AVAILABLE"},
            {"id": "ocid1.image.oc1..fake_centos9", "display_name": "CentOS-Stream-9",
             "operating_system": "CentOS", "operating_system_version": "9",
             "size_in_mbs": 51200, "lifecycle_state": "AVAILABLE"},
            {"id": "ocid1.image.oc1..fake_ubuntu22", "display_name": "Canonical-Ubuntu-22.04",
             "operating_system": "Ubuntu", "operating_system_version": "22.04",
             "size_in_mbs": 51200, "lifecycle_state": "AVAILABLE"},
            {"id": "ocid1.image.oc1..fake_ol8_arm", "display_name": "Oracle-Linux-8-aarch64",
             "operating_system": "Oracle Linux", "operating_system_version": "8 (aarch64)",
             "size_in_mbs": 51200, "lifecycle_state": "AVAILABLE"},
            {"id": "ocid1.image.oc1..fake_ubuntu22_arm", "display_name": "Canonical-Ubuntu-22.04-aarch64",
             "operating_system": "Ubuntu", "operating_system_version": "22.04",
             "size_in_mbs": 51200, "lifecycle_state": "AVAILABLE"},
            {"id": "ocid1.image.oc1..fake_windows", "display_name": "Windows-Server-2022",
             "operating_system": "Windows", "operating_system_version": "2022",
             "size_in_mbs": 51200, "lifecycle_state": "AVAILABLE"},
        ]
        if arm_images:
            self.images = list(self.images) + list(arm_images)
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
        self.public_ip = public_ip
        self.calls = collections.Counter()
        self.last_launch = None
        self.last_images_shape = None

    def get_instance_public_ip(self, instance_ocid):
        self.calls["get_instance_public_ip"] += 1
        return self.public_ip

    def get_home_region(self):
        self.calls["get_home_region"] += 1
        return self.home_region

    def list_availability_domains(self):
        self.calls["availability_domains"] += 1
        return list(self.availability_domains)

    def list_images(self, shape=SHAPE):
        self.calls["images"] += 1
        self.last_images_shape = shape
        return _filter_images(self.images, shape)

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
