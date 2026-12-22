import os
import sys
import datetime
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import new_memory_db, insert_profile, insert_task, insert_smtp  # noqa: E402
from app.crypto import Crypto  # noqa: E402
from app.notifier import Notifier, FakeSender  # noqa: E402
from app.db import utcnow  # noqa: E402


def created_payload(tid):
    return {
        "task_id": tid, "display_name": "amd-free-test",
        "instance_ocid": "ocid1.instance.oc1..fixture0001",
        "profile": "default", "availability_domain": "AD-1",
        "image_id": "ocid1.image.oc1..fake_ol8", "boot_volume_gb": 50,
    }


class NotifierTests(unittest.TestCase):
    def setUp(self):
        self.db = new_memory_db()
        self.crypto = Crypto(b"k" * 32)
        self.pid = insert_profile(self.db, self.crypto)
        self.tid = insert_task(self.db, self.pid, state="created",
                               instance_ocid="ocid1.instance.oc1..fixture0001")
        insert_smtp(self.db, self.crypto)

    def test_notification_idempotent(self):
        sender = FakeSender()
        notifier = Notifier(self.db, self.crypto, sender=sender)
        notifier.enqueue(self.tid, "task_created", created_payload(self.tid))
        notifier.enqueue(self.tid, "task_created", created_payload(self.tid))
        count = self.db.one("SELECT COUNT(*) AS c FROM notification_events")["c"]
        self.assertEqual(count, 1)
        sent = notifier.process_pending()
        self.assertEqual(sent, 1)
        self.assertEqual(len(sender.sent), 1)

    def test_already_sent_not_resent(self):
        sender = FakeSender()
        notifier = Notifier(self.db, self.crypto, sender=sender)
        notifier.enqueue(self.tid, "task_created", created_payload(self.tid))
        notifier.process_pending()
        notifier.process_pending(now=utcnow() + datetime.timedelta(seconds=5000))
        self.assertEqual(len(sender.sent), 1)
        row = self.db.one("SELECT status FROM notification_events")
        self.assertEqual(row["status"], "sent")

    def test_smtp_failure_does_not_change_task_state(self):
        sender = FakeSender(fail=True, stage="auth")
        notifier = Notifier(self.db, self.crypto, sender=sender, max_retries=3)
        notifier.enqueue(self.tid, "task_failed", {
            "task_id": self.tid, "display_name": "amd-free-test",
            "oci_code": "NotAuthenticated", "message": "auth failed", "suggestion": "检查凭据",
        })
        for i in range(3):
            notifier.process_pending(now=utcnow() + datetime.timedelta(seconds=1000 * (i + 1)))
        ev = self.db.one("SELECT * FROM notification_events")
        self.assertEqual(ev["status"], "failed")
        self.assertEqual(ev["retry_count"], 3)
        task = self.db.one("SELECT state FROM tasks WHERE id=?", (self.tid,))
        self.assertEqual(task["state"], "created")


if __name__ == "__main__":
    unittest.main()
