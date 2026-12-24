"""测试公共支撑：环境变量、应用装配、Fake 客户端、DB 辅助函数。

所有测试只使用 FakeOciClient / FakeSender，不发起任何真实 OCI / SMTP 网络请求。
"""
import os
import sys
import base64
import shutil
import tempfile
import datetime

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

os.environ.setdefault("PANEL_ENCRYPTION_KEY", base64.b64encode(b"k" * 32).decode())
os.environ.setdefault("PANEL_SESSION_SECRET", "test-session-secret-0123456789abcdef")
os.environ.setdefault("PANEL_DB_PATH", os.path.join(tempfile.mkdtemp(prefix="panel_default_"), "panel.db"))

from fastapi.testclient import TestClient  # noqa: E402

from app.config import Settings  # noqa: E402
from app.main import create_app  # noqa: E402
from app.db import Database, iso, utcnow  # noqa: E402
from app.crypto import Crypto  # noqa: E402
from app import oci_client  # noqa: E402

KEY_B64 = os.environ["PANEL_ENCRYPTION_KEY"]
SECRET = os.environ["PANEL_SESSION_SECRET"]

FAKE_PEM = "-----BEGIN PRIVATE KEY-----\nMOCK-FIXTURE-KEY-NOT-REAL\n-----END PRIVATE KEY-----\n"


class FakeNotifier:
    def __init__(self):
        self.events = []

    def enqueue(self, task_id, event_type, payload):
        self.events.append((task_id, event_type, payload))
        return "{}:{}".format(task_id, event_type)


class Harness:
    """带生命周期（启动建表）的测试应用。"""

    def __init__(self, admin_password=None):
        self.tmp = tempfile.mkdtemp(prefix="panel_test_")
        self.db_path = os.path.join(self.tmp, "panel.db")
        self.settings = Settings(
            encryption_key_b64=KEY_B64,
            session_secret=SECRET,
            admin_username="admin",
            admin_password=admin_password,
            db_path=self.db_path,
            start_worker=False,
            start_notifier=False,
        )
        oci_client.reset_state()
        self.app = create_app(self.settings)
        self.client = None

    def __enter__(self):
        self.client = TestClient(self.app)
        self.client.__enter__()
        return self

    def __exit__(self, *exc):
        try:
            self.client.__exit__(*exc)
        finally:
            shutil.rmtree(self.tmp, ignore_errors=True)

    @property
    def db(self) -> Database:
        return self.app.state.db

    @property
    def crypto(self) -> Crypto:
        return self.app.state.crypto

    def login(self, password="testpass123", username="admin"):
        resp = self.client.post("/api/auth/login", json={"username": username, "password": password})
        assert resp.status_code == 200, resp.text
        return resp.json()["csrf_token"]


def hdr(csrf: str, extra=None):
    headers = {"X-CSRF-Token": csrf}
    if extra:
        headers.update(extra)
    return headers


def new_memory_db():
    db = Database(os.path.join(tempfile.mkdtemp(prefix="panel_mem_"), "t.db"))
    db.init_schema()
    return db


FAKE_SSH_PUBLIC_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFakeFixtureKeyOnlyForTests oci-panel"


def insert_profile(db, crypto, name="default", region="us-ashburn-1",
                   home_region="us-ashburn-1", validation_status="validated",
                   ssh_public_key=FAKE_SSH_PUBLIC_KEY):
    now = iso()
    with db.session() as conn:
        cur = conn.execute(
            "INSERT INTO oci_profiles(name,user_ocid,tenancy_ocid,fingerprint,region,home_region,"
            "pem_enc,ssh_public_key,validation_status,last_validated_at,created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (name, "ocid1.user.oc1..fixture", "ocid1.tenancy.oc1..fixture",
             "aa:bb:cc:dd", region, home_region, crypto.encrypt(FAKE_PEM),
             ssh_public_key, validation_status, now, now),
        )
        return cur.lastrowid


def insert_task(db, profile_id, state="pending", **overrides):
    now = iso()
    fields = {
        "profile_id": profile_id,
        "display_name": "amd-free-test",
        "availability_domain": "AD-1",
        "image_id": "ocid1.image.oc1..fake_ol8",
        "boot_volume_gb": 50,
        "subnet_id": "ocid1.subnet.oc1..fixture",
        "retry_interval_secs": 60,
        "notify_on_success": 1,
        "vpus_per_gb": 10,
        "state": state,
        "instance_ocid": None,
        "last_error": None,
        "consecutive_capacity": 0,
        "consecutive_429": 0,
        "consecutive_transient": 0,
        "next_attempt_at": iso(utcnow() - datetime.timedelta(seconds=1)) if state in ("pending", "retrying") else None,
        "volume_hint_shown": 0,
        "created_at": now,
        "updated_at": now,
    }
    fields.update(overrides)
    cols = ",".join(fields.keys())
    marks = ",".join(["?"] * len(fields))
    with db.session() as conn:
        cur = conn.execute(
            "INSERT INTO tasks({}) VALUES({})".format(cols, marks), tuple(fields.values())
        )
        return cur.lastrowid


def insert_smtp(db, crypto, password="smtp-secret", enabled=1, name="default",
                delivery_method="smtp", host="smtp.example.com"):
    with db.session() as conn:
        conn.execute(
            "INSERT INTO smtp_configs(name,host,port,encryption,username,password_enc,from_addr,"
            "to_addrs,enabled,delivery_method,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (name, host, 465, "ssl", "user@example.com", crypto.encrypt(password),
             "from@example.com", "to@example.com", enabled, delivery_method, iso()),
        )


def count_tasks(db) -> int:
    return db.one("SELECT COUNT(*) AS c FROM tasks")["c"]
