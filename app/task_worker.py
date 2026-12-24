"""后台任务调度线程：状态机、错误分类、退避。"""
import random
import threading
import traceback

from . import oci_client
from . import quota
from . import settings_store
from .notifier import ERROR_KIND_CN
from .db import iso, utcnow, parse_iso


def capacity_delay(base: int, consecutive: int, jitter: bool = True) -> float:
    delay = min(base * (1.5 ** min(consecutive, 6)), 900)
    if jitter:
        delay += random.uniform(0, min(30, delay * 0.2))
    return delay


def rate_limit_delay(base: int, consecutive: int, jitter: bool = True) -> float:
    delay = min(max(120, base * (2 ** min(consecutive, 5))), 900)
    if jitter:
        delay += random.uniform(0, min(30, delay * 0.2))
    return delay


def transient_delay(base: int, consecutive: int) -> float:
    delay = min(base * (2 ** min(consecutive, 4)), 600)
    return delay + random.uniform(0, min(30, delay * 0.2))


def _insert_attempt(db, task_id, result, code, message, when_iso):
    with db.session() as conn:
        conn.execute(
            "INSERT INTO task_attempts(task_id, attempted_at, result, oci_code, message) "
            "VALUES(?,?,?,?,?)",
            (task_id, when_iso, result, code, (message or "")[:1000]),
        )


def _mark_created(db, task_id, instance_ocid, when_iso):
    with db.session() as conn:
        conn.execute(
            "UPDATE tasks SET state='created', instance_ocid=?, last_error=NULL, "
            "updated_at=? WHERE id=?",
            (instance_ocid, when_iso, task_id),
        )
    _insert_attempt(db, task_id, "created", None, "实例创建成功", when_iso)


def _mark_retry(db, task_id, counter_field, counter_value, result, delay_secs,
                when_iso, code, message):
    from datetime import timedelta
    next_at = iso(utcnow() + timedelta(seconds=delay_secs))
    with db.session() as conn:
        conn.execute(
            f"UPDATE tasks SET state='retrying', {counter_field}=?, next_attempt_at=?, updated_at=?, "
            "last_error=? WHERE id=?",
            (counter_value, next_at, when_iso, (message or "")[:1000], task_id),
        )
    _insert_attempt(db, task_id, result, code, message, when_iso)
    return next_at


def _mark_failed(db, task_id, code, message, when_iso):
    with db.session() as conn:
        row = conn.execute("SELECT instance_ocid FROM tasks WHERE id=?", (task_id,)).fetchone()
        hint = 1 if row and row["instance_ocid"] else 0
        conn.execute(
            "UPDATE tasks SET state='failed', last_error=?, updated_at=?, volume_hint_shown=? "
            "WHERE id=?",
            ((message or "")[:1000], when_iso, hint, task_id),
        )
    _insert_attempt(db, task_id, "hard_error", code, message, when_iso)


def _task_val(task, key, default=None):
    try:
        value = task[key]
    except (KeyError, IndexError):
        return default
    return default if value is None else value


def _enqueue(notifier, task_id, event_type, payload):
    if notifier is None:
        return
    notifier.enqueue(task_id, event_type, payload)


