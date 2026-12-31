"""任务接口与 worker 协议（06 §3.4~§3.7、§4）。

写路径原则（05 §1.4）：先读只用于诊断，成功与否以条件 UPDATE 命中一行为准。
"""

from __future__ import annotations

import json
import re
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Header, Response

from backend.config import DATA_DIR, WORKER_TOKEN
from backend.db import fingerprint, get_conn
from backend.errors import ApiError
from backend.state_machine import conflict, log_event, now
from backend.storage import safe_resolve, sha256_bytes

router = APIRouter(tags=["jobs"])


def require_worker_token(x_worker_token: str = Header("", alias="X-Worker-Token")) -> None:
    if x_worker_token != WORKER_TOKEN:
        raise ApiError("TL-4001", "worker 令牌缺失或不匹配", {})


internal = APIRouter(
    prefix="/internal/worker",
    tags=["worker"],
    dependencies=[Depends(require_worker_token)],
)

LEASE_SECONDS = 300
CANCEL_ACTIVE_STATES = ("TRAINING", "EVALUATING")
JOB_ID_RE = re.compile(r"^job_[0-9a-f]{6,32}$")


def _iso_after(seconds: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(timespec="seconds")


def _attempt_value(payload: dict) -> int:
    """attempt 必须是整数：反序列化后的脏值一律 TL-4001，而不是 500。"""
    value = payload.get("attempt", -1)
    if isinstance(value, bool) or not isinstance(value, int):
        try:
            value = int(value)
        except (TypeError, ValueError):
            raise ApiError("TL-4001", "attempt 必须是整数", {"attempt": value}) from None
    return value


def _job(conn: sqlite3.Connection, job_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM job WHERE job_id = ?", (job_id,)).fetchone()
    if row is None:
        raise ApiError("TL-4041", "任务不存在", {"job_id": job_id})
    return row


def _payload(conn: sqlite3.Connection, row: sqlite3.Row, with_events: bool = False) -> dict:
    error = None
    if row["error_code"] or row["error_message"]:
        error = {"code": row["error_code"], "message": row["error_message"]}
    body = {
        "job_id": row["job_id"],
        "profile_id": row["profile_id"],
        "profile_version": row["profile_version"],
        "definition_sha256": row["definition_sha256"],
        "dataset_id": row["dataset_id"],
        "recipe_id": row["recipe_id"],
        "state": row["state"],
        "attempt": row["attempt"],
        "current_stage": row["current_stage"],
        # 训练指标由 worker 回传后才有值；未产生时按契约给 null，不伪造 0
        "progress": None,
        "dataset_sha256": row["dataset_sha256"],
        "recipe_snapshot": json.loads(row["recipe_snapshot"]),
        "peak_mem_gb": None,
        "s_per_step": None,
        "error": error,
        "release_state": row["release_state"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
    }
    if with_events:
        body["events"] = [
            dict(e)
            for e in conn.execute(
                "SELECT from_state, to_state, attempt, note, created_at FROM job_event WHERE job_id = ? ORDER BY event_id",
                (row["job_id"],),
            ).fetchall()
        ]
        # 与 GET /jobs/{id}/artifacts 共用同一查询：软删除产物在详情里也不出现
        body["artifacts"] = _artifact_items(conn, row["job_id"])
    return body


# ---------------------------------------------------------------- 产物（06 §3.8、FR-10）


def _artifact_items(conn: sqlite3.Connection, job_id: str) -> list[dict]:
    rows = conn.execute(
        "SELECT kind, path, sha256, size_bytes, meta_json, created_at FROM artifact"
        " WHERE job_id = ? AND is_deleted = 0 ORDER BY created_at, kind",
        (job_id,),
    ).fetchall()
    items = []
    for row in rows:
        try:
            meta = json.loads(row["meta_json"] or "{}")
        except json.JSONDecodeError:
            meta = {}
        items.append(
            {
                "kind": row["kind"],
                "path": row["path"],
                "sha256": row["sha256"],
                "size_bytes": row["size_bytes"],
                "meta": meta,
                "created_at": row["created_at"],
            }
        )
    return items


@router.get("/jobs/{job_id}/artifacts")
def list_artifacts(job_id: str, conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    """产物明细：软删除的行不再出现，删除训练记录不影响已发布产物的可查询性（FR-10）。"""
    _job(conn, job_id)
    items = _artifact_items(conn, job_id)
    return {"items": items, "total": len(items)}


@router.get("/jobs/{job_id}/release")
def get_release(job_id: str, conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    """发布状态只读（09 §6 第 1 条：合并/GGUF/量化走手工搬运，不提供一键部署接口）。"""
    row = _job(conn, job_id)
    exported = [item for item in _artifact_items(conn, job_id) if item["kind"] in ("MERGED", "GGUF")]
    return {
        "job_id": job_id,
        "release_state": row["release_state"],
        "manual": True,
        "artifacts": exported,
    }


def _write_orphan(job_id: str, attempt: int, payload: dict) -> None:
    """被拒的写回落盘留存（05 §1.4）：仅合法 job_id、独占创建，不覆盖任何既有文件。"""
    if not JOB_ID_RE.fullmatch(job_id):
        return
    base = safe_resolve(DATA_DIR, f"artifacts/{job_id}/orphan/{attempt}")
    base.mkdir(parents=True, exist_ok=True)
    body = json.dumps(payload, ensure_ascii=False, indent=2)
    for index in range(50):
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")
        target = base / f"result-{stamp}-{index}.json"
        try:
            with target.open("x", encoding="utf-8") as handle:
                handle.write(body)
            return
        except FileExistsError:
            continue


# ---------------------------------------------------------------- 任务


def _replay(
    conn: sqlite3.Connection,
    existing: sqlite3.Row,
    profile_id: str,
    dataset_id: str,
    recipe_id: str,
    declared_version: str = "",
) -> dict:
    """同一幂等键只允许同一请求体：任一标识不一致即 TL-4002（05 §1.3）。"""
    mismatch = (
        existing["profile_id"] != profile_id
        or existing["dataset_id"] != dataset_id
        or existing["recipe_id"] != recipe_id
        or (declared_version and declared_version != str(existing["profile_version"]))
    )
    if mismatch:
        raise ApiError(
            "TL-4002",
            "幂等键已被不同请求占用",
            {
                "existing_job_id": existing["job_id"],
                "existing": {
                    "profile_id": existing["profile_id"],
                    "profile_version": existing["profile_version"],
                    "dataset_id": existing["dataset_id"],
                    "recipe_id": existing["recipe_id"],
                },
            },
        )
    return _payload(conn, existing)


@router.post("/jobs", status_code=201)
def create_job(
    payload: dict,
    response: Response,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict:
    profile_id = str(payload.get("profile_id", "")).strip()
    dataset_id = str(payload.get("dataset_id", "")).strip()
    recipe_id = str(payload.get("recipe_id", "")).strip()
    if not profile_id or not dataset_id or not recipe_id:
        raise ApiError("TL-4001", "profile_id、dataset_id 与 recipe_id 必填", {})

    declared = str(payload.get("profile_version", "")).strip()

    # 幂等优先（05 §1.3）：已有键无论依赖是否仍可用都按原任务回放，不再校验依赖
    existing = conn.execute("SELECT * FROM job WHERE idempotency_key = ?", (idempotency_key,)).fetchone()
    if existing is not None:
        response.status_code = 200
        return _replay(conn, existing, profile_id, dataset_id, recipe_id, declared)

    dataset = conn.execute("SELECT * FROM dataset WHERE dataset_id = ?", (dataset_id,)).fetchone()
    if dataset is None:
        raise ApiError("TL-4041", "数据集不存在", {"dataset_id": dataset_id})

    # 版本来源固定为数据集绑定；客户端传入的版本只做一致性校验
    if declared and declared != str(dataset["profile_version"]):
        raise ApiError(
            "TL-4001",
            "profile_version 与数据集绑定不一致（不做自动升级）",
            {"declared": declared, "dataset_profile_version": dataset["profile_version"]},
        )
    if dataset["profile_id"] != profile_id:
        raise ApiError(
            "TL-4093",
            "数据集绑定的 profile 与请求不一致",
            {
                "reason": "PROFILE_BINDING_MISMATCH",
                "requested": profile_id,
                "dataset": {"profile_id": dataset["profile_id"], "profile_version": dataset["profile_version"]},
            },
        )

    profile = conn.execute(
        "SELECT * FROM profile WHERE profile_id = ? AND version = ?",
        (profile_id, dataset["profile_version"]),
    ).fetchone()
    if profile is None:
        raise ApiError(
            "TL-4001",
            "profile 版本不存在",
            {"profile_id": profile_id, "version": dataset["profile_version"]},
        )
    if profile["status"] != "ACTIVE":
        raise ApiError(
            "TL-4093",
            "profile 版本不是 ACTIVE",
            {"profile_id": profile_id, "version": profile["version"], "status": profile["status"]},
        )

    if dataset["state"] != "APPROVED":
        raise ApiError("TL-4092", "数据集未审批", {"current_state": dataset["state"]})

    recipe = conn.execute("SELECT * FROM recipe WHERE recipe_id = ?", (recipe_id,)).fetchone()
    if recipe is None or not recipe["is_active"]:
        raise ApiError("TL-4221", "配方不存在或已停用", {"recipe_id": recipe_id})

    fp = fingerprint(profile_id, profile["version"], profile["definition_sha256"], dataset_id, recipe_id)

    job_id = "job_" + uuid.uuid4().hex[:12]
    try:
        conn.execute(
            "INSERT INTO job (job_id, idempotency_key, idem_fingerprint, profile_id, profile_version,"
            " definition_sha256, dataset_id, recipe_id, state, attempt, recipe_snapshot, dataset_sha256,"
            " release_state, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                job_id,
                idempotency_key,
                fp,
                profile_id,
                profile["version"],
                profile["definition_sha256"],
                dataset_id,
                recipe_id,
                "QUEUED",
                0,
                json.dumps({k: recipe[k] for k in recipe.keys()}, ensure_ascii=False),
                dataset["sha256"],
                "NOT_REQUESTED",
                now(),
                now(),
            ),
        )
        conn.execute(
            "INSERT INTO job_event (job_id, from_state, to_state, attempt, note, created_at) VALUES (?,?,?,?,?,?)",
            (job_id, None, "QUEUED", 0, "CREATED", now()),
        )
        # 写锁已持有时再核一次状态：避免「检查 ACTIVE → 停用提交 → 插入队列」留下引用 DISABLED 的任务
        guard = conn.execute(
            "SELECT status FROM profile WHERE profile_id = ? AND version = ?",
            (profile_id, profile["version"]),
        ).fetchone()
        if guard is None or guard["status"] != "ACTIVE":
            conn.rollback()
            raise ApiError(
                "TL-4093",
                "profile 版本在创建任务期间被停用",
                {
                    "profile_id": profile_id,
                    "version": profile["version"],
                    "status": guard["status"] if guard is not None else "MISSING",
                },
            )
        conn.commit()
    except sqlite3.IntegrityError:
        conn.rollback()
        winner = conn.execute("SELECT * FROM job WHERE idempotency_key = ?", (idempotency_key,)).fetchone()
        if winner is None:
            raise
        response.status_code = 200
        return _replay(conn, winner, profile_id, dataset_id, recipe_id, declared)

    return _payload(conn, _job(conn, job_id))


@router.get("/jobs")
def list_jobs(
    state: str = "",
    page: int = 1,
    page_size: int = 20,
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict:
    if page < 1:
        raise ApiError("TL-4001", "page 从 1 开始", {"page": page})
    if page_size < 1 or page_size > 100:
        raise ApiError("TL-4001", "page_size 取值范围 1~100", {"page_size": page_size})
    where, params = ("WHERE state = ?", (state,)) if state else ("", ())
    total = conn.execute(f"SELECT COUNT(*) AS c FROM job {where}", params).fetchone()["c"]
    rows = conn.execute(
        f"SELECT * FROM job {where} ORDER BY created_at DESC, rowid DESC LIMIT ? OFFSET ?",
        (*params, page_size, (page - 1) * page_size),
    ).fetchall()
    return {"items": [_payload(conn, r) for r in rows], "total": total, "page": page, "page_size": page_size}


@router.get("/jobs/{job_id}")
def get_job(job_id: str, conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return _payload(conn, _job(conn, job_id), with_events=True)


@router.post("/jobs/{job_id}/cancel")
def cancel_job(
    job_id: str,
    payload: dict,
    response: Response,
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict:
    reason = str(payload.get("reason", ""))[:200]

    for _ in range(3):
        row = _job(conn, job_id)

        if row["state"] == "CANCEL_REQUESTED":
            response.status_code = 200
            return _payload(conn, row)

        if row["state"] == "QUEUED":
            stamp = now()
            cur = conn.execute(
                "UPDATE job SET state = 'CANCELED', updated_at = ?, finished_at = ?"
                " WHERE job_id = ? AND state = 'QUEUED' AND attempt = ?",
                (stamp, stamp, job_id, row["attempt"]),
            )
            if cur.rowcount != 1:
                conn.rollback()
                continue
            log_event(conn, job_id, "QUEUED", "CANCELED", row["attempt"], reason or "cancel while queued")
            conn.commit()
            return _payload(conn, _job(conn, job_id))

        if row["state"] in CANCEL_ACTIVE_STATES:
            stamp = now()
            cur = conn.execute(
                "UPDATE job SET state = 'CANCEL_REQUESTED', attempt = attempt + 1, lease_owner = NULL,"
                " cancel_owner = ?, cancel_requested_at = ?, stage_started_at = NULL, updated_at = ?"
                " WHERE job_id = ? AND state = ? AND attempt = ?",
                (row["lease_owner"], stamp, stamp, job_id, row["state"], row["attempt"]),
            )
            if cur.rowcount != 1:
                conn.rollback()
                continue
            log_event(
                conn,
                job_id,
                row["state"],
                "CANCEL_REQUESTED",
                row["attempt"] + 1,
                reason or "cancel requested",
            )
            conn.commit()
            response.status_code = 202
            return {
                **_payload(conn, _job(conn, job_id)),
                "cancel_note": "TRAINING_COMPLETED" if row["state"] == "EVALUATING" else "CANCELING",
            }

        raise ApiError(
            "TL-4091",
            "当前状态不允许取消",
            {"current_state": row["state"], "reason": "ALREADY_ADVANCED"},
        )

    raise conflict(_job(conn, job_id), None)


@router.post("/jobs/{job_id}/retry")
def retry_job(job_id: str, conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    row = _job(conn, job_id)
    # 05 §1.8：profile 停用后禁止 retry/重新评测；旧库无 profile 快照的任务同样不可重试
    if not row["definition_sha256"]:
        raise ApiError(
            "TL-4093",
            "任务缺少 profile 快照（旧库不可验证数据），不可重试",
            {"job_id": job_id, "reason": "PROFILE_UNVERIFIABLE"},
        )
    profile = conn.execute(
        "SELECT status FROM profile WHERE profile_id = ? AND version = ?",
        (row["profile_id"], row["profile_version"]),
    ).fetchone()
    if profile is None or profile["status"] != "ACTIVE":
        raise ApiError(
            "TL-4093",
            "profile 已停用，禁止重试或重新评测",
            {
                "profile_id": row["profile_id"],
                "version": row["profile_version"],
                "status": profile["status"] if profile is not None else "MISSING",
            },
        )
    has_adapter = conn.execute(
        "SELECT 1 FROM artifact WHERE job_id = ? AND kind = 'ADAPTER' AND is_deleted = 0", (job_id,)
    ).fetchone()
    cur = conn.execute(
        "UPDATE job SET state = 'QUEUED', finished_at = NULL, current_stage = NULL, stage_started_at = NULL,"
        " error_code = NULL, error_message = NULL, updated_at = ?"
        " WHERE job_id = ? AND state = ? AND attempt = ?",
        (now(), job_id, row["state"], row["attempt"]),
    )
    if cur.rowcount != 1:
        conn.rollback()
        fresh = _job(conn, job_id)
        raise ApiError(
            "TL-4091",
            "只有失败或超时任务可以重试",
            {"current_state": fresh["state"], "allowed": ["FAILED", "TIMED_OUT"]},
        )
    log_event(conn, job_id, row["state"], "QUEUED", row["attempt"], "retry")
    # 同 create_job：写锁内复核 profile 仍为 ACTIVE，避免与 disable 交错
    guard = conn.execute(
        "SELECT status FROM profile WHERE profile_id = ? AND version = ?",
        (row["profile_id"], row["profile_version"]),
    ).fetchone()
    if guard is None or guard["status"] != "ACTIVE":
        conn.rollback()
        raise ApiError(
            "TL-4093",
            "profile 版本在重试期间被停用",
            {
                "profile_id": row["profile_id"],
                "version": row["profile_version"],
                "status": guard["status"] if guard is not None else "MISSING",
            },
        )
    conn.commit()
    return {**_payload(conn, _job(conn, job_id)), "reuse_adapter": has_adapter is not None}


# ---------------------------------------------------------------- worker 协议


@internal.post("/claim", response_model=None)
def claim(payload: dict, conn: sqlite3.Connection = Depends(get_conn)):
    worker_id = str(payload.get("worker_id", ""))
    if not worker_id:
        raise ApiError("TL-4001", "worker_id 必填", {})

    for _ in range(3):
        candidate = conn.execute(
            "SELECT job_id FROM job WHERE state = 'QUEUED' AND definition_sha256 <> ''"
            " ORDER BY created_at, rowid LIMIT 1"
        ).fetchone()
        if candidate is None:
            return Response(status_code=204)
        job_id = candidate["job_id"]
        stamp = now()
        cursor = conn.execute(
            "UPDATE job SET state = 'TRAINING', attempt = attempt + 1, lease_owner = ?, lease_expires_at = ?,"
            " current_stage = 'TRAINING', started_at = ?, stage_started_at = ?, updated_at = ?"
            " WHERE job_id = ? AND state = 'QUEUED'",
            (worker_id, _iso_after(LEASE_SECONDS), stamp, stamp, stamp, job_id),
        )
        if cursor.rowcount == 1:
            row = _job(conn, job_id)
            log_event(conn, job_id, "QUEUED", "TRAINING", row["attempt"], f"claimed by {worker_id}")
            conn.commit()
            profile = conn.execute(
                "SELECT * FROM profile WHERE profile_id = ? AND version = ?",
                (row["profile_id"], row["profile_version"]),
            ).fetchone()
            return {
                "job_id": job_id,
                "attempt": row["attempt"],
                "lease_seconds": LEASE_SECONDS,
                "dataset_sha256": row["dataset_sha256"],
                "recipe": json.loads(row["recipe_snapshot"]),
                "dataset_path": f"data/raw/{row['dataset_sha256']}.jsonl",
                "output_dir": f"artifacts/{job_id}/adapter/{row['attempt']}",
                "profile": {
                    "profile_id": row["profile_id"],
                    "version": row["profile_version"],
                    "definition_sha256": row["definition_sha256"],
                    "definition": json.loads(profile["definition_json"]) if profile is not None else None,
                },
            }
        conn.rollback()

    return Response(status_code=204)


def _fencing_detail(row: sqlite3.Row, attempt: int) -> dict:
    return {
        "current_state": row["state"],
        "required_attempt": row["attempt"],
        "received_attempt": attempt,
    }


@internal.post("/{job_id}/heartbeat")
def heartbeat(
    job_id: str,
    payload: dict,
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict:
    worker_id = str(payload.get("worker_id", ""))
    attempt = _attempt_value(payload)
    _job(conn, job_id)
    expires = _iso_after(LEASE_SECONDS)
    cur = conn.execute(
        "UPDATE job SET lease_expires_at = ?, updated_at = ?"
        " WHERE job_id = ? AND state IN ('TRAINING','EVALUATING') AND attempt = ? AND lease_owner = ?",
        (expires, now(), job_id, attempt, worker_id),
    )
    if cur.rowcount != 1:
        conn.rollback()
        raise ApiError("TL-4091", "心跳被拒：状态、尝试号或租约已变化", _fencing_detail(_job(conn, job_id), attempt))
    conn.commit()
    return {"job_id": job_id, "lease_expires_at": expires}


@internal.post("/{job_id}/result")
def submit_result(
    job_id: str,
    payload: dict,
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict:
    worker_id = str(payload.get("worker_id", ""))
    attempt = _attempt_value(payload)
    artifact = payload.get("artifact") or {}

    row = _job(conn, job_id)
    if row["state"] != "TRAINING" or row["attempt"] != attempt or row["lease_owner"] != worker_id:
        _write_orphan(job_id, attempt, payload)
        raise ApiError("TL-4091", "写回被拒：状态、尝试号或租约已变化", _fencing_detail(row, attempt))

    rel_path = str(artifact.get("path", ""))
    declared = str(artifact.get("sha256", ""))
    target = safe_resolve(DATA_DIR, rel_path)
    if not target.exists() or not target.is_file():
        raise ApiError("TL-5002", "产物文件不存在", {"path": rel_path})
    # 只读一次字节：哈希、大小与入库路径都源自同一份内容，校验后文件被替换也不影响结论
    raw = target.read_bytes()
    actual = sha256_bytes(raw)
    if declared and declared != actual:
        raise ApiError("TL-5002", "产物哈希不一致", {"expected": declared, "actual": actual})

    stamp = now()
    cur = conn.execute(
        "UPDATE job SET state = 'EVALUATING', current_stage = 'EVALUATING', stage_started_at = ?,"
        " lease_expires_at = ?, updated_at = ?"
        " WHERE job_id = ? AND state = 'TRAINING' AND attempt = ? AND lease_owner = ?",
        (stamp, _iso_after(LEASE_SECONDS), stamp, job_id, attempt, worker_id),
    )
    if cur.rowcount != 1:
        conn.rollback()
        fresh = _job(conn, job_id)
        _write_orphan(job_id, attempt, payload)
        raise ApiError("TL-4091", "写回被拒：状态、尝试号或租约已变化", _fencing_detail(fresh, attempt))

    snapshot_rel = f"artifacts/{job_id}/snapshots/{attempt}/{target.name}"
    snapshot = safe_resolve(DATA_DIR, snapshot_rel)
    snapshot.parent.mkdir(parents=True, exist_ok=True)
    snapshot.write_bytes(raw)

    conn.execute(
        "INSERT INTO artifact (artifact_id, job_id, kind, path, sha256, size_bytes, meta_json, created_at)"
        " VALUES (?,?,?,?,?,?,?,?)",
        (
            "art_" + uuid.uuid4().hex[:12],
            job_id,
            artifact.get("kind", "ADAPTER"),
            snapshot_rel,
            actual,
            len(raw),
            json.dumps(payload.get("summary", {}), ensure_ascii=False),
            stamp,
        ),
    )
    log_event(conn, job_id, "TRAINING", "EVALUATING", attempt, "adapter submitted")
    conn.commit()
    return _payload(conn, _job(conn, job_id))


@internal.post("/{job_id}/cancel-confirm")
def confirm_cancel(
    job_id: str,
    payload: dict,
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict:
    """worker 确认子进程已退出后调用：必须带发起取消时的 worker_id 与取消代次（attempt）。"""
    worker_id = str(payload.get("worker_id", ""))
    attempt = _attempt_value(payload)
    if not worker_id or attempt < 0:
        raise ApiError("TL-4001", "worker_id 与 attempt 必填", {})

    stamp = now()
    cur = conn.execute(
        "UPDATE job SET state = 'CANCELED', finished_at = ?, updated_at = ?"
        " WHERE job_id = ? AND state = 'CANCEL_REQUESTED' AND attempt = ? AND cancel_owner = ?",
        (stamp, stamp, job_id, attempt, worker_id),
    )
    if cur.rowcount != 1:
        conn.rollback()
        raise ApiError("TL-4091", "取消确认被拒：状态、取消代次或确认者不匹配", _fencing_detail(_job(conn, job_id), attempt))
    log_event(conn, job_id, "CANCEL_REQUESTED", "CANCELED", attempt, str(payload.get("note", ""))[:200] or "worker confirmed")
    conn.commit()
    return _payload(conn, _job(conn, job_id))


@internal.post("/{job_id}/fail")
def report_failure(
    job_id: str,
    payload: dict,
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict:
    worker_id = str(payload.get("worker_id", ""))
    attempt = _attempt_value(payload)
    message = str(payload.get("message", ""))[:200]
    row = _job(conn, job_id)

    stamp = now()
    cur = conn.execute(
        "UPDATE job SET state = 'FAILED', error_code = ?, error_message = ?, finished_at = ?,"
        " lease_owner = NULL, stage_started_at = NULL, updated_at = ?"
        " WHERE job_id = ? AND state IN ('TRAINING','EVALUATING') AND attempt = ? AND lease_owner = ?",
        (str(payload.get("error_code", "TL-5001")), message, stamp, stamp, job_id, attempt, worker_id),
    )
    if cur.rowcount != 1:
        conn.rollback()
        raise ApiError("TL-4091", "失败上报被拒：状态、尝试号或租约已变化", _fencing_detail(_job(conn, job_id), attempt))
    log_event(conn, job_id, row["state"], "FAILED", attempt, message)
    conn.commit()
    return {**_payload(conn, _job(conn, job_id)), "suggest_recipe": "rc_low_vram"}
