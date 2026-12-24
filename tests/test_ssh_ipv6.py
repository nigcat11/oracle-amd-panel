import os
import sys
import base64
import sqlite3
import tempfile
import datetime
import unittest
from types import SimpleNamespace
from contextlib import contextmanager
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import (  # noqa: E402
    Harness, hdr, insert_profile, insert_task, new_memory_db, FakeNotifier,
)
import oci  # noqa: E402
from app import oci_client  # noqa: E402
from app.oci_client import RealOciClient  # noqa: E402
from app.crypto import Crypto  # noqa: E402
from app.db import Database, iso, utcnow  # noqa: E402
from app.task_worker import run_due_tasks  # noqa: E402

SSH_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKeyMaterial oci-panel"


def task_payload(profile_id, **over):
    data = {
        "profile_id": profile_id,
        "display_name": "ssh-test",
        "availability_domain": "AD-1",
        "image_id": "ocid1.image.oc1..fake_ol8",
        "boot_volume_gb": 50,
        "subnet_id": "ocid1.subnet.oc1..fixture",
        "retry_interval_secs": 60,
        "notify_on_success": True,
        "assign_public_ip": True,
        "instance_type": "amd",
        "ssh_public_key": SSH_KEY,
        "assign_ipv6": True,
    }
    data.update(over)
    return data


class SshKeygenTests(unittest.TestCase):
    def test_keygen_returns_ed25519_pair(self):
        with Harness(admin_password="testpass123") as h:
            csrf = h.login()
            r = h.client.post("/api/profiles/ssh-keygen", json={}, headers=hdr(csrf))
            self.assertEqual(r.status_code, 200, r.text)
            data = r.json()
            self.assertTrue(data["public_key"].startswith("ssh-ed25519 "))
            base64.b64decode(data["public_key"].split()[1])
            self.assertIn("BEGIN OPENSSH PRIVATE KEY", data["private_key"])

    def test_keygen_requires_login(self):
        with Harness(admin_password="testpass123") as h:
            r = h.client.post("/api/profiles/ssh-keygen", json={})
            self.assertEqual(r.status_code, 401)


@contextmanager
def _dummy_config():
    yield {}


class LaunchInstanceMetadataTests(unittest.TestCase):
    def _launch(self, ssh_public_key, assign_ipv6):
        captured = {}

        class _FakeCC:
            def __init__(self, config=None):
                pass

            def launch_instance(self, details):
                captured["details"] = details
                return SimpleNamespace(data=SimpleNamespace(id="ocid1.instance.oc1..fixture"))

        client = RealOciClient({
            "pem": "x", "user_ocid": "u", "tenancy_ocid": "t",
            "fingerprint": "f", "region": "us-ashburn-1",
        })
        client._config = _dummy_config
        with mock.patch.object(oci.core, "ComputeClient", _FakeCC):
            client.launch_instance(
                compartment_id="t", availability_domain="AD-1", image_id="img",
                boot_volume_gb=50, subnet_id="subnet", display_name="x",
                ssh_public_key=ssh_public_key, assign_ipv6_ip=assign_ipv6,
            )
        return captured["details"]

    def test_metadata_and_ipv6_true(self):
        details = self._launch(SSH_KEY, True)
        self.assertEqual(details.metadata, {"ssh_authorized_keys": SSH_KEY})
        self.assertTrue(details.create_vnic_details.assign_ipv6_ip)

    def test_metadata_none_and_ipv6_false(self):
        details = self._launch(None, False)
        self.assertIsNone(details.metadata)
        self.assertFalse(details.create_vnic_details.assign_ipv6_ip)


class TaskSshIpv6Tests(unittest.TestCase):
    def _setup(self, ssh_public_key=SSH_KEY):
        h = Harness(admin_password="testpass123").__enter__()
        self.addCleanup(h.__exit__, None, None, None)
        pid = insert_profile(h.db, h.crypto, ssh_public_key=ssh_public_key)
        oci_client.set_test_client(oci_client.FakeOciClient())
        csrf = h.login()
        return h, pid, csrf

    def test_create_task_stores_ssh_and_ipv6(self):
        h, pid, csrf = self._setup()
        r = h.client.post("/api/tasks", json=task_payload(pid), headers=hdr(csrf))
        self.assertEqual(r.status_code, 200, r.text)
        task = r.json()["task"]
        self.assertEqual(task["ssh_public_key"], SSH_KEY)
        self.assertTrue(task["assign_ipv6"])
        self.assertIsNone(task["public_ip"])
        row = h.db.one("SELECT ssh_public_key, assign_ipv6 FROM tasks WHERE id=?", (task["id"],))
        self.assertEqual(row["ssh_public_key"], SSH_KEY)
        self.assertEqual(row["assign_ipv6"], 1)

    def test_invalid_ssh_key_rejected(self):
        h, pid, csrf = self._setup()
        r = h.client.post("/api/tasks", json=task_payload(pid, ssh_public_key="ssh-bad-key"), headers=hdr(csrf))
        self.assertEqual(r.status_code, 400, r.text)
        self.assertEqual(r.json().get("error"), "invalid_ssh_key")

    def test_missing_ssh_key_rejected(self):
        h, pid, csrf = self._setup(ssh_public_key=None)
        body = task_payload(pid)
        body.pop("ssh_public_key")
        r = h.client.post("/api/tasks", json=body, headers=hdr(csrf))
        self.assertEqual(r.status_code, 400, r.text)
        self.assertEqual(r.json().get("error"), "missing_ssh_key")

    def test_profile_uses_stored_default_key(self):
        h, pid, csrf = self._setup()  # profile has default SSH_KEY
        body = task_payload(pid)
        body.pop("ssh_public_key")
        r = h.client.post("/api/tasks", json=body, headers=hdr(csrf))
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["task"]["ssh_public_key"], SSH_KEY)