def _maybe_error_notify(db, notifier, task, kind, code, message, now_iso, next_retry_at):
    """运行中任务错误节流通知：累计 N 个错误或每 M 分钟提醒一次。"""
    if notifier is None:
        return
    settings = settings_store.get_error_notify_settings(db)
    if not settings["enabled"]:
        return
    row = db.one("SELECT * FROM tasks WHERE id=?", (task["id"],))
    if row is None:
        return
    count = int(_task_val(row, "error_notify_count", 0) or 0) + 1
    last_at = _task_val(row, "error_notify_last_at") or row["created_at"]
    try:
        elapsed_min = (parse_iso(now_iso) - parse_iso(last_at)).total_seconds() / 60.0
    except Exception:  # noqa: BLE001
        elapsed_min = 0
    triggered = count >= settings["min_errors"] or elapsed_min >= settings["interval"]

    if not triggered:
        with db.session() as conn:
            conn.execute("UPDATE tasks SET error_notify_count=? WHERE id=?", (count, row["id"]))
        return

    attempts_row = db.one("SELECT COUNT(*) AS c FROM task_attempts WHERE task_id=?", (row["id"],))
    payload = {
        "task_id": row["id"],
        "display_name": row["display_name"],
        "instance_type": _task_val(row, "instance_type", "amd"),
        "shape": _task_val(row, "shape", ""),
        "availability_domain": row["availability_domain"],
        "image_id": row["image_id"],
        "state": row["state"],
        "attempts": attempts_row["c"] if attempts_row else 0,
        "error_kind": kind,
        "error_kind_cn": ERROR_KIND_CN.get(kind, kind),
        "oci_code": code,
        "message": message or "",
        "suggestion": _suggestion_for(kind),
        "next_retry_at": next_retry_at or "",
        "occurred_at": now_iso,
    }
    notifier.enqueue(row["id"], "task_error", payload)
    with db.session() as conn:
        conn.execute(
            "UPDATE tasks SET error_notify_count=0, error_notify_last_at=? WHERE id=?",
            (now_iso, row["id"]),
        )


def run_due_tasks(db, crypto, notifier=None, now=None) -> int:
    now_dt = now or utcnow()
    now_iso = iso(now_dt)
    due = db.all(
        "SELECT id FROM tasks WHERE state IN ('pending','retrying') "
        "AND (next_attempt_at IS NULL OR next_attempt_at <= ?)",
        (now_iso,),
    )
    processed = 0
    for item in due:
        task = db.one("SELECT * FROM tasks WHERE id=?", (item["id"],))
        # 每次尝试前重新读取状态，已暂停/取消跳过
        if task is None or task["state"] not in ("pending", "retrying"):
            continue
        profile = db.one("SELECT * FROM oci_profiles WHERE id=?", (task["profile_id"],))
        if profile is None:
            _mark_failed(db, task["id"], "profile_missing", "关联的 Profile 不存在", now_iso)
            _enqueue(notifier, task["id"], "task_failed", {
                "task_id": task["id"], "display_name": task["display_name"],
                "oci_code": "profile_missing", "message": "关联的 Profile 不存在",
                "suggestion": "请重新配置 OCI Profile 后重试",
            })
            processed += 1
            continue

        creds = quota.profile_to_creds(profile, crypto)
        client = oci_client.get_client(creds)
        try:
            resp = client.launch_instance(
                compartment_id=creds["tenancy_ocid"],
                availability_domain=task["availability_domain"],
                image_id=task["image_id"],
                boot_volume_gb=task["boot_volume_gb"],
                subnet_id=task["subnet_id"],
                display_name=task["display_name"],
                shape=_task_val(task, "shape", oci_client.SHAPE_AMD),
                ocpus=_task_val(task, "ocpus"),
                memory_gb=_task_val(task, "memory_gb"),
                vpus_per_gb=_task_val(task, "vpus_per_gb", oci_client.VPUS_DEFAULT),
                ssh_public_key=_task_val(task, "ssh_public_key"),
                assign_ipv6_ip=bool(_task_val(task, "assign_ipv6", 0)),
            )
            instance_ocid = resp.get("id") if isinstance(resp, dict) else getattr(resp, "id", None)
            if not instance_ocid:
                raise RuntimeError("launch_instance 未返回实例 OCID")
            _mark_created(db, task["id"], instance_ocid, now_iso)
            # best-effort 获取实例公网 IP；失败不影响任务成功（public_ip 留空）
            try:
                fetch_ip = getattr(client, "get_instance_public_ip", None)
                if fetch_ip is not None:
                    public_ip = fetch_ip(instance_ocid)
                    if public_ip:
                        with db.session() as conn:
                            conn.execute(
                                "UPDATE tasks SET public_ip=?, updated_at=? WHERE id=?",
                                (public_ip, now_iso, task["id"]),
                            )
            except Exception:  # noqa: BLE001
                pass
            if task["notify_on_success"]:
                _enqueue(notifier, task["id"], "task_created", {
                    "task_id": task["id"],
                    "display_name": task["display_name"],
                    "instance_ocid": instance_ocid,
                    "profile": profile["name"],
                    "availability_domain": task["availability_domain"],
                    "image_id": task["image_id"],
                    "boot_volume_gb": task["boot_volume_gb"],
                })
        except Exception as exc:  # noqa: BLE001
            kind = oci_client.classify_error(exc)
            code = getattr(exc, "code", None) or type(exc).__name__
            message = getattr(exc, "message", None) or str(exc)
            base = int(task["retry_interval_secs"] or 60)
            if kind == "capacity":
                n = int(task["consecutive_capacity"]) + 1
                next_at = _mark_retry(db, task["id"], "consecutive_capacity", n,
                                      "capacity_retry", capacity_delay(base, n), now_iso, code, message)
                _maybe_error_notify(db, notifier, task, "capacity", code, message, now_iso, next_at)
            elif kind == "rate_limit":
                n = int(task["consecutive_429"]) + 1
                next_at = _mark_retry(db, task["id"], "consecutive_429", n,
                                      "429_backoff", rate_limit_delay(base, n), now_iso, code, message)
                _maybe_error_notify(db, notifier, task, "rate_limit", code, message, now_iso, next_at)
            elif kind in ("transient_5xx", "transient_network"):
                n = int(task["consecutive_transient"]) + 1
                if n > 5:
                    _mark_failed(db, task["id"], code, message, now_iso)
                    _enqueue(notifier, task["id"], "task_failed", {
                        "task_id": task["id"], "display_name": task["display_name"],
                        "oci_code": code, "message": message,
                        "suggestion": "连续瞬时错误超过 5 次，请检查网络与 OCI 服务状态",
                    })
                else:
                    next_at = _mark_retry(db, task["id"], "consecutive_transient", n,
                                          "transient_retry", transient_delay(base, n), now_iso, code, message)
                    _maybe_error_notify(db, notifier, task, kind, code, message, now_iso, next_at)
            else:  # hard / quota / auth / not_found
                _mark_failed(db, task["id"], code, message, now_iso)
                _enqueue(notifier, task["id"], "task_failed", {
                    "task_id": task["id"], "display_name": task["display_name"],
                    "oci_code": code, "message": message,
                    "suggestion": _suggestion_for(kind),
                })
        processed += 1
    return processed


