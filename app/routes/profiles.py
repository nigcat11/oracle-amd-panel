"""OCI Profile 管理 API。"""
import base64
import oci
from fastapi import APIRouter, Request, Depends
from fastapi.responses import JSONResponse
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from .. import oci_client, quota
from ..deps import require_api_auth, require_csrf, get_crypto
from ..db import iso

router = APIRouter(prefix="/api/profiles", dependencies=[Depends(require_api_auth)])

REQUIRED_FIELDS = ("name", "user_ocid", "tenancy_ocid", "fingerprint", "region", "pem")
SSH_PREFIXES = ("ssh-rsa", "ssh-ed25519", "ecdsa-sha2-")


def _row_get(row, key, default=None):
    try:
        if key not in row.keys():
            return default
        value = row[key]
    except Exception:  # noqa: BLE001
        return default
    return default if value is None else value


def _valid_ssh_key(key: str) -> bool:
    return bool(key) and key.startswith(SSH_PREFIXES)


def _public(row) -> dict:
    return {
        "id": row["id"],
        "name": row["name"],
        "region": row["region"],
        "home_region": row["home_region"],
        "ssh_public_key": _row_get(row, "ssh_public_key", ""),
        "validation_status": row["validation_status"],
        "last_validated_at": row["last_validated_at"],
    }


def _creds_from_row(row, crypto) -> dict:
    return quota.profile_to_creds(row, crypto)


@router.post("")
async def create_profile(request: Request, sess: dict = Depends(require_api_auth)):
    require_csrf(request, sess)
    db = request.app.state.db
    crypto = get_crypto(request)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "bad_request", "message": "请求体必须为 JSON"}, status_code=400)
    for field in REQUIRED_FIELDS:
        if not (body.get(field) or "").strip():
            return JSONResponse({"error": "missing_field", "message": "缺少字段：{}".format(field)},
                                status_code=400)

    name = body["name"].strip()
    if db.one("SELECT id FROM oci_profiles WHERE name=?", (name,)):
        return JSONResponse({"error": "duplicate_name", "message": "Profile 名称已存在"}, status_code=400)

    ssh_public_key = (body.get("ssh_public_key") or "").strip()
    if ssh_public_key and not _valid_ssh_key(ssh_public_key):
        return JSONResponse({"error": "invalid_ssh_key",
                             "message": "SSH 公钥格式非法：需以 ssh-rsa / ssh-ed25519 / ecdsa-sha2- 开头"},
                            status_code=400)

    creds = {
        "id": None,
        "name": name,
        "user_ocid": body["user_ocid"].strip(),
        "tenancy_ocid": body["tenancy_ocid"].strip(),
        "fingerprint": body["fingerprint"].strip(),
        "region": body["region"].strip(),
        "home_region": "",
        "pem": body["pem"],
    }
    client = oci_client.get_client(creds)
    try:
        home_region = client.get_home_region()
        client.list_availability_domains()  # 顺带校验凭据可用
    except oci.exceptions.ServiceError as exc:
        status = 401 if exc.status in (401, 403) else 400
        msg = "凭据校验失败：{}".format(exc.message or exc.code)
        raise quota.QuotaError("credential_invalid", msg, status=status)
    except Exception as exc:  # noqa: BLE001
        raise quota.QuotaError("credential_invalid", "凭据校验失败：{}".format(exc), status=400)

    if not home_region:
        return JSONResponse({
            "error": "home_region_unknown",
            "message": "无法确定租户 home region，请检查凭据权限",
        }, status_code=400)
    submitted = creds["region"]
    if submitted != home_region:
        return JSONResponse({
            "error": "region_not_home",
            "message": ("当前 region `{}` 不是租户 home region `{}`。Always Free 资源仅在 home region 免费，"
                        "在其他 region 创建 VM.Standard.E2.1.Micro 将按量计费。请将 Profile 的 region 改为 home region。"
                        ).format(submitted, home_region),
            "home_region": home_region,
            "submitted_region": submitted,
        }, status_code=400)

    now = iso()
    with db.session() as conn:
        cur = conn.execute(
            "INSERT INTO oci_profiles(name,user_ocid,tenancy_ocid,fingerprint,region,home_region,"
            "pem_enc,ssh_public_key,validation_status,last_validated_at,created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (name, creds["user_ocid"], creds["tenancy_ocid"], creds["fingerprint"], submitted,
             home_region, crypto.encrypt(creds["pem"]), ssh_public_key or None, "validated", now, now),
        )
        new_id = cur.lastrowid
    row = db.one("SELECT * FROM oci_profiles WHERE id=?", (new_id,))
    return {"ok": True, "profile": _public(row)}


