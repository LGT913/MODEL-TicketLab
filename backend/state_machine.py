"""任务状态机（05 §1.2、§1.4、§1.5、§1.6）：白名单迁移 + 条件更新 + 事件留痕。

约定：读只用于诊断，成功与否以「条件 UPDATE 命中一行」为准（fencing 落在 SQL 里）。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

from backend.errors import ApiError

TERMINAL = {"COMPLETED", "FAILED", "CANCELED", "TIMED_OUT", "REJECTED"}

TRANSITIONS: dict[str, set[str]] = {
    "VALIDATING": {"AWAITING_APPROVAL", "REJECTED", "FAILED"},
    "AWAITING_APPROVAL": {"QUEUED", "REJECTED"},
    "QUEUED": {"TRAINING", "CANCELED"},
    "TRAINING": {"EVALUATING", "FAILED", "CANCEL_REQUESTED", "TIMED_OUT", "QUEUED"},
    "EVALUATING": {"COMPLETED", "FAILED", "CANCEL_REQUESTED", "TIMED_OUT", "QUEUED"},
    "CANCEL_REQUESTED": {"CANCELED"},
    "FAILED": {"QUEUED"},
    "TIMED_OUT": {"QUEUED"},
}

# transition() 允许改写的字段白名单：越界即编程错误，直接抛异常而不是拼进 SQL。
MUTABLE_FIELDS = {
    "current_stage",
    "lease_owner",
    "lease_expires_at",
    "stage_started_at",
    "started_at",
    "finished_at",
    "error_code",
    "error_message",
    "cancel_owner",
    "cancel_requested_at",
    "release_state",
}

TRAIN_TIMEOUT_MINUTES = 30
EVAL_TIMEOUT_MINUTES = 15


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def allowed(state: str) -> list[str]:
    return sorted(TRANSITIONS.get(state, set()))


def ensure(current: str, target: str) -> None:
    if target not in TRANSITIONS.get(current, set()):
        raise ApiError(
            "TL-4091",
            f"非法状态迁移 {current} → {target}",
            {"current_state": current, "allowed": allowed(current)},
        )


def log_event(
    conn: sqlite3.Connection,
    job_id: str,
    from_state: str | None,
    to_state: str,
    attempt: int,
    note: str | None = None,
) -> None:
    conn.execute(
        "INSERT INTO job_event (job_id, from_state, to_state, attempt, note, created_at) VALUES (?,?,?,?,?,?)",
        (job_id, from_state, to_state, attempt, note, now()),
    )


def conflict(row: sqlite3.Row | None, attempt: int | None) -> ApiError:
    """统一的状态冲突错误：状态不符给 current_state，代次不符补 attempt 字段。"""
    detail: dict = {"current_state": row["state"] if row is not None else None}
    if attempt is not None:
        detail["required_attempt"] = row["attempt"] if row is not None else None
        detail["received_attempt"] = attempt
    return ApiError("TL-4091", "状态或尝试号已变化", detail)


def transition(
    conn: sqlite3.Connection,
    job_id: str,
    target: str,
    attempt: int | None = None,
    note: str | None = None,
    *,
    from_states: tuple[str, ...] | None = None,
    fields: dict | None = None,
    require_owner: str | None = None,
) -> sqlite3.Row:
    """条件迁移：WHERE state IN from_states AND attempt=? AND lease_owner=? 命中一行才算成功。"""
    row = conn.execute("SELECT * FROM job WHERE job_id = ?", (job_id,)).fetchone()
    if row is None:
        raise ApiError("TL-4041", "任务不存在", {"job_id": job_id})
    ensure(row["state"], target)
    if from_states is not None and row["state"] not in from_states:
        raise conflict(row, attempt)

    values = dict(fields or {})
    if target in TERMINAL:
        values["finished_at"] = now()
    illegal = set(values) - MUTABLE_FIELDS
    if illegal:
        raise RuntimeError(f"transition 不允许改写的字段：{sorted(illegal)}")

    sets = ["state = ?", "updated_at = ?"]
    params: list = [target, now()]
    for key, value in values.items():
        sets.append(f"{key} = ?")
        params.append(value)

    where = ["job_id = ?", "state = ?"]
    where_params: list = [job_id, row["state"]]
    if attempt is not None:
        where.append("attempt = ?")
        where_params.append(attempt)
    if require_owner is not None:
        where.append("lease_owner = ?")
        where_params.append(require_owner)

    cursor = conn.execute(
        f"UPDATE job SET {', '.join(sets)} WHERE {' AND '.join(where)}",
        (*params, *where_params),
    )
    if cursor.rowcount != 1:
        fresh = conn.execute("SELECT * FROM job WHERE job_id = ?", (job_id,)).fetchone()
        raise conflict(fresh or row, attempt)

    log_event(conn, job_id, row["state"], target, row["attempt"], note)
    return conn.execute("SELECT * FROM job WHERE job_id = ?", (job_id,)).fetchone()
