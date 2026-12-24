import os
import sys
import sqlite3
import tempfile
import datetime
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import (  # noqa: E402
    Harness, hdr, new_memory_db, insert_profile, insert_task, insert_smtp, FakeNotifier,
)
from app.crypto import Crypto  # noqa: E402
from app.db import Database, iso, utcnow  # noqa: E402
from app.notifier import Notifier, FakeSender, build_message  # noqa: E402
from app.task_worker import _maybe_error_notify  # noqa: E402
from app import settings_store  # noqa: E402


class ErrorNotifySettingsApiTests(unittest.TestCase):
    def test_defaults_and_roundtrip(self):
        with Harness(admin_password="testpass123") as h:
            csrf = h.login()
            d = h.client.get("/api/notifications/settings").json()
            self.assertEqual(d, {"enabled": True, "min_errors": 3, "interval": 30})

            r = h.client.post("/api/notifications/settings", json={
                "error_notify_enabled": False,
                "error_notify_min_errors": 5,
                "error_notify_interval_minutes": 10,
            }, headers=hdr(csrf))
            self.assertEqual(r.status_code, 200, r.text)
            self.assertFalse(r.json()["enabled"])
            self.assertEqual(r.json()["min_errors"], 5)
            self.assertEqual(r.json()["interval"], 10)
            self.assertEqual(h.client.get("/api/notifications/settings").json()["min_errors"], 5)

    def test_invalid_values_rejected(self):
        with Harness(admin_password="testpass123") as h:
            csrf = h.login()
            for payload, err in [
                ({"error_notify_min_errors": 0}, "invalid_min_errors"),
                ({"error_notify_interval_minutes": 0}, "invalid_interval"),
                ({"error_notify_min_errors": "abc"}, "invalid_min_errors"),
            ]:
                r = h.client.post("/api/notifications/settings", json=payload, headers=hdr(csrf))
                self.assertEqual(r.status_code, 400, r.text)
                self.assertEqual(r.json().get("error"), err)


class GetSmtpFieldsTests(unittest.TestCase):
    def test_get_smtp_returns_fields_for_backfill(self):
        with Harness(admin_password="testpass123") as h:
            insert_smtp(h.db, h.crypto, delivery_method="smtp")
            h.login()
            cfg = h.client.get("/api/notifications/smtp").json()["configs"][0]
            for key in ("id", "name", "delivery_method", "host", "port", "encryption",
                        "username", "auth_method", "oauth_client_id", "oauth_token_url",
                        "from_addr", "to_addrs", "enabled", "last_result", "last_error", "updated_at"):
                self.assertIn(key, cfg)
            self.assertTrue(cfg["updated_at"])


class ErrorNotifyHelperTests(unittest.TestCase):
    def setUp(self):
        self.db = new_memory_db()
        self.crypto = Crypto(b"k" * 32)
        self.pid = insert_profile(self.db, self.crypto)

    def _make_task(self, **over):
        tid = insert_task(self.db, self.pid, state="pending", **over)
        return self.db.one("SELECT * FROM tasks WHERE id=?", (tid,))

    def _call(self, task, notifier, now_iso="2026-01-01T00:00:00.000000Z", kind="capacity"):
        _maybe_error_notify(self.db, notifier, task, kind, "OutOfHostCapacity",
                            "完整错误信息 out of host capacity", now_iso, "2026-01-01T00:30:00.000000Z")

    def test_threshold_triggers_and_resets(self):
        settings_store.set_error_notify_settings(self.db, True, 3, 9999)
        task = self._make_task()
        notifier = FakeNotifier()
        for i in range(2):
            self._call(task, notifier, now_iso="2026-01-01T00:%02d:00.000000Z" % i)
            row = self.db.one("SELECT error_notify_count, error_notify_last_at FROM tasks WHERE id=?", (task["id"],))
            self.assertEqual(row["error_notify_count"], i + 1)
            self.assertIsNone(row["error_notify_last_at"])
        self.assertEqual(len(notifier.events), 0)
        self._call(task, notifier, now_iso="2026-01-01T00:02:00.000000Z")
        self.assertEqual(len(notifier.events), 1)
        tid, etype, payload = notifier.events[0]
        self.assertEqual(etype, "task_error")
        self.assertEqual(payload["error_kind"], "capacity")
        self.assertIn("完整错误信息", payload["message"])
        row = self.db.one("SELECT error_notify_count, error_notify_last_at FROM tasks WHERE id=?", (task["id"],))
        self.assertEqual(row["error_notify_count"], 0)
        self.assertEqual(row["error_notify_last_at"], "2026-01-01T00:02:00.000000Z")

    def test_elapsed_triggers(self):
        settings_store.set_error_notify_settings(self.db, True, 9999, 30)
        old = iso(utcnow() - datetime.timedelta(minutes=60))
        task = self._make_task(created_at=old)
        notifier = FakeNotifier()
        self._call(task, notifier, now_iso=iso(utcnow()))
        self.assertEqual(len(notifier.events), 1)

    def test_disabled_does_not_enqueue(self):
        settings_store.set_error_notify_settings(self.db, False, 1, 1)
        task = self._make_task()
        notifier = FakeNotifier()
        self._call(task, notifier)
        self.assertEqual(len(notifier.events), 0)
        row = self.db.one("SELECT error_notify_count FROM tasks WHERE id=?", (task["id"],))
        self.assertEqual(row["error_notify_count"], 0)


