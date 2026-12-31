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
        "created_at": row["created_at"],
    }


def _run_audit(conn: sqlite3.Connection, row: sqlite3.Row) -> sqlite3.Row:
    from backend.config import DATA_DIR

    path = DATA_DIR / row["path"]
    parsed = parse_jsonl(path.read_bytes(), row["path"])
    result = audit_rows(parsed.rows, parsed.line_errors, CUTOFF_LEN, load_frozen_inputs())
    state = "REJECTED" if result.hard_errors else "AWAITING_APPROVAL"
    conn.execute(
        "INSERT INTO data_report (report_id, dataset_id, dup_rate, len_p50, len_p95, truncate_ratio,"
        " schema_error_count, leak_count, hard_errors_json, warnings_json, error_samples_json, created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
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
            _now(),
        ),
    )
    conn.execute(
        "UPDATE dataset SET state = ?, row_count = ? WHERE dataset_id = ?",
        (state, len(parsed.rows), row["dataset_id"]),
    )
    conn.commit()
    return _dataset_row(conn, row["dataset_id"])


def _duplicate_payload(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    """重复上传：复用原数据集，同时把最新质检报告一并返回，页面无需再刷新。"""
    return {
        "dataset_id": row["dataset_id"],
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
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict:
    raw = read_limited(file.file)
    parsed = parse_jsonl(raw, file.filename or "upload.jsonl")
    sha = sha256_bytes(raw)

    existing = conn.execute("SELECT * FROM dataset WHERE sha256 = ?", (sha,)).fetchone()
    if existing is not None:
        response.status_code = 200
        return _duplicate_payload(conn, existing)

    path = save_raw(raw, sha)
    dataset_id = "ds_" + uuid.uuid4().hex[:12]
    try:
        conn.execute(
            "INSERT INTO dataset (dataset_id, name, path, sha256, row_count, state, created_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (
                dataset_id,
                name or (file.filename or "dataset"),
                relative_to_data(path),
                sha,
                len(parsed.rows),
                "VALIDATING",
                _now(),
            ),
        )
        conn.commit()
    except sqlite3.IntegrityError:
        conn.rollback()
        winner = conn.execute("SELECT * FROM dataset WHERE sha256 = ?", (sha,)).fetchone()
        if winner is None:
            raise
        response.status_code = 200
        return _duplicate_payload(conn, winner)

    row = _run_audit(conn, _dataset_row(conn, dataset_id))
    report = _report_payload(_latest_report(conn, dataset_id)) or {}
    return {
        "dataset_id": row["dataset_id"],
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
    row = _run_audit(conn, row)
    return {
        "dataset_id": row["dataset_id"],
        "state": row["state"],
        "report": _report_payload(_latest_report(conn, dataset_id)),
    }


@router.post("/{dataset_id}/approve")
def approve(
    dataset_id: str,
    payload: dict,
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict:
    approved = bool(payload.get("approved", False))
    confirmed = bool(payload.get("confirmed", False))

    row = _dataset_row(conn, dataset_id)
    if row["state"] != "AWAITING_APPROVAL":
        raise ApiError(
            "TL-4091",
            "只有待审批状态可以审批",
            {"current_state": row["state"], "allowed": ["AWAITING_APPROVAL"]},
        )

    report = _latest_report(conn, dataset_id)
    hard_errors = json.loads(report["hard_errors_json"]) if report else []
    warnings = json.loads(report["warnings_json"]) if report else []

    if not approved:
        conn.execute("UPDATE dataset SET state = 'REJECTED' WHERE dataset_id = ?", (dataset_id,))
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
    conn.execute(
        "UPDATE dataset SET state = 'APPROVED', approved_at = ? WHERE dataset_id = ?",
        (approved_at, dataset_id),
    )
    conn.commit()
    return {"dataset_id": dataset_id, "state": "APPROVED", "approved_at": approved_at}
