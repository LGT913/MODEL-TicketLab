"""评测读取接口（06 §3.10、§3.11）：汇总与逐题结果，供 P5 报告页使用。"""

from __future__ import annotations

import json
import sqlite3

from fastapi import APIRouter, Depends

from backend.db import get_conn
from backend.errors import ApiError
from evals.metrics import MISMATCH_TAGS

router = APIRouter(tags=["evals"])

ERROR_TAGS = MISMATCH_TAGS


def _load(conn: sqlite3.Connection, eval_run_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM eval_run WHERE eval_run_id = ?", (eval_run_id,)).fetchone()
    if row is None:
        raise ApiError("TL-4041", "评测记录不存在", {"eval_run_id": eval_run_id})
    return row


def _summary(row: sqlite3.Row) -> dict:
    return {
        "eval_run_id": row["eval_run_id"],
        "job_id": row["job_id"],
        "split": row["split"],
        "n_samples": row["n_samples"],
        "independent_groups": row["independent_groups"],
        "metrics": {
            "schema_pass_rate_a": row["schema_pass_rate_a"],
            "schema_pass_rate_b": row["schema_pass_rate_b"],
            "em_a": row["em_a"],
            "em_b": row["em_b"],
            "em_delta": row["em_delta"],
            "ci_low": row["ci_low"],
            "ci_high": row["ci_high"],
            "mcnemar_p": row["mcnemar_p"],
            "macro_f1_a": row["macro_f1_a"],
            "macro_f1_b": row["macro_f1_b"],
        },
        "conclusion": row["conclusion"],
        "conclusion_reason": row["conclusion_reason"],
        "error_counts": json.loads(row["error_counts_json"] or "{}"),
        "test_frozen_sha256": row["test_frozen_sha256"],
        "baseline_model": row["baseline_model"],
        "candidate_model": row["candidate_model"],
        "exp_id": row["exp_id"],
        "backend": row["backend"],
        "formal": bool(row["formal"]),
        "invalidated": bool(row["invalidated"]),
        "created_at": row["created_at"],
    }


@router.get("/evals")
def list_evals(
    limit: int = 20,
    include_replay: bool = False,
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict:
    if limit < 1 or limit > 100:
        raise ApiError("TL-4001", "limit 取值范围 1~100", {"limit": limit})
    # 正式结果列表默认排除回放自检：replay 只证链路，不得与正式结论并列（12 §5.3）
    where = "" if include_replay else " WHERE formal = 1 AND invalidated = 0"
    rows = conn.execute(
        "SELECT eval_run_id, exp_id, split, n_samples, em_delta, conclusion, backend, formal, created_at"
        f" FROM eval_run{where} ORDER BY created_at DESC, rowid DESC LIMIT ?",
        (limit,),
    ).fetchall()
    items = [dict(row) for row in rows]
    for item in items:
        item["formal"] = bool(item["formal"])
    return {"items": items}


@router.get("/evals/{eval_run_id}")
def get_eval(eval_run_id: str, conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return _summary(_load(conn, eval_run_id))


@router.get("/evals/{eval_run_id}/items")
def list_items(
    eval_run_id: str,
    only_mismatch: bool = False,
    error_tag: str = "",
    page: int = 1,
    page_size: int = 20,
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict:
    _load(conn, eval_run_id)
    if error_tag and error_tag not in ERROR_TAGS:
        raise ApiError("TL-4001", "error_tag 取值非法", {"allowed": list(ERROR_TAGS)})
    if page < 1 or page_size < 1 or page_size > 100:
        raise ApiError("TL-4001", "分页参数越界", {"page": page, "page_size": page_size})

    rows = conn.execute(
        "SELECT * FROM eval_item WHERE eval_run_id = ? ORDER BY item_id", (eval_run_id,)
    ).fetchall()

    # 四类错误按「失败侧」归类：差异题中不正确的那一路带哪个标签，就计入哪一类
    mismatch_by_tag = {tag: 0 for tag in ERROR_TAGS}
    mismatches = []
    for row in rows:
        if row["correct_a"] == row["correct_b"]:
            continue
        mismatches.append(row)
        failed_tag = row["error_tag_a"] if row["correct_a"] == 0 else row["error_tag_b"]
        if failed_tag in mismatch_by_tag:
            mismatch_by_tag[failed_tag] += 1

    selected = mismatches if only_mismatch else rows
    if error_tag:
        selected = [
            row
            for row in selected
            if row["error_tag_a"] == error_tag or row["error_tag_b"] == error_tag
        ]
        if only_mismatch:
            selected = [
                row
                for row in selected
                if (row["error_tag_a"] if row["correct_a"] == 0 else row["error_tag_b"]) == error_tag
            ]

    start = (page - 1) * page_size
    items = [
        {
            "sample_id": row["sample_id"],
            "input": row["input_text"],
            "gold": json.loads(row["gold_json"]),
            "pred_a": json.loads(row["pred_a_json"]) if row["pred_a_json"] else None,
            "pred_b": json.loads(row["pred_b_json"]) if row["pred_b_json"] else None,
            "correct_a": bool(row["correct_a"]),
            "correct_b": bool(row["correct_b"]),
            "error_tag_a": row["error_tag_a"],
            "error_tag_b": row["error_tag_b"],
            "latency_a_ms": row["latency_a_ms"],
            "latency_b_ms": row["latency_b_ms"],
        }
        for row in selected[start : start + page_size]
    ]
    return {
        "items": items,
        "total": len(selected),
        "page": page,
        "page_size": page_size,
        "mismatch_count": len(mismatches),
        "mismatch_by_tag": mismatch_by_tag,
    }