class EnqueueUniquenessTests(unittest.TestCase):
    def test_task_error_multiple_and_task_failed_single(self):
        db = new_memory_db()
        crypto = Crypto(b"k" * 32)
        notifier = Notifier(db, crypto, sender=FakeSender(), graph_sender=FakeSender())
        notifier.enqueue(1, "task_error", {"task_id": 1})
        notifier.enqueue(1, "task_error", {"task_id": 1})
        cnt_error = db.one("SELECT COUNT(*) AS c FROM notification_events WHERE event_type='task_error'")["c"]
        self.assertEqual(cnt_error, 2)
        notifier.enqueue(2, "task_failed", {"task_id": 2})
        notifier.enqueue(2, "task_failed", {"task_id": 2})
        cnt_failed = db.one("SELECT COUNT(*) AS c FROM notification_events WHERE event_type='task_failed'")["c"]
        self.assertEqual(cnt_failed, 1)


class BuildMessageTaskErrorTests(unittest.TestCase):
    def test_task_error_message_is_detailed(self):
        payload = {
            "task_id": 7, "display_name": "demo-arm", "instance_type": "arm",
            "availability_domain": "AD-2", "image_id": "ocid1.image..ubuntu",
            "state": "retrying", "attempts": 9, "error_kind": "rate_limit",
            "error_kind_cn": "限流", "oci_code": "TooManyRequests",
            "message": "这一行是完整且不截断的错误信息 " * 3,
            "suggestion": "稍后重试", "next_retry_at": "2026-01-01T01:00:00Z",
            "occurred_at": "2026-01-01T00:30:00Z",
        }
        subject, text, html = build_message("task_error", payload)
        self.assertIn("任务错误提醒", subject)
        self.assertIn("demo-arm", subject)
        for kw in ("TooManyRequests", "arm", "AD-2", "retrying", "9", "限流",
                   "这一行是完整且不截断的错误信息", "稍后重试", "2026-01-01T01:00:00Z"):
            self.assertIn(kw, text)


class TaskErrorMigrationTests(unittest.TestCase):
    def test_old_tasks_get_error_notify_columns(self):
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "old.db")
        conn = sqlite3.connect(path)
        conn.execute("""CREATE TABLE tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT, profile_id INTEGER NOT NULL, display_name TEXT NOT NULL,
            availability_domain TEXT NOT NULL, image_id TEXT NOT NULL, boot_volume_gb INTEGER NOT NULL,
            subnet_id TEXT NOT NULL, retry_interval_secs INTEGER NOT NULL DEFAULT 60,
            notify_on_success INTEGER NOT NULL DEFAULT 1, state TEXT NOT NULL, instance_ocid TEXT,
            last_error TEXT, consecutive_capacity INTEGER NOT NULL DEFAULT 0,
            consecutive_429 INTEGER NOT NULL DEFAULT 0, consecutive_transient INTEGER NOT NULL DEFAULT 0,
            next_attempt_at TEXT, volume_hint_shown INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
        conn.execute("INSERT INTO tasks(profile_id,display_name,availability_domain,image_id,boot_volume_gb,"
                     "subnet_id,state,created_at,updated_at) VALUES(1,'old','AD-1','img',50,'s','retrying',?,?)",
                     (iso(), iso()))
        conn.commit()
        conn.close()
        db = Database(path)
        db.init_schema()
        cols = [r[1] for r in sqlite3.connect(path).execute("PRAGMA table_info(tasks)")]
        self.assertIn("error_notify_count", cols)
        self.assertIn("error_notify_last_at", cols)
        row = db.one("SELECT error_notify_count, error_notify_last_at FROM tasks WHERE display_name='old'")
        self.assertEqual(row["error_notify_count"], 0)
        self.assertIsNone(row["error_notify_last_at"])


if __name__ == "__main__":
    unittest.main()
