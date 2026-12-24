"""任务 API：创建（含免费额度强校验）、列表、详情、暂停/恢复/取消。"""
import logging

from fastapi import APIRouter, Request, Depends
from fastapi.responses import JSONResponse

from .. import oci_client, quota
from ..forbidden import find_forbidden
from ..deps import require_api_auth, require_csrf, get_crypto
from ..db import iso, utcnow

logger = logging.getLogger("panel.tasks")

router = APIRouter(prefix="/api/tasks", dependencies=[Depends(require_api_auth)])

VOLUME_HINT_BASE = (
    "OCI 默认在终止实例时保留启动卷。本工具创建的启动卷在 200 GB 免费额度内不额外计费；"
    "如你在控制台手动终止实例，请确认总存储未超 200 GB，或在控制台手动删除不再需要的启动卷。"
)
VOLUME_HINT_PARTIAL = "创建请求可能已部分成功，请到控制台核实实例与启动卷状态。"


def _row_get(row, key, default=None):
    try:
        value = row[key]
    except (KeyError, IndexError):
        return default
    return default if value is None else value


def _volume_hint(task) -> str:
    if task["state"] == "created":
        return VOLUME_HINT_BASE
    if task["state"] == "failed" and task["instance_ocid"]:
        return VOLUME_HINT_BASE + " " + VOLUME_HINT_PARTIAL
    if task["state"] in ("cancelled", "failed") and task["instance_ocid"]:
        return VOLUME_HINT_BASE
    return None


def _serialize(task, attempts=None) -> dict:
    data = {
        "id": task["id"],
        "profile_id": task["profile_id"],
        "display_name": task["display_name"],
        "availability_domain": task["availability_domain"],
        "image_id": task["image_id"],
        "boot_volume_gb": task["boot_volume_gb"],
        "vpus_per_gb": _row_get(task, "vpus_per_gb", 10),
        "ssh_public_key": _row_get(task, "ssh_public_key"),
        "assign_ipv6": bool(_row_get(task, "assign_ipv6", 0)),
        "public_ip": _row_get(task, "public_ip"),
        "subnet_id": task["subnet_id"],
        "retry_interval_secs": task["retry_interval_secs"],
        "notify_on_success": bool(task["notify_on_success"]),
        "instance_type": _row_get(task, "instance_type", "amd"),
        "shape": _row_get(task, "shape", "VM.Standard.E2.1.Micro"),
        "ocpus": _row_get(task, "ocpus", None),
        "memory_gb": _row_get(task, "memory_gb", None),
        "state": task["state"],
        "instance_ocid": task["instance_ocid"],
        "last_error": task["last_error"],
        "consecutive_capacity": task["consecutive_capacity"],
        "consecutive_429": task["consecutive_429"],
        "consecutive_transient": task["consecutive_transient"],
        "next_attempt_at": task["next_attempt_at"],
        "created_at": task["created_at"],
        "updated_at": task["updated_at"],
        "volume_hint": _volume_hint(task),
    }
    if attempts is not None:
        data["attempts"] = [
            {
                "attempted_at": a["attempted_at"],
                "result": a["result"],
                "oci_code": a["oci_code"],
                "message": a["message"],
            }
            for a in attempts
        ]
    return data


@router.post("")
async def create_task(request: Request, sess: dict = Depends(require_api_auth)):
    require_csrf(request, sess)
    db = request.app.state.db
    crypto = get_crypto(request)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "bad_request", "message": "请求体必须为 JSON"}, status_code=400)

    forbidden = find_forbidden(body)
    if forbidden:
        logger.warning("拒绝包含防绕过字段的创建请求: %s", forbidden)
        return JSONResponse(
            {"error": "forbidden_field", "message": "请求包含不允许的字段，拒绝创建"},
            status_code=400,
        )

    try:
        profile_id = int(body.get("profile_id"))
    except (TypeError, ValueError):
        return JSONResponse({"error": "invalid_profile", "message": "profile_id 非法"}, status_code=400)
    if not (body.get("subnet_id") or "").strip():
        return JSONResponse({"error": "missing_subnet", "message": "缺少 subnet_id"}, status_code=400)

    profile = db.one("SELECT * FROM oci_profiles WHERE id=?", (profile_id,))
    if profile is None:
        return JSONResponse({"error": "profile_not_found", "message": "Profile 不存在"}, status_code=400)
    creds = quota.profile_to_creds(profile, crypto)
    client = oci_client.get_client(creds)

    validated = quota.validate_task_creation(profile, body, client)

    now = iso(utcnow())
    with db.session() as conn:
        cur = conn.execute(
            "INSERT INTO tasks(profile_id, display_name, availability_domain, image_id, boot_volume_gb,"
            "subnet_id, retry_interval_secs, notify_on_success, instance_type, shape, ocpus, memory_gb,"
            "vpus_per_gb, ssh_public_key, assign_ipv6, state, consecutive_capacity, consecutive_429,"
            "consecutive_transient, next_attempt_at, volume_hint_shown, created_at, updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'pending',0,0,0,?,0,?,?)",
            (validated["profile_id"], validated["display_name"], validated["availability_domain"],
             validated["image_id"], validated["boot_volume_gb"], validated["subnet_id"],
             validated["retry_interval_secs"], validated["notify_on_success"],
             validated["instance_type"], validated["shape"],
             validated["ocpus"], validated["memory_gb"], validated["vpus_per_gb"],
             validated["ssh_public_key"], validated["assign_ipv6"], now, now, now),
        )
        task_id = cur.lastrowid
    task = db.one("SELECT * FROM tasks WHERE id=?", (task_id,))
    return {"ok": True, "task": _serialize(task)}


