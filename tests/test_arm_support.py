import os
import sys
import datetime
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import (  # noqa: E402
    Harness, FakeNotifier, new_memory_db, insert_profile, insert_task, count_tasks, hdr,
)
from app import oci_client  # noqa: E402
from app.crypto import Crypto  # noqa: E402
from app.task_worker import run_due_tasks  # noqa: E402
from app.db import utcnow  # noqa: E402


ARM = oci_client.SHAPE_ARM
AMD = oci_client.SHAPE_AMD


def payload(profile_id, **over):
    data = {
        "profile_id": profile_id,
        "display_name": "arm-free-test",
        "availability_domain": "AD-1",
        "image_id": "ocid1.image.oc1..fake_ol8_arm",
        "boot_volume_gb": 50,
        "subnet_id": "ocid1.subnet.oc1..fixture",
        "retry_interval_secs": 60,
        "notify_on_success": True,
        "assign_public_ip": True,
        "instance_type": "arm",
        "ocpus": 2,
        "memory_gb": 12,
    }
    data.update(over)
    return data


class ArmQuotaTests(unittest.TestCase):
    def _setup(self, fake):
        h = Harness(admin_password="testpass123").__enter__()
        self.addCleanup(h.__exit__, None, None, None)
        pid = insert_profile(h.db, h.crypto)
        oci_client.set_test_client(fake)
        csrf = h.login()
        return h, pid, csrf

    def test_arm_create_passes(self):
        fake = oci_client.FakeOciClient()
        h, pid, csrf = self._setup(fake)
        r = h.client.post("/api/tasks", json=payload(pid), headers=hdr(csrf))
        self.assertEqual(r.status_code, 200, r.text)
        task = r.json()["task"]
        self.assertEqual(task["instance_type"], "arm")
        self.assertEqual(task["shape"], ARM)
        self.assertEqual(task["ocpus"], 2)
        self.assertEqual(task["memory_gb"], 12)
        self.assertEqual(count_tasks(h.db), 1)
        # 镜像按 ARM shape 拉取
        self.assertEqual(fake.last_images_shape, ARM)
        row = h.db.one("SELECT * FROM tasks WHERE id=?", (task["id"],))
        self.assertEqual(row["shape"], ARM)
        self.assertEqual(row["ocpus"], 2)
        self.assertEqual(row["memory_gb"], 12)

    def test_arm_reject_over_ocpu(self):
        fake = oci_client.FakeOciClient(arm_instances=[{"ocpus": 3, "memory_gb": 6}])
        h, pid, csrf = self._setup(fake)
        r = h.client.post("/api/tasks", json=payload(pid, ocpus=2, memory_gb=6), headers=hdr(csrf))
        self.assertEqual(r.status_code, 400, r.text)
        self.assertEqual(r.json().get("error"), "arm_quota_full")
        self.assertEqual(count_tasks(h.db), 0)

    def test_arm_reject_over_memory(self):
        fake = oci_client.FakeOciClient(arm_instances=[{"ocpus": 2, "memory_gb": 20}])
        h, pid, csrf = self._setup(fake)
        r = h.client.post("/api/tasks", json=payload(pid, ocpus=2, memory_gb=6), headers=hdr(csrf))
        self.assertEqual(r.status_code, 400, r.text)
        self.assertEqual(r.json().get("error"), "arm_quota_full")
        self.assertEqual(count_tasks(h.db), 0)

    def test_invalid_instance_type_rejected(self):
        fake = oci_client.FakeOciClient()
        h, pid, csrf = self._setup(fake)
        r = h.client.post("/api/tasks", json=payload(pid, instance_type="gpu"), headers=hdr(csrf))
        self.assertEqual(r.status_code, 400, r.text)
        self.assertEqual(r.json().get("error"), "invalid_instance_type")
        self.assertEqual(count_tasks(h.db), 0)

    def test_arm_invalid_specs_rejected(self):
        fake = oci_client.FakeOciClient()
        h, pid, csrf = self._setup(fake)
        bad_ocpu = h.client.post("/api/tasks", json=payload(pid, ocpus=5), headers=hdr(csrf))
        self.assertEqual(bad_ocpu.status_code, 400, bad_ocpu.text)
        self.assertEqual(bad_ocpu.json().get("error"), "invalid_arm_ocpus")
        bad_mem = h.client.post("/api/tasks", json=payload(pid, memory_gb=25), headers=hdr(csrf))
        self.assertEqual(bad_mem.status_code, 400, bad_mem.text)
        self.assertEqual(bad_mem.json().get("error"), "invalid_arm_memory")
        self.assertEqual(count_tasks(h.db), 0)

    def test_wizard_shows_arm_tip(self):
        with Harness(admin_password="testpass123") as h:
            h.login()
            r = h.client.get("/wizard")
            self.assertEqual(r.status_code, 200, r.text)
            html = r.text
            self.assertIn("ARM", html)
            self.assertIn("VM.Standard.A1.Flex", html)
            self.assertIn("4 OCPU / 24 GB", html)
            self.assertIn("升级号", html)


class ArmWorkerTests(unittest.TestCase):
    def test_fake_arm_launch_params(self):
        oci_client.reset_state()
        db = new_memory_db()
        crypto = Crypto(b"k" * 32)
        pid = insert_profile(db, crypto)
        tid = insert_task(db, pid, state="pending", instance_type="arm",
                          shape=ARM, ocpus=2, memory_gb=12)
        fake = oci_client.FakeOciClient()
        oci_client.set_test_client(fake)
        notifier = FakeNotifier()
        run_due_tasks(db, crypto, notifier, now=utcnow() + datetime.timedelta(seconds=10))
        row = db.one("SELECT * FROM tasks WHERE id=?", (tid,))
        self.assertEqual(row["state"], "created")
        self.assertEqual(fake.last_launch.get("shape"), ARM)
        self.assertEqual(fake.last_launch.get("ocpus"), 2)
        self.assertEqual(fake.last_launch.get("memory_gb"), 12)
        shape_config = fake.last_launch.get("shape_config") or {}
        self.assertEqual(shape_config.get("ocpus"), 2)
        self.assertEqual(shape_config.get("memory_in_gbs"), 12)


if __name__ == "__main__":
    unittest.main()
