import os
import sys
import shutil
import tempfile
import datetime
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import (  # noqa: E402
    FakeNotifier, new_memory_db, insert_profile, insert_task,
)
from app import oci_client  # noqa: E402
from app.crypto import Crypto  # noqa: E402
from app.task_worker import (  # noqa: E402
    run_due_tasks, capacity_delay, rate_limit_delay,
)
from app.db import utcnow, parse_iso  # noqa: E402


class TaskWorkerTests(unittest.TestCase):
    def setUp(self):
        oci_client.reset_state()
        self.db = new_memory_db()
        self.crypto = Crypto(b"k" * 32)
        self.pid = insert_profile(self.db, self.crypto)

    def _task(self, **kw):
        return insert_task(self.db, self.pid, **kw)

    def _row(self, tid):
        return self.db.one("SELECT * FROM tasks WHERE id=?", (tid,))

    def _run(self, fake, notifier=None, now=None):
        oci_client.set_test_client(fake)
        return run_due_tasks(self.db, self.crypto, notifier, now=now)

    def test_capacity_retry_does_not_stop(self):
        tid = self._task()
        fake = oci_client.FakeOciClient(launch_effects=["capacity", "capacity", "success"])
        self._run(fake)
        row = self._row(tid)
        self.assertEqual(row["state"], "retrying")
        self.assertEqual(row["consecutive_capacity"], 1)

        self._run(fake, now=utcnow() + datetime.timedelta(seconds=1000))
        self.assertEqual(self._row(tid)["consecutive_capacity"], 2)

        self._run(fake, now=utcnow() + datetime.timedelta(seconds=5000))
        row = self._row(tid)
        self.assertEqual(row["state"], "created")
        self.assertEqual(row["instance_ocid"], fake.success_ocid)
        self.assertEqual(fake.calls["launch_instance"], 3)
        attempt = self.db.one(
            "SELECT result FROM task_attempts WHERE task_id=? ORDER BY id ASC LIMIT 1", (tid,)
        )
        self.assertEqual(attempt["result"], "capacity_retry")

    def test_rate_limit_exponential_backoff(self):
        tid = self._task()
        fake = oci_client.FakeOciClient(launch_effects=["rate_limit", "rate_limit", "rate_limit"])
        self._run(fake)
        row1 = self._row(tid)
        self.assertEqual(row1["consecutive_429"], 1)
        self.assertEqual(row1["state"], "retrying")
        self._run(fake, now=utcnow() + datetime.timedelta(seconds=2000))
        row2 = self._row(tid)
        self.assertEqual(row2["consecutive_429"], 2)
        self.assertGreater(parse_iso(row2["next_attempt_at"]), parse_iso(row1["next_attempt_at"]))
        attempt = self.db.one(
            "SELECT result FROM task_attempts WHERE task_id=? ORDER BY id DESC LIMIT 1", (tid,)
        )
        self.assertEqual(attempt["result"], "429_backoff")
        self.assertLess(rate_limit_delay(60, 1, jitter=False), rate_limit_delay(60, 2, jitter=False))
        self.assertLess(capacity_delay(60, 1, jitter=False), capacity_delay(60, 2, jitter=False))

    def test_hard_error_marks_failed(self):
        tid = self._task()
        fake = oci_client.FakeOciClient(launch_effects=["quota"])
        notifier = FakeNotifier()
        self._run(fake, notifier)
        row = self._row(tid)
        self.assertEqual(row["state"], "failed")
        self.assertIn("Quota", row["last_error"])
        attempt = self.db.one(
            "SELECT result FROM task_attempts WHERE task_id=? ORDER BY id DESC LIMIT 1", (tid,)
        )
        self.assertEqual(attempt["result"], "hard_error")
        self.assertTrue(any(e[1] == "task_failed" for e in notifier.events))

    def test_success_sets_instance_ocid_and_created(self):
        tid = self._task()
        fake = oci_client.FakeOciClient(launch_effects=["success"])
        notifier = FakeNotifier()
        self._run(fake, notifier, now=utcnow() + datetime.timedelta(seconds=10))
        row = self._row(tid)
        self.assertEqual(row["state"], "created")
        self.assertEqual(row["instance_ocid"], fake.success_ocid)
        self.assertTrue(any(e[1] == "task_created" for e in notifier.events))
        self.assertEqual(fake.calls["launch_instance"], 1)

    def test_pause_resume_cancel_preserve_state(self):
        tid = self._task(state="paused", consecutive_capacity=3, instance_ocid="ocid1.instance.fake")
        fake = oci_client.FakeOciClient()
        self._run(fake)
        row = self._row(tid)
        self.assertEqual(row["state"], "paused")
        self.assertEqual(row["consecutive_capacity"], 3)
        self.assertEqual(row["instance_ocid"], "ocid1.instance.fake")
        self.assertEqual(fake.calls["launch_instance"], 0)

        with self.db.session() as conn:
            conn.execute("UPDATE tasks SET state='cancelled' WHERE id=?", (tid,))
        self._run(fake, now=utcnow() + datetime.timedelta(seconds=5000))
        self.assertEqual(self._row(tid)["state"], "cancelled")
        self.assertEqual(fake.calls["launch_instance"], 0)

    def test_transient_fails_after_5(self):
        tid = self._task()
        fake = oci_client.FakeOciClient(launch_effects=["transient"] * 6)
        for i in range(6):
            self._run(fake, now=utcnow() + datetime.timedelta(seconds=3000 * (i + 1)))
        self.assertEqual(self._row(tid)["state"], "failed")


if __name__ == "__main__":
    unittest.main()
