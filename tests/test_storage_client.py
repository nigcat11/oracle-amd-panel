import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

import oci.core  # noqa: E402
import oci.identity  # noqa: E402
import oci.pagination  # noqa: E402

from app.oci_client import RealOciClient  # noqa: E402


PROFILE = {
    "pem": "-----BEGIN PRIVATE KEY-----\nFAKE\n-----END PRIVATE KEY-----",
    "user_ocid": "u",
    "tenancy_ocid": "t",
    "fingerprint": "f",
    "region": "us-ashburn-1",
}


class StorageClientStaticTests(unittest.TestCase):
    def test_source_uses_blockstorage_client(self):
        source_path = os.path.join(BASE, "app", "oci_client.py")
        with open(source_path, "r", encoding="utf-8") as fh:
            source = fh.read()
        self.assertIn("BlockstorageClient", source)
        self.assertNotIn("compute_client.list_boot_volumes", source)
        self.assertNotIn("compute_client.list_volumes", source)

    def test_sdk_capabilities(self):
        self.assertTrue(hasattr(oci.core.BlockstorageClient, "list_boot_volumes"))
        self.assertTrue(hasattr(oci.core.BlockstorageClient, "list_volumes"))
        self.assertFalse(hasattr(oci.core.ComputeClient, "list_volumes"))
        self.assertFalse(hasattr(oci.core.ComputeClient, "list_boot_volumes"))


class _FakeIdentityClient:
    def __init__(self, config=None):
        pass

    def list_compartments(self, *args, **kwargs):
        return SimpleNamespace(data=[])


class _FakeComputeClient:
    def __init__(self, config=None):
        pass

    def list_instances(self, *args, **kwargs):
        return SimpleNamespace(data=[])


class _FakeBlockstorageClient:
    def __init__(self, config=None):
        pass

    def list_boot_volumes(self, **kwargs):
        assert kwargs.get("compartment_id"), "compartment_id 必须用关键字传入"
        return SimpleNamespace(data=[SimpleNamespace(size_in_gbs=30)])

    def list_volumes(self, **kwargs):
        assert kwargs.get("compartment_id"), "compartment_id 必须用关键字传入"
        return SimpleNamespace(data=[SimpleNamespace(size_in_gbs=20)])


def _fake_paginate(fn, *args, **kwargs):
    return fn(*args, **kwargs)


class StorageClientFetchTests(unittest.TestCase):
    def test_fetch_free_storage_uses_blockstorage_without_attribute_error(self):
        with mock.patch.object(oci.identity, "IdentityClient", _FakeIdentityClient), \
                mock.patch.object(oci.core, "ComputeClient", _FakeComputeClient), \
                mock.patch.object(oci.core, "BlockstorageClient", _FakeBlockstorageClient), \
                mock.patch.object(oci.pagination, "list_call_get_all_results", _fake_paginate):
            data = RealOciClient(dict(PROFILE)).fetch_free_storage()
        self.assertEqual(data["used_gb"], 50)
        self.assertEqual(data["remaining_gb"], 150)
        self.assertEqual(data["limit_gb"], 200)


if __name__ == "__main__":
    unittest.main()