def _suggestion_for(kind: str) -> str:
    return {
        "capacity": "当前可用域容量不足，任务会自动持续重试；如长期失败可尝试更换可用域",
        "rate_limit": "请求被 OCI 限流，任务会指数退避重试，请稍候",
        "transient": "遇到瞬时错误，任务会自动重试；请留意网络与 OCI 服务状态",
        "transient_5xx": "遇到瞬时错误，任务会自动重试；请留意网络与 OCI 服务状态",
        "transient_network": "遇到网络瞬时错误，任务会自动重试；请检查网络连通性",
        "quota": "免费配额已用完，请到 OCI 控制台确认或删除不需要的实例/卷后重试",
        "auth": "认证失败，请检查 API 密钥（User OCID、Fingerprint、PEM、Region）",
        "not_found": "资源不存在，请检查 subnet / image / AD 是否仍然有效",
        "hard": "发生不可恢复错误，请查看错误详情并到 OCI 控制台核实",
    }.get(kind, "请到 OCI 控制台核实资源与配额")


class TaskWorker(threading.Thread):
    def __init__(self, db, crypto, notifier=None, interval: int = 5):
        super().__init__(name="task-worker", daemon=True)
        self.db = db
        self.crypto = crypto
        self.notifier = notifier
        self.interval = interval
        self._stop = threading.Event()

    def run(self):
        while not self._stop.wait(self.interval):
            try:
                run_due_tasks(self.db, self.crypto, self.notifier)
            except Exception:  # noqa: BLE001
                traceback.print_exc()

    def stop(self):
        self._stop.set()
