"""数据集接口（06 §3.1 ~ §3.5）。"""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, File, Form, Response, UploadFile

from backend.config import CUTOFF_LEN
from backend.db import get_conn
from backend.errors import ApiError
from backend.ingest import parse_jsonl, read_limited
from backend.profiles import assert_uploadable, definition_of
from backend.storage import relative_to_data, save_raw, sha256_bytes
from worker.data import audit_rows, load_frozen_inputs

router = APIRouter(prefix="/datasets", tags=["datasets"])


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _dataset_row(conn: sqlite3.Connection, dataset_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM dataset WHERE dataset_id = ?", (dataset_id,)).fetchone()
    if row is None:
        raise ApiError("TL-4041", "数据集不存在", {"dataset_id": dataset_id})
    return row


def _latest_report(conn: sqlite3.Connection, dataset_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM data_report WHERE dataset_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (dataset_id,),
    ).fetchone()


def _report_payload(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    hard_errors = json.loads(row["hard_errors_json"])
    return {
        "report_id": row["report_id"],
        "dup_rate": row["dup_rate"],
        "len_p50": row["len_p50"],
        "len_p95": row["len_p95"],
        "truncate_ratio": row["truncate_ratio"],
        "schema_error_count": row["schema_error_count"],
        "leak_count": row["leak_count"],
        "hard_error_count": len(hard_errors),
        "hard_errors": hard_errors,
        "warnings": json.loads(row["warnings_json"]),
        "error_samples": json.loads(row["error_samples_json"]),
        "field_dist": json.loads(row["field_dist_json"] or "{}"),
        "created_at": row["created_at"],
    }


def _profile_definition(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    """数据集绑定的 profile 版本定义（质检/重审必须按该版本，不查「当前 ACTIVE」）。"""
    if not row["profile_id"]:
        raise ApiError(
            "TL-4093",
            "数据集没有可用的 profile 绑定（旧库不可验证数据）",
            {"dataset_id": row["dataset_id"], "reason": "PROFILE_UNVERIFIABLE"},
        )
    profile = conn.execute(
        "SELECT * FROM profile WHERE profile_id = ? AND version = ?",
        (row["profile_id"], row["profile_version"]),
    ).fetchone()
    if profile is None:
        raise ApiError(
            "TL-4093",
            "数据集绑定的 profile 版本已不存在",
            {"profile_id": row["profile_id"], "version": row["profile_version"]},
        )
    return definition_of(profile)


def _run_audit(conn: sqlite3.Connection, row: sqlite3.Row, expected_state: str | None = None) -> sqlite3.Row:
    from backend.config import DATA_DIR

    definition = _profile_definition(conn, row)
    path = DATA_DIR / row["path"]
    parsed = parse_jsonl(path.read_bytes(), row["path"])
    result = audit_rows(parsed.rows, parsed.line_errors, CUTOFF_LEN, load_frozen_inputs(), definition)
    state = "REJECTED" if result.hard_errors else "AWAITING_APPROVAL"
    conn.execute(
        "INSERT INTO data_report (report_id, dataset_id, dup_rate, len_p50, len_p95, truncate_ratio,"
        " schema_error_count, leak_count, hard_errors_json, warnings_json, error_samples_json,"
        " field_dist_json, created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            "rep_" + uuid.uuid4().hex[:12],
            row["dataset_id"],
            result.dup_rate,
            result.len_p50,
            result.len_p95,
            result.truncate_ratio,
            result.schema_error_count,
            result.leak_count,
            json.dumps(result.hard_errors, ensure_ascii=False),
            json.dumps(result.warnings, ensure_ascii=False),
            json.dumps(result.error_samples, ensure_ascii=False),
            json.dumps(result.field_dist, ensure_ascii=False),
            _now(),
        ),
    )
    if expected_state is None:
        cur = conn.execute(
            "UPDATE dataset SET state = ?, row_count = ? WHERE dataset_id = ?",
            (state, len(parsed.rows), row["dataset_id"]),
        )
    else:
        cur = conn.execute(
            "UPDATE dataset SET state = ?, row_count = ? WHERE dataset_id = ? AND state = ?",
            (state, len(parsed.rows), row["dataset_id"], expected_state),
        )
    if cur.rowcount != 1:
        conn.rollback()
        raise ApiError("TL-4091", "并发质检冲突，请刷新后重试", {"dataset_id": row["dataset_id"]})
    conn.commit()
    return _dataset_row(conn, row["dataset_id"])


def _duplicate_payload(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    """重复上传：复用原数据集，同时把最新质检报告一并返回，页面无需再刷新。"""
    return {
        "dataset_id": row["dataset_id"],
        "profile_id": row["profile_id"],
        "profile_version": row["profile_version"],
        "state": row["state"],
        "row_count": row["row_count"],
        "sha256": row["sha256"],
        "duplicate": True,
        "report": _report_payload(_latest_report(conn, row["dataset_id"])) or {},
    }


@router.post("", status_code=201)
def upload_dataset(
    response: Response,
    file: UploadFile = File(...),
    name: str = Form(""),
    profile_id: str = Form(""),
    profile_version: str = Form(""),
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict:
    pid = (profile_id or "").strip()
    raw_version = str(profile_version or "").strip()
    if not pid or not raw_version:
        raise ApiError(
            "TL-4001",
            "profile_id 与 profile_version 必填（不得默认取当前 ACTIVE）",
            {"profile_id": pid, "profile_version": raw_version},
        )
    try:
        version = int(raw_version)
    except ValueError:
        raise ApiError("TL-4001", "profile_version 必须是十进制整数", {"profile_version": raw_version}) from None
    # FR-14 前置要求「确认前已有按该版本质检并获批的数据集」，因此 DRAFT 版本必须允许上传；
    # DISABLED 版本不再接受新数据（01 FR-14）。
    assert_uploadable(conn, pid, version)

    raw = read_limited(file.file)
    parsed = parse_jsonl(raw, file.filename or "upload.jsonl")
    sha = sha256_bytes(raw)

    existing = conn.execute(
        "SELECT * FROM dataset WHERE sha256 = ? AND profile_id = ? AND profile_version = ?",
        (sha, pid, version),
    ).fetchone()
    if existing is not None:
        response.status_code = 200
        return _duplicate_payload(conn, existing)

    path = save_raw(raw, sha)
    dataset_id = "ds_" + uuid.uuid4().hex[:12]
    try:
        conn.execute(
            "INSERT INTO dataset (dataset_id, profile_id, profile_version, name, path, sha256, row_count,"
            " state, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (
                dataset_id,
                pid,
                version,
                name or (file.filename or "dataset"),
                relative_to_data(path),
                sha,
                len(parsed.rows),
                "VALIDATING",
                _now(),
            ),
        )
        # 写锁内复核：读取定义期间的停用必须在这里拦住，不能留下引用 DISABLED 版本的数据集
        guard = conn.execute(
            "SELECT status FROM profile WHERE profile_id = ? AND version = ?", (pid, version)
        ).fetchone()
        if guard is None or guard["status"] == "DISABLED":
            conn.rollback()
            raise ApiError(
                "TL-4093",
                "profile 版本在上传期间被停用",
                {"profile_id": pid, "version": version, "status": guard["status"] if guard else "MISSING"},
            )
        conn.commit()
    except sqlite3.IntegrityError:
        conn.rollback()
        winner = conn.execute(
            "SELECT * FROM dataset WHERE sha256 = ? AND profile_id = ? AND profile_version = ?",
            (sha, pid, version),
        ).fetchone()
        if winner is None:
            raise ApiError(
                "TL-4001",
                "同一文件已绑定其它 profile 版本，旧库需按 07 §6 重建后才能跨版本绑定",
                {"sha256": sha, "profile_id": pid, "profile_version": version},
            ) from None
        response.status_code = 200
        return _duplicate_payload(conn, winner)

    row = _run_audit(conn, _dataset_row(conn, dataset_id))
    report = _report_payload(_latest_report(conn, dataset_id)) or {}
    return {
        "dataset_id": row["dataset_id"],
        "profile_id": row["profile_id"],
        "profile_version": row["profile_version"],
        "state": row["state"],
        "row_count": row["row_count"],
        "sha256": row["sha256"],
        "duplicate": False,
        "report": report,
    }


@router.get("")
def list_datasets(conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    rows = conn.execute("SELECT * FROM dataset ORDER BY created_at DESC").fetchall()
    return {
        "items": [
            {
                "dataset_id": r["dataset_id"],
                "profile_id": r["profile_id"],
                "profile_version": r["profile_version"],
                "name": r["name"],
                "state": r["state"],
                "row_count": r["row_count"],
                "created_at": r["created_at"],
            }
            for r in rows
        ]
    }


@router.get("/{dataset_id}")
def get_dataset(dataset_id: str, conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    row = _dataset_row(conn, dataset_id)
    return {
        "dataset_id": row["dataset_id"],
        "profile_id": row["profile_id"],
        "profile_version": row["profile_version"],
        "name": row["name"],
        "state": row["state"],
        "row_count": row["row_count"],
        "sha256": row["sha256"],
        "path": row["path"],
        "approved_at": row["approved_at"],
        "created_at": row["created_at"],
        "report": _report_payload(_latest_report(conn, dataset_id)),
    }


@router.get("/{dataset_id}/report")
def get_report(dataset_id: str, conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    _dataset_row(conn, dataset_id)
    report = _report_payload(_latest_report(conn, dataset_id))
    if report is None:
        raise ApiError("TL-4041", "质检报告不存在", {"dataset_id": dataset_id})
    return report


@router.post("/{dataset_id}/audit")
def reaudit(dataset_id: str, conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    row = _dataset_row(conn, dataset_id)
    if row["state"] == "APPROVED":
        raise ApiError("TL-4091", "已批准的数据集不允许重新质检", {"current_state": row["state"]})
    row = _run_audit(conn, row, expected_state=row["state"])
    return {
        "dataset_id": row["dataset_id"],
        "state": row["state"],
        "report": _report_payload(_latest_report(conn, dataset_id)),
    }


def _flag(payload: dict, name: str) -> bool:
    """审批开关必须是 JSON 布尔：字符串 "false" 不能被当成 true（06 §3.4）。"""
    value = payload.get(name, False)
    if not isinstance(value, bool):
        raise ApiError("TL-4001", f"{name} 必须是布尔", {name: value})
    return value


@router.post("/{dataset_id}/approve")
def approve(
    dataset_id: str,
    payload: dict,
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict:
    approved = _flag(payload, "approved")
    confirmed = _flag(payload, "confirmed")

    row = _dataset_row(conn, dataset_id)
    if row["state"] != "AWAITING_APPROVAL":
        raise ApiError(
            "TL-4091",
            "只有待审批状态可以审批",
            {"current_state": row["state"], "allowed": ["AWAITING_APPROVAL"]},
        )

    report = _latest_report(conn, dataset_id)
    if report is None:
        # 缺报告时不能按"零硬错误"放行（Codex P2）：没有证据的批准等于跳过门禁
        raise ApiError(
            "TL-4091",
            "该数据集还没有质检报告，不能审批",
            {"dataset_id": dataset_id, "reason": "NO_REPORT"},
        )
    hard_errors = json.loads(report["hard_errors_json"]) if report else []
    warnings = json.loads(report["warnings_json"]) if report else []

    if not approved:
        cur = conn.execute(
            "UPDATE dataset SET state = 'REJECTED' WHERE dataset_id = ? AND state = 'AWAITING_APPROVAL'",
            (dataset_id,),
        )
        if cur.rowcount != 1:
            conn.rollback()
            raise ApiError("TL-4091", "并发审批冲突，请刷新后重试", {"dataset_id": dataset_id})
        conn.commit()
        return {"dataset_id": dataset_id, "state": "REJECTED"}

    if hard_errors:
        raise ApiError(
            "TL-4091",
            "存在硬错误，不允许批准",
            {"current_state": row["state"], "hard_errors": len(hard_errors)},
        )
    if warnings and not confirmed:
        raise ApiError(
            "TL-4001",
            "存在软风险，需 confirmed=true 二次确认",
            {"soft_risks": [w.get("code") for w in warnings]},
        )

    approved_at = _now()
    # 条件 UPDATE 才算成功（05 §1.4）：读到的状态可能已被并发改掉
    cur = conn.execute(
        "UPDATE dataset SET state = 'APPROVED', approved_at = ?"
        " WHERE dataset_id = ? AND state = 'AWAITING_APPROVAL'",
        (approved_at, dataset_id),
    )
    if cur.rowcount != 1:
        conn.rollback()
        raise ApiError("TL-4091", "并发审批冲突，请刷新后重试", {"dataset_id": dataset_id})
    conn.commit()
    return {"dataset_id": dataset_id, "state": "APPROVED", "approved_at": approved_at}
