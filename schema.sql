-- Oracle AMD Free Panel 参考建表语句
-- 应用启动时会自动执行幂等建表（见 app/db.py 中的 SCHEMA）。
-- SQLite 连接统一开启：PRAGMA journal_mode=WAL; PRAGMA busy_timeout=5000;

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
