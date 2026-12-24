import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import oci  # noqa: E402
from app.oci_client import RealOciClient  # noqa: E402

PROFILE = {
    "pem": "-----BEGIN PRIVATE KEY-----\nFAKE\n-----END PRIVATE KEY-----",
    "user_ocid": "u", "tenancy_ocid": "t", "fingerprint": "f", "region": "us-ashburn-1",
}

COMPARTMENT = "ocid1.compartment.oc1..fixture"


class KwOnlyBlockstorageClient:
    """模拟 oci 2.167.3：list_boot_volumes/list_volumes 只接受关键字参数。"""

    def __init__(self):
        self.boot_calls = []
        self.volume_calls = []

    def list_boot_volumes(self, **kwargs):
        if kwargs.get("compartment_id") != COMPARTMENT:
            raise AssertionError("compartment_id 必须以关键字传入且正确")
        self.boot_calls.append(kwargs)
        return SimpleNamespace(data=[
            SimpleNamespace(size_in_gbs=30),
            SimpleNamespace(size_in_gbs=10),
        ])

    def list_volumes(self, **kwargs):
        if kwargs.get("compartment_id") != COMPARTMENT:
            raise AssertionError("compartment_id 必须以关键字传入且正确")
        self.volume_calls.append(kwargs)
        return SimpleNamespace(data=[SimpleNamespace(size_in_gbs=20)])


def _passthrough(fn, *args, **kwargs):
    return fn(*args, **kwargs)


class StorageKeywordArgsTests(unittest.TestCase):
    def test_sum_storage_uses_keyword_compartment_id(self):
        fake = KwOnlyBlockstorageClient()
        with mock.patch.object(oci.pagination, "list_call_get_all_results", _passthrough):
            used = RealOciClient(dict(PROFILE))._sum_storage(fake, COMPARTMENT)
        self.assertEqual(used, 60)  # 30 + 10 + 20
        self.assertEqual(fake.boot_calls[0]["compartment_id"], COMPARTMENT)
        self.assertEqual(fake.volume_calls[0]["compartment_id"], COMPARTMENT)

    def test_positional_call_would_fail(self):
        # 证明关键字-only 的 fake 确实会拒绝位置传参（保证上面测试有效）
        fake = KwOnlyBlockstorageClient()
        with mock.patch.object(oci.pagination, "list_call_get_all_results", _passthrough):
            with self.assertRaises(TypeError):
                oci.pagination.list_call_get_all_results(fake.list_boot_volumes, COMPARTMENT)


if __name__ == "__main__":
    unittest.main()