class ProfileSshKeyTests(unittest.TestCase):
    def test_update_and_list_default_key(self):
        with Harness(admin_password="testpass123") as h:
            pid = insert_profile(h.db, h.crypto, ssh_public_key=None)
            csrf = h.login()
            r = h.client.post("/api/profiles/%d/ssh-key" % pid,
                              json={"ssh_public_key": SSH_KEY}, headers=hdr(csrf))
            self.assertEqual(r.status_code, 200, r.text)
            got = h.client.get("/api/profiles").json()["profiles"]
            prof = next(p for p in got if p["id"] == pid)
            self.assertEqual(prof["ssh_public_key"], SSH_KEY)


class MigrationTests(unittest.TestCase):
    def test_old_tables_get_new_columns(self):
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "old.db")
        conn = sqlite3.connect(path)
        conn.execute("""CREATE TABLE oci_profiles (
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE NOT NULL, user_ocid TEXT NOT NULL,
            tenancy_ocid TEXT NOT NULL, fingerprint TEXT NOT NULL, region TEXT NOT NULL,
            home_region TEXT NOT NULL, pem_enc TEXT NOT NULL, validation_status TEXT,
            last_validated_at TEXT, created_at TEXT NOT NULL)""")
        conn.execute("""CREATE TABLE tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT, profile_id INTEGER NOT NULL, display_name TEXT NOT NULL,
            availability_domain TEXT NOT NULL, image_id TEXT NOT NULL, boot_volume_gb INTEGER NOT NULL,
            subnet_id TEXT NOT NULL, retry_interval_secs INTEGER NOT NULL DEFAULT 60,
            notify_on_success INTEGER NOT NULL DEFAULT 1, state TEXT NOT NULL, instance_ocid TEXT,
            last_error TEXT, consecutive_capacity INTEGER NOT NULL DEFAULT 0,
            consecutive_429 INTEGER NOT NULL DEFAULT 0, consecutive_transient INTEGER NOT NULL DEFAULT 0,
            next_attempt_at TEXT, volume_hint_shown INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
        conn.execute("INSERT INTO oci_profiles(name,user_ocid,tenancy_ocid,fingerprint,region,home_region,"
                     "pem_enc,created_at) VALUES('old','u','t','f','r','r','enc',?)", (iso(),))
        conn.execute("INSERT INTO tasks(profile_id,display_name,availability_domain,image_id,boot_volume_gb,"
                     "subnet_id,state,created_at,updated_at) VALUES(1,'old','AD-1','img',50,'s','created',?,?)",
                     (iso(), iso()))
        conn.commit()
        conn.close()
        db = Database(path)
        db.init_schema()
        conn = sqlite3.connect(path)
        task_cols = [r[1] for r in conn.execute("PRAGMA table_info(tasks)")]
        prof_cols = [r[1] for r in conn.execute("PRAGMA table_info(oci_profiles)")]
        conn.close()
        for c in ("ssh_public_key", "assign_ipv6", "public_ip"):
            self.assertIn(c, task_cols)
        self.assertIn("ssh_public_key", prof_cols)
        row = db.one("SELECT assign_ipv6, public_ip, ssh_public_key FROM tasks WHERE display_name='old'")
        self.assertEqual(row["assign_ipv6"], 0)
        self.assertIsNone(row["public_ip"])
        self.assertIsNone(row["ssh_public_key"])


class WorkerPublicIpTests(unittest.TestCase):
    def test_worker_passes_ssh_ipv6_and_records_public_ip(self):
        oci_client.reset_state()
        db = new_memory_db()
        crypto = Crypto(b"k" * 32)
        pid = insert_profile(db, crypto)
        tid = insert_task(db, pid, state="pending", ssh_public_key=SSH_KEY, assign_ipv6=1)
        fake = oci_client.FakeOciClient(public_ip="203.0.113.9")
        oci_client.set_test_client(fake)
        run_due_tasks(db, crypto, FakeNotifier(), now=utcnow() + datetime.timedelta(seconds=10))
        row = db.one("SELECT state, public_ip FROM tasks WHERE id=?", (tid,))
        self.assertEqual(row["state"], "created")
        self.assertEqual(row["public_ip"], "203.0.113.9")
        self.assertEqual(fake.last_launch.get("ssh_public_key"), SSH_KEY)
        self.assertTrue(fake.last_launch.get("assign_ipv6_ip"))


if __name__ == "__main__":
    unittest.main()
