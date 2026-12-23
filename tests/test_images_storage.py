import os
import sys
import unittest
from types import SimpleNamespace
from contextlib import contextmanager
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import oci  # noqa: E402
from app import oci_client, quota  # noqa: E402
from app.oci_client import (  # noqa: E402
    RealOciClient, FakeOciClient, _filter_images, SHAPE_AMD, SHAPE_ARM,
)


def _img(id, os_name, version, state="AVAILABLE", display=None, size=51200):
    return SimpleNamespace(
        id=id, operating_system=os_name, operating_system_version=version,
        lifecycle_state=state, display_name=display or "{} {}".format(os_name, version),
        size_in_mbs=size, freeform_tags={}, defined_tags={},
    )


CATALOG = [
    _img("ol", "Oracle Linux", "8", display="Oracle-Linux-8"),
    _img("ubuntu", "Ubuntu", "22.04", display="Canonical-Ubuntu-22.04"),
    _img("centos", "CentOS", "9", display="CentOS-Stream-9"),
    _img("alma", "AlmaLinux", "9", display="AlmaLinux-9"),
    _img("rocky", "Rocky Linux", "9", display="Rocky-Linux-9"),
    _img("debian", "Debian", "12", display="Debian-12"),
    _img("windows", "Windows", "2022", display="Windows-Server-2022"),
    _img("redhat", "Red Hat Enterprise Linux", "9", display="RHEL-9"),
    _img("arm_ol", "Oracle Linux", "8", display="Oracle-Linux-8-aarch64"),
    _img("arm_ubuntu", "Ubuntu", "22.04", display="Canonical-Ubuntu-22.04-aarch64"),
    _img("disabled", "Ubuntu", "22.04", state="DISABLED", display="Canonical-Ubuntu-22.04"),
]


class ImageFilterTests(unittest.TestCase):
    def test_amd_includes_ubuntu_and_excludes_aarch64(self):
        result = _filter_images(CATALOG, SHAPE_AMD)
        ids = {i["id"] for i in result}
        displays = [i["display_name"].lower() for i in result]
        self.assertIn("ubuntu", ids)
        self.assertIn("centos", ids)
        self.assertIn("alma", ids)
        self.assertIn("rocky", ids)
        self.assertIn("debian", ids)
        self.assertFalse(any("aarch64" in d for d in displays), "AMD 不应包含 aarch64 镜像")
        self.assertNotIn("windows", ids)
        self.assertNotIn("redhat", ids)
        self.assertNotIn("disabled", ids)
        for item in result:
            self.assertEqual(item["default_boot_gb"], 50)

    def test_arm_only_aarch64(self):
        result = _filter_images(CATALOG, SHAPE_ARM)
        ids = {i["id"] for i in result}
        self.assertEqual(ids, {"arm_ol", "arm_ubuntu"})
        for item in result:
            self.assertIn("aarch64", item["display_name"].lower())

    def test_fake_client_shape_specific_catalog(self):
        fake = FakeOciClient()
        amd = fake.list_images(SHAPE_AMD)
        arm = fake.list_images(SHAPE_ARM)
        self.assertTrue(any(i["operating_system"] == "Ubuntu" for i in amd))
        self.assertFalse(any("aarch64" in i["display_name"].lower() for i in amd))
        self.assertTrue(arm)
        self.assertTrue(all("aarch64" in i["display_name"].lower() for i in arm))


# ---------------- Bug 2: 存储统计健壮性 ----------------

@contextmanager
def _dummy_config():
    yield {}


class _DummyClient:
    def __init__(self, config=None):
        pass


def _service_error(status, code, message):
    return oci.exceptions.ServiceError(status, code, {}, message)


