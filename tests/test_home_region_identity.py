import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

import oci.identity  # noqa: E402

from app.oci_client import RealOciClient  # noqa: E402


class _FakeIdentityClient:
    """最小 IdentityClient 桩：只实现 get_home_region 需要的方法。"""

    def __init__(self, config=None):
        self.config = config
        self.calls = []

    def list_region_subscriptions(self, tenancy_ocid):
        self.calls.append(tenancy_ocid)
        return SimpleNamespace(data=[
            SimpleNamespace(region_name="us-ashburn-1", is_home_region=True),
            SimpleNamespace(region_name="ap-tokyo-1", is_home_region=False),
        ])


PROFILE = {
    "pem": "-----BEGIN PRIVATE KEY-----\nFAKE\n-----END PRIVATE KEY-----",
    "user_ocid": "u",
    "tenancy_ocid": "t",
    "fingerprint": "f",
    "region": "us-ashburn-1",
}


class HomeRegionIdentityTests(unittest.TestCase):
    def test_get_home_region_uses_identity_client(self):
        with mock.patch.object(oci.identity, "IdentityClient", _FakeIdentityClient):
            region = RealOciClient(dict(PROFILE)).get_home_region()
        self.assertEqual(region, "us-ashburn-1")

    def test_get_home_region_does_not_raise_attribute_error(self):
        with mock.patch.object(oci.identity, "IdentityClient", _FakeIdentityClient):
            try:
                RealOciClient(dict(PROFILE)).get_home_region()
            except AttributeError as exc:  # 回归：不应再出现 Region 客户端相关 AttributeError
                self.fail("get_home_region 抛出 AttributeError: {}".format(exc))

    def test_source_has_no_region_client_reference(self):
        source_path = os.path.join(BASE, "app", "oci_client.py")
        with open(source_path, "r", encoding="utf-8") as fh:
            source = fh.read()
        self.assertNotIn("RegionClient", source)


if __name__ == "__main__":
    unittest.main()
