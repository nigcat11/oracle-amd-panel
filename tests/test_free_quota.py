import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import Harness, insert_profile, count_tasks, hdr  # noqa: E402
from app import oci_client, quota  # noqa: E402


def payload(profile_id, **over):
    data = {
        "profile_id": profile_id,
        "display_name": "amd-free-test",
        "availability_domain": "AD-1",
        "image_id": "ocid1.image.oc1..fake_ol8",
        "boot_volume_gb": 50,
        "subnet_id": "ocid1.subnet.oc1..fixture",
        "retry_interval_secs": 60,
        "notify_on_success": True,
        "assign_public_ip": True,
    }
    data.update(over)
    return data


class FreeQuotaTests(unittest.TestCase):
    def _setup(self, fake):
        h = Harness(admin_password="testpass123").__enter__()
        self.addCleanup(h.__exit__, None, None, None)
        pid = insert_profile(h.db, h.crypto)
        oci_client.set_test_client(fake)
        csrf = h.login()
        return h, pid, csrf

    def test_task_rejects_boot_volume_below_image_default(self):
        fake = oci_client.FakeOciClient()
        h, pid, csrf = self._setup(fake)
        r = h.client.post("/api/tasks", json=payload(pid, boot_volume_gb=10), headers=hdr(csrf))
        self.assertEqual(r.status_code, 400, r.text)
        self.assertEqual(r.json().get("error"), "boot_volume_below_default")
        self.assertEqual(count_tasks(h.db), 0)

    def test_total_free_storage_over_200_rejected(self):
        fake = oci_client.FakeOciClient(used_gb=180)
        h, pid, csrf = self._setup(fake)
        r = h.client.post("/api/tasks", json=payload(pid, boot_volume_gb=50), headers=hdr(csrf))
        self.assertEqual(r.status_code, 400, r.text)
        self.assertEqual(r.json().get("error"), "boot_volume_exceeds_remaining")
        self.assertEqual(count_tasks(h.db), 0)

    def test_amd_count_2_rejected(self):
        fake = oci_client.FakeOciClient(amd_count=2)
        h, pid, csrf = self._setup(fake)
        r = h.client.post("/api/tasks", json=payload(pid), headers=hdr(csrf))
        self.assertEqual(r.status_code, 400, r.text)
        self.assertEqual(r.json().get("error"), "amd_quota_full")
        self.assertEqual(count_tasks(h.db), 0)

    def test_free_storage_single_compartment_tightens_limit(self):
        fake = oci_client.FakeOciClient(used_gb=10, scope="single_compartment")
        h, pid, csrf = self._setup(fake)
        r = h.client.get("/api/profiles/{}/free-storage".format(pid))
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        self.assertEqual(data["scope"], "single_compartment")
        self.assertEqual(data["max_boot_gb"], 50)
        self.assertIsNotNone(data["scope_warning"])

        over = h.client.post("/api/tasks", json=payload(pid, boot_volume_gb=60), headers=hdr(csrf))
        self.assertEqual(over.status_code, 400, over.text)
        self.assertEqual(over.json().get("error"), "boot_volume_exceeds_tightened_limit")
        self.assertEqual(count_tasks(h.db), 0)

        ok = h.client.post("/api/tasks", json=payload(pid, boot_volume_gb=50), headers=hdr(csrf))
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertEqual(count_tasks(h.db), 1)

    def test_task_rejects_boot_volume_over_remaining(self):
        fake = oci_client.FakeOciClient(used_gb=190)
        h, pid, csrf = self._setup(fake)
        r = h.client.post("/api/tasks", json=payload(pid, boot_volume_gb=50), headers=hdr(csrf))
        self.assertEqual(r.status_code, 400, r.text)
        self.assertEqual(count_tasks(h.db), 0)

    def test_allowed_max_boot_gb(self):
        self.assertEqual(quota.allowed_max_boot_gb({"remaining_gb": 150, "scope": "multi_compartment"}), 150)
        self.assertEqual(quota.allowed_max_boot_gb({"remaining_gb": 190, "scope": "single_compartment"}), 50)
        self.assertEqual(quota.allowed_max_boot_gb({"remaining_gb": 20, "scope": "single_compartment"}), 20)


if __name__ == "__main__":
    unittest.main()