@router.get("")
def list_tasks(request: Request):
    db = request.app.state.db
    rows = db.all("SELECT * FROM tasks ORDER BY id DESC")
    result = []
    for task in rows:
        item = _serialize(task)
        last = db.one(
            "SELECT * FROM task_attempts WHERE task_id=? ORDER BY id DESC LIMIT 1", (task["id"],)
        )
        item["last_attempt"] = None if last is None else {
            "attempted_at": last["attempted_at"], "result": last["result"],
            "oci_code": last["oci_code"], "message": last["message"],
        }
        result.append(item)
    return {"tasks": result}


@router.get("/{task_id}")
def get_task(request: Request, task_id: int):
    db = request.app.state.db
    task = db.one("SELECT * FROM tasks WHERE id=?", (task_id,))
    if task is None:
        return JSONResponse({"error": "not_found", "message": "任务不存在"}, status_code=404)
    attempts = db.all(
        "SELECT * FROM task_attempts WHERE task_id=? ORDER BY id DESC LIMIT 50", (task_id,)
    )
    return {"task": _serialize(task, attempts)}


def _transition(request, task_id, action):
    db = request.app.state.db
    task = db.one("SELECT * FROM tasks WHERE id=?", (task_id,))
    if task is None:
        return JSONResponse({"error": "not_found", "message": "任务不存在"}, status_code=404)
    now = iso(utcnow())
    if action == "pause":
        if task["state"] not in ("pending", "retrying"):
            return JSONResponse({"error": "invalid_state", "message": "仅 pending/retrying 可暂停"}, status_code=400)
        new_state = "paused"
    elif action == "resume":
        if task["state"] != "paused":
            return JSONResponse({"error": "invalid_state", "message": "仅 paused 可恢复"}, status_code=400)
        new_state = "retrying"
        with db.session() as conn:
            conn.execute("UPDATE tasks SET state=?, next_attempt_at=?, updated_at=? WHERE id=?",
                         (new_state, now, now, task_id))
        return {"ok": True, "task": _serialize(db.one("SELECT * FROM tasks WHERE id=?", (task_id,)))}
    elif action == "cancel":
        if task["state"] in ("created", "cancelled"):
            return JSONResponse({"error": "invalid_state", "message": "该状态不可取消"}, status_code=400)
        new_state = "cancelled"
    else:
        return JSONResponse({"error": "bad_action", "message": "未知操作"}, status_code=400)
    with db.session() as conn:
        conn.execute("UPDATE tasks SET state=?, updated_at=? WHERE id=?", (new_state, now, task_id))
    return {"ok": True, "task": _serialize(db.one("SELECT * FROM tasks WHERE id=?", (task_id,)))}


@router.post("/{task_id}/pause")
async def pause_task(request: Request, task_id: int, sess: dict = Depends(require_api_auth)):
    require_csrf(request, sess)
    return _transition(request, task_id, "pause")


@router.post("/{task_id}/resume")
async def resume_task(request: Request, task_id: int, sess: dict = Depends(require_api_auth)):
    require_csrf(request, sess)
    return _transition(request, task_id, "resume")


@router.post("/{task_id}/cancel")
async def cancel_task(request: Request, task_id: int, sess: dict = Depends(require_api_auth)):
    require_csrf(request, sess)
    return _transition(request, task_id, "cancel")