class StorageRobustnessTests(unittest.TestCase):
    def _client(self, sum_fn, stats_fn=None, comps=None, comps_error=None):
        client = RealOciClient({
            "pem": "x", "user_ocid": "u", "tenancy_ocid": "T",
            "fingerprint": "f", "region": "r",
        })
        client._config = _dummy_config
        client._sum_storage = sum_fn
        client._instance_stats = stats_fn or (lambda cc, cid: {
            "amd_count": 0, "arm_ocpus_used": 0, "arm_mem_used": 0, "arm_instance_count": 0,
        })

        class _FakeIdentity:
            def __init__(self, config=None):
                pass

            def list_compartments(self, *args, **kwargs):
                if comps_error is not None:
                    raise comps_error
                return SimpleNamespace(data=[SimpleNamespace(id=c) for c in (comps or [])])

        patches = [
            mock.patch.object(oci.identity, "IdentityClient", _FakeIdentity),
            mock.patch.object(oci.core, "ComputeClient", _DummyClient),
            mock.patch.object(oci.core, "BlockstorageClient", _DummyClient),
            mock.patch.object(oci.pagination, "list_call_get_all_results",
                              side_effect=lambda fn, *a, **k: fn(*a, **k)),
        ]
        return client, patches

    def test_partial_compartment_failure_returns_others(self):
        sums = {"T": 100, "c1": 20}

        def _sum(bc, cid):
            if cid == "c2":
                raise _service_error(429, "LimitExceeded", "配额查询被限流")
            return sums[cid]

        client, patches = self._client(_sum, comps=["c1", "c2"])
        for p in patches:
            p.start()
        try:
            data = client.fetch_free_storage()
        finally:
            for p in patches:
                p.stop()
        self.assertEqual(data["used_gb"], 120)
        self.assertEqual(data["remaining_gb"], 80)
        self.assertEqual(data["scope"], "multi_compartment")
        self.assertIn("部分 compartment 查询失败", data["scope_warning"])

    def test_all_compartment_failures_unknown(self):
        def _sum(bc, cid):
            raise TimeoutError("timeout")

        client, patches = self._client(_sum, comps=["c1"])
        for p in patches:
            p.start()
        try:
            data = client.fetch_free_storage()
        finally:
            for p in patches:
                p.stop()
        self.assertIsNone(data["used_gb"])
        self.assertIsNone(data["remaining_gb"])
        self.assertEqual(data["scope"], "unknown")
        self.assertIn("无法获取存储配额", data["scope_warning"])

    def test_list_compartments_failure_degrades_to_single(self):
        def _sum(bc, cid):
            return 50

        client, patches = self._client(_sum, comps_error=_service_error(403, "NotAuthorized", "no perm"))
        for p in patches:
            p.start()
        try:
            data = client.fetch_free_storage()
        finally:
            for p in patches:
                p.stop()
        self.assertEqual(data["used_gb"], 50)
        self.assertEqual(data["scope"], "single_compartment")
        self.assertIn("无法列出所有 compartment", data["scope_warning"])

    def test_instance_stats_failure_does_not_raise(self):
        def _sum(bc, cid):
            return 30

        def _stats(cc, cid):
            raise _service_error(429, "TooManyRequests", "stats limited")

        client, patches = self._client(_sum, stats_fn=_stats, comps=["c1"])
        for p in patches:
            p.start()
        try:
            data = client.fetch_free_storage()
        finally:
            for p in patches:
                p.stop()
        self.assertEqual(data["used_gb"], 60)
        self.assertEqual(data["amd_count"], 0)
        self.assertEqual(data["arm_ocpus_used"], 0)
        self.assertIn("实例统计获取失败", data["scope_warning"])

    def test_allowed_max_boot_gb_none(self):
        self.assertIsNone(quota.allowed_max_boot_gb({"remaining_gb": None, "scope": "unknown"}))
        self.assertIsNone(quota.allowed_max_boot_gb({"scope": "unknown"}))
        self.assertEqual(quota.allowed_max_boot_gb({"remaining_gb": 150, "scope": "multi_compartment"}), 150)
        self.assertEqual(quota.allowed_max_boot_gb({"remaining_gb": 190, "scope": "single_compartment"}), 50)


if __name__ == "__main__":
    unittest.main()
