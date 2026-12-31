"""后台回收：阶段硬超时、取消兜底、租约过期回收（05 §1.4、§1.5、§1.6）。

所有处置都用条件 UPDATE（带源状态与 attempt），命中一行才写事件；
这样即使另一个扫描器或 worker 刚刚改了同一行，也不会把新状态改回去。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

from backend.state_machine import (
    EVAL_TIMEOUT_MINUTES,
    TRAIN_TIMEOUT_MINUTES,
    log_event,
    now,
)

CANCEL_GRACE_MINUTES = 5


def _parse(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _force_cancel(conn: sqlite3.Connection, row: sqlite3.Row, current: datetime) -> bool:
    requested = _parse(row["cancel_requested_at"])
    if requested is None or current - requested <= timedelta(minutes=CANCEL_GRACE_MINUTES):
        return False
    stamp = now()
    cursor = conn.execute(
        "UPDATE job SET state = 'CANCELED', finished_at = ?, stage_started_at = NULL, updated_at = ?"
        " WHERE job_id = ? AND state = 'CANCEL_REQUESTED' AND attempt = ?",
        (stamp, stamp, row["job_id"], row["attempt"]),
    )
    if cursor.rowcount != 1:
        return False
    log_event(conn, row["job_id"], "CANCEL_REQUESTED", "CANCELED", row["attempt"], "forced")
    return True


def _time_out(conn: sqlite3.Connection, row: sqlite3.Row, current: datetime) -> bool:
    stage_start = _parse(row["stage_started_at"]) or _parse(row["started_at"])
    if stage_start is None:
        return False
    limit = TRAIN_TIMEOUT_MINUTES if row["state"] == "TRAINING" else EVAL_TIMEOUT_MINUTES
    if current - stage_start <= timedelta(minutes=limit):
        return False
    stamp = now()
    cursor = conn.execute(
        "UPDATE job SET state = 'TIMED_OUT', attempt = attempt + 1, lease_owner = NULL,"
        " current_stage = 'TIMED_OUT', stage_started_at = NULL, updated_at = ?, finished_at = ?"
        " WHERE job_id = ? AND state = ? AND attempt = ?",
        (stamp, stamp, row["job_id"], row["state"], row["attempt"]),
    )
    if cursor.rowcount != 1:
        return False
    log_event(conn, row["job_id"], row["state"], "TIMED_OUT", row["attempt"] + 1, f"hard timeout {limit}min")
    return True


def _requeue(conn: sqlite3.Connection, row: sqlite3.Row, current: datetime) -> bool:
    expires = _parse(row["lease_expires_at"])
    if expires is None or expires >= current:
        return False
    cursor = conn.execute(
        "UPDATE job SET state = 'QUEUED', lease_owner = NULL, lease_expires_at = NULL, stage_started_at = NULL,"
        " updated_at = ? WHERE job_id = ? AND state = ? AND attempt = ? AND lease_expires_at = ?",
        (now(), row["job_id"], row["state"], row["attempt"], row["lease_expires_at"]),
    )
    if cursor.rowcount != 1:
        return False
    log_event(conn, row["job_id"], row["state"], "QUEUED", row["attempt"], "lease expired")
    return True


def reclaim_expired(conn: sqlite3.Connection) -> list[dict]:
    """返回本次处置的任务，便于日志与测试断言。"""
    current = datetime.now(timezone.utc)
    actions: list[dict] = []

    waiting = conn.execute("SELECT * FROM job WHERE state = 'CANCEL_REQUESTED'").fetchall()
    for row in waiting:
        if _force_cancel(conn, row, current):
            actions.append({"job_id": row["job_id"], "action": "FORCED_CANCELED"})

    for row in conn.execute(
        "SELECT * FROM job WHERE state IN ('TRAINING','EVALUATING')"
    ).fetchall():
        if _time_out(conn, row, current):
            actions.append({"job_id": row["job_id"], "action": "TIMED_OUT"})
            continue
        if _requeue(conn, row, current):
            actions.append({"job_id": row["job_id"], "action": "REQUEUED"})

    conn.commit()
    return actions
