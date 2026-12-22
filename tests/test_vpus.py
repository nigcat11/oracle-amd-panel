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


def payload(profile_id, **over):
    data = {
        "profile_id": profile_id,
        "display_name": "vpus-test",
        "availability_domain": "AD-1",
        "image_id": "ocid1.image.oc1..fake_ol8",
        "boot_volume_gb": 50,
        "subnet_id": "ocid1.subnet.oc1..fixture",
        "retry_interval_secs": 60,
        "notify_on_success": True,
        "assign_public_ip": True,
        "instance_type": "amd",
    }
    data.update(over)
    return data


class VpusQuotaTests(unittest.TestCase):
    def _setup(self, fake):
        h = Harness(admin_password="testpass123").__enter__()
        self.addCleanup(h.__exit__, None, None, None)
        pid = insert_profile(h.db, h.crypto)
        oci_client.set_test_client(fake)
        csrf = h.login()
        return h, pid, csrf

    def test_vpus_20_create_and_launch(self):
        fake = oci_client.FakeOciClient()
        h, pid, csrf = self._setup(fake)
        r = h.client.post("/api/tasks", json=payload(pid, vpus_per_gb=20), headers=hdr(csrf))
        self.assertEqual(r.status_code, 200, r.text)
        task = r.json()["task"]
        self.assertEqual(task["vpus_per_gb"], 20)
        row = h.db.one("SELECT vpus_per_gb FROM tasks WHERE id=?", (task["id"],))
        self.assertEqual(row["vpus_per_gb"], 20)
        # 后台执行创建，断言 Fake 收到 boot_volume_vpus_per_gb=20
        run_due_tasks(h.db, h.crypto, None, now=utcnow() + datetime.timedelta(seconds=10))
        self.assertEqual(h.db.one("SELECT state FROM tasks WHERE id=?", (task["id"],))["state"], "created")
        self.assertEqual(fake.last_launch.get("boot_volume_vpus_per_gb"), 20)
        self.assertEqual(fake.last_launch.get("vpus_per_gb"), 20)

    def test_default_vpus_is_10(self):
        fake = oci_client.FakeOciClient()
        h, pid, csrf = self._setup(fake)
        r = h.client.post("/api/tasks", json=payload(pid), headers=hdr(csrf))
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["task"]["vpus_per_gb"], 10)
        row = h.db.one("SELECT vpus_per_gb FROM tasks WHERE id=?", (r.json()["task"]["id"],))
        self.assertEqual(row["vpus_per_gb"], 10)

    def test_invalid_vpus_rejected(self):
        fake = oci_client.FakeOciClient()
        h, pid, csrf = self._setup(fake)
        for bad in (0, 25, 121, -5, 15.5):
            r = h.client.post("/api/tasks", json=payload(pid, vpus_per_gb=bad), headers=hdr(csrf))
            self.assertEqual(r.status_code, 400, "vpus={} -> {}".format(bad, r.text))
            self.assertEqual(r.json().get("error"), "invalid_vpus")
        self.assertEqual(count_tasks(h.db), 0)

    def test_wizard_shows_vpu_controls_and_warning(self):
        with Harness(admin_password="testpass123") as h:
            h.login()
            r = h.client.get("/wizard")
            self.assertEqual(r.status_code, 200, r.text)
            html = r.text
            for kw in ["VPU", "Balanced", "Higher Performance", "非官方承诺免费",
                       "可能产生额外费用", "消费预警", "以账单为准"]:
                self.assertIn(kw, html, "向导缺少 VPU 文案：{}".format(kw))


class VpusWorkerTests(unittest.TestCase):
    def test_worker_passes_vpus_to_launch(self):
        oci_client.reset_state()
        db = new_memory_db()
        crypto = Crypto(b"k" * 32)
        pid = insert_profile(db, crypto)
        tid = insert_task(db, pid, state="pending", vpus_per_gb=40)
        fake = oci_client.FakeOciClient()
        oci_client.set_test_client(fake)
        run_due_tasks(db, crypto, FakeNotifier(), now=utcnow() + datetime.timedelta(seconds=10))
        self.assertEqual(db.one("SELECT state FROM tasks WHERE id=?", (tid,))["state"], "created")
        self.assertEqual(fake.last_launch.get("boot_volume_vpus_per_gb"), 40)


if __name__ == "__main__":
    unittest.main()
