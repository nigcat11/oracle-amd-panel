import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import Harness, insert_profile, insert_task, count_tasks, hdr, BASE  # noqa: E402
from app import oci_client  # noqa: E402

APP_DIR = os.path.join(BASE, "app")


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


def _scan(substrings):
    hits = []
    for root, _dirs, files in os.walk(APP_DIR):
        for name in files:
            if not name.endswith((".py", ".js", ".html", ".css")):
                continue
            path = os.path.join(root, name)
            with open(path, "r", encoding="utf-8") as fh:
                text = fh.read()
            for sub in substrings:
                if sub in text:
                    hits.append((path, sub))
    return hits


class SecurityTests(unittest.TestCase):
    def test_no_reserved_public_ip_calls(self):
        hits = _scan(["create_public_ip", "CreatePublicIpDetails", "reserved_public_ip"])
        self.assertEqual(hits, [], "代码中不应出现保留公网 IP 相关调用: {}".format(hits))

    def test_profile_rejects_non_home_region(self):
        with Harness(admin_password="testpass123") as h:
            oci_client.set_test_client(oci_client.FakeOciClient(home_region="us-ashburn-1"))
            csrf = h.login()
            body = {
                "name": "tokyo", "user_ocid": "ocid1.user.oc1..x",
                "tenancy_ocid": "ocid1.tenancy.oc1..x", "fingerprint": "aa:bb",
                "region": "ap-tokyo-1", "pem": "-----BEGIN PRIVATE KEY-----\nX\n-----END PRIVATE KEY-----",
            }
            r = h.client.post("/api/profiles", json=body, headers=hdr(csrf))
            self.assertEqual(r.status_code, 400, r.text)
            data = r.json()
            self.assertEqual(data.get("error"), "region_not_home")
            self.assertEqual(data.get("home_region"), "us-ashburn-1")
            self.assertEqual(data.get("submitted_region"), "ap-tokyo-1")
            self.assertEqual(h.db.one("SELECT COUNT(*) AS c FROM oci_profiles")["c"], 0)

    def test_task_rejects_override_fields(self):
        with Harness(admin_password="testpass123") as h:
            pid = insert_profile(h.db, h.crypto)
            oci_client.set_test_client(oci_client.FakeOciClient())
            csrf = h.login()
            r = h.client.post("/api/tasks", json=payload(pid, force=True), headers=hdr(csrf))
            self.assertEqual(r.status_code, 400, r.text)
            self.assertEqual(count_tasks(h.db), 0)

    def test_readonly_cache_hit_marks_cached(self):
        with Harness(admin_password="testpass123") as h:
            pid = insert_profile(h.db, h.crypto)
            fake = oci_client.FakeOciClient()
            oci_client.set_test_client(fake)
            h.login()
            first = h.client.get("/api/profiles/{}/free-storage".format(pid))
            self.assertEqual(first.status_code, 200, first.text)
            self.assertFalse(first.json()["cached"])
            second = h.client.get("/api/profiles/{}/free-storage".format(pid))
            self.assertTrue(second.json()["cached"])
            self.assertEqual(fake.calls["free_storage"], 1)

    def test_rate_limit_returns_429_without_oci_call(self):
        with Harness(admin_password="testpass123") as h:
            pid = insert_profile(h.db, h.crypto)
            fake = oci_client.FakeOciClient()
            oci_client.set_test_client(fake)
            h.login()
            for _ in range(20):
                r = h.client.get("/api/profiles/{}/free-storage?refresh=1".format(pid))
                self.assertEqual(r.status_code, 200, r.text)
            blocked = h.client.get("/api/profiles/{}/free-storage?refresh=1".format(pid))
            self.assertEqual(blocked.status_code, 429)
            self.assertIn("Retry-After", blocked.headers)
            self.assertEqual(fake.calls["free_storage"], 20)

    def test_failed_task_with_instance_ocid_shows_volume_hint(self):
        with Harness(admin_password="testpass123") as h:
            pid = insert_profile(h.db, h.crypto)
            tid = insert_task(h.db, pid, state="failed", instance_ocid="ocid1.instance.oc1..fixture0001")
            h.login()
            r = h.client.get("/api/tasks/{}".format(tid))
            self.assertEqual(r.status_code, 200, r.text)
            task = r.json()["task"]
            self.assertIsNotNone(task["volume_hint"])
            self.assertIn("启动卷", task["volume_hint"])

    def test_task_rejects_when_amd_count_2(self):
        with Harness(admin_password="testpass123") as h:
            pid = insert_profile(h.db, h.crypto)
            oci_client.set_test_client(oci_client.FakeOciClient(amd_count=2))
            csrf = h.login()
            r = h.client.post("/api/tasks", json=payload(pid), headers=hdr(csrf))
            self.assertEqual(r.status_code, 400, r.text)
            self.assertEqual(count_tasks(h.db), 0)

    def test_api_requires_login(self):
        with Harness(admin_password="testpass123") as h:
            r = h.client.get("/api/tasks")
            self.assertEqual(r.status_code, 401)
            page = h.client.get("/tasks", follow_redirects=False)
            self.assertIn(page.status_code, (302, 303, 307))
            self.assertEqual(page.headers.get("location"), "/login")


if __name__ == "__main__":
    unittest.main()