@router.get("")
def list_profiles(request: Request):
    db = request.app.state.db
    rows = db.all("SELECT * FROM oci_profiles ORDER BY id ASC")
    result = []
    for row in rows:
        item = _public(row)
        cnt = db.one("SELECT COUNT(*) AS c FROM tasks WHERE profile_id=?", (row["id"],))
        item["task_count"] = cnt["c"] if cnt else 0
        result.append(item)
    return {"profiles": result}


def _get_client_for(request: Request, profile_id: int):
    db = request.app.state.db
    crypto = get_crypto(request)
    row = db.one("SELECT * FROM oci_profiles WHERE id=?", (profile_id,))
    if row is None:
        raise quota.QuotaError("profile_not_found", "Profile 不存在", status=404)
    return row, _creds_from_row(row, crypto)


@router.get("/{profile_id}/availability-domains")
def availability_domains(request: Request, profile_id: int):
    row, creds = _get_client_for(request, profile_id)
    client = oci_client.get_client(creds)
    ads, _cached, _ts = oci_client.cached_read(
        profile_id, "availability_domains", {}, client.list_availability_domains
    )
    return {"availability_domains": [{"name": a} for a in ads],
            "domain_hint": "免费实例（AMD/ARM）通常仅在一个 AD 有配额"}


@router.get("/{profile_id}/images")
def images(request: Request, profile_id: int, shape: str = oci_client.SHAPE_AMD):
    row, creds = _get_client_for(request, profile_id)
    client = oci_client.get_client(creds)
    data, cached, cached_at = oci_client.cached_read(
        profile_id, "images", {"shape": shape}, lambda: client.list_images(shape)
    )
    return {"images": data, "cached": bool(cached),
            "cached_at": quota._epoch_to_iso(cached_at)}


@router.get("/{profile_id}/free-storage")
def free_storage(request: Request, profile_id: int, refresh: int = 0):
    row, creds = _get_client_for(request, profile_id)
    client = oci_client.get_client(creds)
    data, _cached, _ts = quota.fetch_free_storage(profile_id, client, refresh=bool(refresh))
    data["max_boot_gb"] = quota.allowed_max_boot_gb(data)
    return data


@router.post("/ssh-keygen")
async def ssh_keygen(request: Request, sess: dict = Depends(require_api_auth)):
    """生成 ed25519 密钥对；私钥仅在响应中返回一次，不落库、不写日志。"""
    require_csrf(request, sess)
    key = Ed25519PrivateKey.generate()
    public_raw = key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    public_key = "ssh-ed25519 " + base64.b64encode(public_raw).decode("ascii") + " oci-panel"
    private_key = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.OpenSSH,
        serialization.NoEncryption(),
    ).decode("utf-8")
    return {"public_key": public_key, "private_key": private_key}


@router.post("/{profile_id}/ssh-key")
async def update_profile_ssh_key(request: Request, profile_id: int,
                                 sess: dict = Depends(require_api_auth)):
    require_csrf(request, sess)
    db = request.app.state.db
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "bad_request", "message": "请求体必须为 JSON"}, status_code=400)
    ssh_public_key = (body.get("ssh_public_key") or "").strip()
    if not _valid_ssh_key(ssh_public_key):
        return JSONResponse({"error": "invalid_ssh_key",
                             "message": "SSH 公钥格式非法：需以 ssh-rsa / ssh-ed25519 / ecdsa-sha2- 开头"},
                            status_code=400)
    row = db.one("SELECT id FROM oci_profiles WHERE id=?", (profile_id,))
    if row is None:
        return JSONResponse({"error": "profile_not_found", "message": "Profile 不存在"}, status_code=404)
    with db.session() as conn:
        conn.execute("UPDATE oci_profiles SET ssh_public_key=? WHERE id=?", (ssh_public_key, profile_id))
    return {"ok": True, "ssh_public_key": ssh_public_key}


@router.delete("/{profile_id}")
def delete_profile(request: Request, profile_id: int, sess: dict = Depends(require_api_auth)):
    require_csrf(request, sess)
    db = request.app.state.db
    with db.session() as conn:
        conn.execute("DELETE FROM oci_profiles WHERE id=?", (profile_id,))
    oci_client.invalidate_profile(profile_id)
    return {"ok": True}
