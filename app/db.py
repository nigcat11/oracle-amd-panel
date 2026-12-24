"""SQLite 连接、WAL、幂等建表。"""
import os
import sqlite3
import datetime
from contextlib import contextmanager

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def iso(dt: datetime.datetime = None) -> str:
    dt = dt or utcnow()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_iso(value: str) -> datetime.datetime:
    if not value:
        return None
    v = value.strip()
    if v.endswith("Z"):
        v = v[:-1] + "+00:00"
    dt = datetime.datetime.fromisoformat(v)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt


SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  username TEXT UNIQUE NOT NULL,
  password_hash TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS app_settings (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS oci_profiles (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT UNIQUE NOT NULL,
  user_ocid TEXT NOT NULL,
  tenancy_ocid TEXT NOT NULL,
  fingerprint TEXT NOT NULL,
  region TEXT NOT NULL,
  home_region TEXT NOT NULL,
  pem_enc TEXT NOT NULL,
  ssh_public_key TEXT,
  validation_status TEXT,
  last_validated_at TEXT,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  profile_id INTEGER NOT NULL,
  display_name TEXT NOT NULL,
  availability_domain TEXT NOT NULL,
  image_id TEXT NOT NULL,
  boot_volume_gb INTEGER NOT NULL,
  subnet_id TEXT NOT NULL,
  retry_interval_secs INTEGER NOT NULL DEFAULT 60,
  notify_on_success INTEGER NOT NULL DEFAULT 1,
  instance_type TEXT NOT NULL DEFAULT 'amd',
  shape TEXT NOT NULL DEFAULT 'VM.Standard.E2.1.Micro',
  ocpus REAL,
  memory_gb REAL,
  vpus_per_gb INTEGER NOT NULL DEFAULT 10,
  ssh_public_key TEXT,
  assign_ipv6 INTEGER NOT NULL DEFAULT 0,
  public_ip TEXT,
  error_notify_count INTEGER NOT NULL DEFAULT 0,
  error_notify_last_at TEXT,
  state TEXT NOT NULL,
  instance_ocid TEXT,
  last_error TEXT,
  consecutive_capacity INTEGER NOT NULL DEFAULT 0,
  consecutive_429 INTEGER NOT NULL DEFAULT 0,
  consecutive_transient INTEGER NOT NULL DEFAULT 0,
  next_attempt_at TEXT,
  volume_hint_shown INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS task_attempts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id INTEGER NOT NULL,
  attempted_at TEXT NOT NULL,
  result TEXT NOT NULL,
  oci_code TEXT,
  message TEXT
);

CREATE TABLE IF NOT EXISTS smtp_configs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT UNIQUE NOT NULL,
  host TEXT NOT NULL,
  port INTEGER NOT NULL,
  encryption TEXT NOT NULL,
  username TEXT NOT NULL,
  password_enc TEXT NOT NULL,
  delivery_method TEXT NOT NULL DEFAULT 'smtp',
  auth_method TEXT NOT NULL DEFAULT 'password',
  oauth_client_id TEXT,
  oauth_client_secret_enc TEXT,
  oauth_refresh_token_enc TEXT,
  oauth_token_url TEXT,
  from_addr TEXT NOT NULL,
  to_addrs TEXT NOT NULL,
  enabled INTEGER NOT NULL DEFAULT 0,
  last_result TEXT,
  last_error TEXT,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS notification_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id INTEGER,
  event_type TEXT NOT NULL,
  idempotency_key TEXT UNIQUE NOT NULL,
  payload_json TEXT NOT NULL,
  status TEXT NOT NULL,
  retry_count INTEGER NOT NULL DEFAULT 0,
  next_retry_at TEXT,
  last_error TEXT,
  created_at TEXT NOT NULL,
  sent_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_tasks_state ON tasks(state);
CREATE INDEX IF NOT EXISTS idx_attempts_task ON task_attempts(task_id);
CREATE INDEX IF NOT EXISTS idx_events_status ON notification_events(status);
"""


# 旧库平滑升级：tasks 表缺失列及对应 DDL（幂等）
TASK_COLUMN_MIGRATIONS = {
    "instance_type": "TEXT NOT NULL DEFAULT 'amd'",
    "shape": "TEXT NOT NULL DEFAULT 'VM.Standard.E2.1.Micro'",
    "ocpus": "REAL",
    "memory_gb": "REAL",
    "vpus_per_gb": "INTEGER NOT NULL DEFAULT 10",
    "ssh_public_key": "TEXT",
    "assign_ipv6": "INTEGER NOT NULL DEFAULT 0",
    "public_ip": "TEXT",
    "error_notify_count": "INTEGER NOT NULL DEFAULT 0",
    "error_notify_last_at": "TEXT",
}


def _migrate_tasks(conn) -> None:
    existing = {row[1] for row in conn.execute("PRAGMA table_info(tasks)").fetchall()}
    for column, ddl in TASK_COLUMN_MIGRATIONS.items():
        if column not in existing:
            conn.execute("ALTER TABLE tasks ADD COLUMN {} {}".format(column, ddl))


# 旧库平滑升级：oci_profiles 表缺失列及对应 DDL（幂等）
PROFILE_COLUMN_MIGRATIONS = {
    "ssh_public_key": "TEXT",
}


def _migrate_profiles(conn) -> None:
    existing = {row[1] for row in conn.execute("PRAGMA table_info(oci_profiles)").fetchall()}
    for column, ddl in PROFILE_COLUMN_MIGRATIONS.items():
        if column not in existing:
            conn.execute("ALTER TABLE oci_profiles ADD COLUMN {} {}".format(column, ddl))


# 旧库平滑升级：smtp_configs 表缺失列及对应 DDL（幂等）
SMTP_COLUMN_MIGRATIONS = {
    "delivery_method": "TEXT NOT NULL DEFAULT 'smtp'",
    "auth_method": "TEXT NOT NULL DEFAULT 'password'",
    "oauth_client_id": "TEXT",
    "oauth_client_secret_enc": "TEXT",
    "oauth_refresh_token_enc": "TEXT",
    "oauth_token_url": "TEXT",
}


def _migrate_smtp(conn) -> None:
    existing = {row[1] for row in conn.execute("PRAGMA table_info(smtp_configs)").fetchall()}
    for column, ddl in SMTP_COLUMN_MIGRATIONS.items():
        if column not in existing:
            conn.execute("ALTER TABLE smtp_configs ADD COLUMN {} {}".format(column, ddl))


class Database:
    def __init__(self, path: str):
        self.path = path
        parent = os.path.dirname(os.path.abspath(path))
        if parent:
            os.makedirs(parent, exist_ok=True)

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def init_schema(self) -> None:
        conn = self.connect()
        try:
            conn.executescript(SCHEMA)
            _migrate_tasks(conn)
            _migrate_profiles(conn)
            _migrate_smtp(conn)
            conn.commit()
        finally:
            conn.close()

    @contextmanager
    def session(self):
        conn = self.connect()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    # ---- 便捷读取方法 ----
    def one(self, sql: str, params=()):
        conn = self.connect()
        try:
            return conn.execute(sql, params).fetchone()
        finally:
            conn.close()

    def all(self, sql: str, params=()):
        conn = self.connect()
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()
