"""profile 管理接口（06 §3.14）：列表 / 生成草案 / 确认启用 / 停用。

草案生成不接外部 LLM：用确定性的规则草案（description → 枚举候选 + 文本槽位），
好处是可离线演示、可回归；接入真实 Agent 时只需替换 `_derive_definition`，接口契约不变。
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from datetime import datetime, timezone

from fastapi import APIRouter, Depends

from backend.db import get_conn
from backend.errors import ApiError
from backend.profiles import (
    PROFILE_STATUSES,
    canonical_json,
    definition_of,
    definition_sha256,
    validate_definition,
)

router = APIRouter(prefix="/profiles", tags=["profiles"])

IN_FLIGHT_STATES = ("QUEUED", "TRAINING", "EVALUATING", "CANCEL_REQUESTED")
DESCRIPTION_MAX = 500
REASON_MAX = 200
ENUM_SPLIT_RE = re.compile(r"[/|、，,；;]|并且|并")
PREFIX_RE = re.compile(r"^.*?(?:分成|分为|划分为|归类为|标记为)")
NON_LABEL_RE = re.compile(r"抽出|提取|字段|信息|标注")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _begin_write(conn: sqlite3.Connection) -> None:
    """显式拿写锁：状态检查与跨表写入必须落在同一事务里（Codex C-01）。"""
    conn.execute("BEGIN IMMEDIATE")


def _text_field(payload: dict, name: str, limit: int, required: bool = True) -> str:
    """JSON 字段必须是字符串：`null`/数字不得被 `str()` 悄悄转成 "None"/"123"."""
    raw = payload.get(name)
    if raw is None and not required:
        return ""
    if not isinstance(raw, str):
        raise ApiError("TL-4001", f"{name} 必须是字符串", {name: raw})
    value = raw.strip()
    if not value or len(value) > limit:
        raise ApiError("TL-4001", f"{name} 必填且不超过 {limit} 字符", {"length": len(value)})
    return value


def _latest(conn: sqlite3.Connection, profile_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM profile WHERE profile_id = ? ORDER BY version DESC LIMIT 1", (profile_id,)
    ).fetchone()
    if row is None:
        raise ApiError("TL-4001", "profile 不存在", {"profile_id": profile_id})
    return row


def _version_of(conn: sqlite3.Connection, profile_id: str, version: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM profile WHERE profile_id = ? AND version = ?", (profile_id, version)
    ).fetchone()
    if row is None:
        raise ApiError("TL-4001", "profile 版本不存在", {"profile_id": profile_id, "version": version})
    return row


def _public_definition(definition: dict) -> dict:
    """对外的定义视图（06 §3.14.2）：只暴露方向本体，不重复回带标识列。"""
    return {
        "output": definition.get("output", {}),
        "mask": definition.get("mask", []),
        "prompt": definition.get("prompt", {}),
        "default_recipe_id": definition.get("default_recipe_id", ""),
    }


def _candidate_values(description: str) -> list[str]:
    values: list[str] = []
    for chunk in ENUM_SPLIT_RE.split(description):
        token = PREFIX_RE.sub("", chunk).strip().strip("。的\"'（）()")
        if not token or len(token) > 16 or NON_LABEL_RE.search(token):
            continue
        if token not in values:
            values.append(token)
    return values[:32]


def _derive_definition(
    description: str, profile_id: str, version: int, base: dict | None, candidates: list[str]
) -> dict:
    if base is not None:
        output = json.loads(json.dumps(base.get("output", {}), ensure_ascii=False))
        mask = json.loads(json.dumps(base.get("mask", []), ensure_ascii=False))
        prompt = json.loads(json.dumps(base.get("prompt", {}), ensure_ascii=False))
        recipe = base.get("default_recipe_id", "rc_base_qv")
    else:
        output = {
            "extra_fields": "reject",
            "fields": [
                {
                    "name": "label",
                    "type": "enum",
                    "values": candidates or ["其他"],
                    "required": True,
                    "nullable": False,
                },
                {"name": "keyword", "type": "string", "max_length": 16, "required": False, "nullable": True},
            ],
        }
        mask = [{"field": "keyword", "rule": "trim"}]
        prompt = {
            "system": f"你是信息抽取助手。任务：{description[:200]}。只输出严格 JSON，不要解释。",
            "template_version": "v1",
            "max_new_tokens": 256,
        }
        recipe = "rc_base_qv"
    return {
        "profile_id": profile_id,
        "version": version,
        "example": False,
        "source": "agent",
        "output": output,
        "mask": mask,
        "prompt": prompt,
        "default_recipe_id": recipe,
    }


@router.get("")
def list_profiles(
    status: str = "ACTIVE",
    include_example: bool = True,
    page: int = 1,
    page_size: int = 100,
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict:
    if status not in PROFILE_STATUSES:
        raise ApiError("TL-4001", "status 取值非法", {"status": status, "allowed": list(PROFILE_STATUSES)})
    if page < 1:
        raise ApiError("TL-4001", "page 从 1 开始", {"page": page})
    if page_size < 1 or page_size > 200:
        raise ApiError("TL-4001", "page_size 取值范围 1~200", {"page_size": page_size})
    where = "WHERE status = ?"
    params: tuple = (status,)
    if not include_example:
        where += " AND example = 0"
    total = conn.execute(f"SELECT COUNT(*) AS c FROM profile {where}", params).fetchone()["c"]
    rows = conn.execute(
        f"SELECT * FROM profile {where} ORDER BY profile_id, version DESC LIMIT ? OFFSET ?",
        (*params, page_size, (page - 1) * page_size),
    ).fetchall()
    items = []
    for row in rows:
        definition = definition_of(row)
        fields = definition.get("output", {}).get("fields", [])
        items.append(
            {
                "profile_id": row["profile_id"],
                "version": row["version"],
                "status": row["status"],
                "example": bool(row["example"]),
                "source": row["source"],
                "field_count": len(fields),
                "definition_sha256": row["definition_sha256"],
                "created_at": row["created_at"],
                "activated_at": row["activated_at"],
                "fields": fields,
            }
        )
    return {"items": items, "total": total, "page": page, "page_size": page_size}


@router.post("/draft", status_code=201)
def create_draft(payload: dict, conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    description = _text_field(payload, "description", DESCRIPTION_MAX)
    base_id = _text_field(payload, "base_profile_id", 64, required=False)
    base = definition_of(_latest(conn, base_id)) if base_id else None
    candidates = _candidate_values(description) if base is None else []

    profile_id = "draft_" + hashlib.sha256(description.encode("utf-8")).hexdigest()[:8]
    definition: dict = {}
    version = 0
    for _ in range(3):
        version = (
            conn.execute(
                "SELECT COALESCE(MAX(version), 0) AS v FROM profile WHERE profile_id = ?", (profile_id,)
            ).fetchone()["v"]
            + 1
        )
        definition = _derive_definition(description, profile_id, version, base, candidates)
        try:
            conn.execute(
                "INSERT INTO profile (profile_id, version, status, definition_json, definition_sha256,"
                " example, source, created_at, activated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    profile_id,
                    version,
                    "PROFILE_DRAFT",
                    json.dumps(definition, ensure_ascii=False),
                    definition_sha256(definition),
                    0,
                    "agent",
                    _now(),
                    None,
                ),
            )
            conn.commit()
            break
        except sqlite3.IntegrityError:
            # 并发同一描述：重新取 MAX(version) 再试，避免把主键冲突冒成 5xx
            conn.rollback()
    else:
        raise ApiError("TL-4091", "并发生成草案冲突，请重试", {"profile_id": profile_id})

    errors = validate_definition(definition)
    if base is None and not candidates:
        errors = [
            {
                "field": "description",
                "code": "DRAFT_UNSUPPORTED",
                "reason": "未识别出可判分的类别候选，请在描述中用 / 或 、 分隔类别（如 退款/物流/质量）",
            }
        ] + errors
    return {
        "profile_id": profile_id,
        "version": version,
        "status": "PROFILE_DRAFT",
        "source": "agent",
        "valid": not errors,
        "description": description,
        "definition": _public_definition(definition),
        "errors": errors,
    }


@router.post("/{profile_id}/confirm")
def confirm_profile(profile_id: str, payload: dict, conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    if payload.get("confirmed") is not True:
        raise ApiError("TL-4001", "confirm 必须显式传 confirmed=true", {"confirmed": payload.get("confirmed")})
    raw_version = payload.get("version")
    target_version: int | None = None
    if raw_version is not None:
        if isinstance(raw_version, bool) or not isinstance(raw_version, (int, str)):
            raise ApiError("TL-4001", "version 必须是整数", {"version": raw_version})
        try:
            target_version = int(str(raw_version).strip())
        except ValueError:
            raise ApiError("TL-4001", "version 必须是整数", {"version": raw_version}) from None

    # 先拿写锁：确认过程要跨 profile / dataset 两张表判断，不能读一半被停用或插入抢先
    _begin_write(conn)
    row = _version_of(conn, profile_id, target_version) if target_version is not None else _latest(conn, profile_id)
    definition = json.loads(row["definition_json"])

    # 契约顺序：先判冻结哈希（内容被篡改比"字段写错"更严重），再判校验
    if definition_sha256(definition) != row["definition_sha256"]:
        conn.rollback()
        raise ApiError(
            "TL-4001",
            "草案内容与冻结哈希不一致",
            {"reason": "DEFINITION_CHANGED", "profile_id": profile_id, "version": row["version"]},
        )
    errors = validate_definition(definition)
    if errors:
        conn.rollback()
        codes = [item.get("code", "INVALID") for item in errors]
        reason = next(
            (code for code in ("PROFILE_TOO_LARGE", "PROMPT_BUDGET_EXCEEDED", "PROFILE_NOT_SCORABLE") if code in codes),
            codes[0],
        )
        raise ApiError("TL-4001", "profile 定义校验失败，不能确认", {"reason": reason, "errors": errors})

    if row["status"] == "ACTIVE":
        conn.commit()
        return {
            "profile_id": profile_id,
            "version": row["version"],
            "status": "ACTIVE",
            "activated_at": row["activated_at"],
        }
    if row["status"] == "DISABLED":
        conn.rollback()
        raise ApiError(
            "TL-4093",
            "profile 已停用，不能再确认",
            {"profile_id": profile_id, "version": row["version"], "status": row["status"]},
        )

    approved = conn.execute(
        "SELECT dataset_id FROM dataset WHERE profile_id = ? AND profile_version = ? AND state = 'APPROVED' LIMIT 1",
        (profile_id, row["version"]),
    ).fetchone()
    if approved is None:
        conn.rollback()
        raise ApiError(
            "TL-4091",
            "该版本还没有按此方向质检并获批的数据集，不能确认启用",
            {"reason": "NO_APPROVED_DATASET", "profile_id": profile_id, "version": row["version"]},
        )

    stamp = _now()
    # 原子切换（05 §1.8）：先把同 ID 的旧 ACTIVE 停用，再激活本版本；部分唯一索引兜底
    previous = conn.execute(
        "SELECT version FROM profile WHERE profile_id = ? AND status = 'ACTIVE' AND version <> ?",
        (profile_id, row["version"]),
    ).fetchone()
    if previous is not None:
        closed = conn.execute(
            "UPDATE profile SET status = 'DISABLED', disabled_at = ?, disable_reason = ?"
            " WHERE profile_id = ? AND version = ? AND status = 'ACTIVE'",
            (stamp, f"被 v{row['version']} 取代", profile_id, previous["version"]),
        )
        if closed.rowcount != 1:
            conn.rollback()
            raise ApiError(
                "TL-4091",
                "并发确认冲突：旧 ACTIVE 版本状态已变化，请刷新后重试",
                {"profile_id": profile_id, "expected_version": previous["version"]},
            )
    cur = conn.execute(
        "UPDATE profile SET status = 'ACTIVE', activated_at = ?, disabled_at = NULL, disable_reason = NULL"
        " WHERE profile_id = ? AND version = ? AND status = 'PROFILE_DRAFT'",
        (stamp, profile_id, row["version"]),
    )
    if cur.rowcount != 1:
        conn.rollback()
        raise ApiError("TL-4091", "并发确认冲突，请刷新后重试", {"profile_id": profile_id})
    conn.commit()
    return {
        "profile_id": profile_id,
        "version": row["version"],
        "status": "ACTIVE",
        "activated_at": stamp,
    }


@router.post("/{profile_id}/disable")
def disable_profile(profile_id: str, payload: dict, conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    reason = _text_field(payload, "reason", REASON_MAX)

    _begin_write(conn)
    row = conn.execute(
        "SELECT * FROM profile WHERE profile_id = ? AND status = 'ACTIVE'", (profile_id,)
    ).fetchone()
    if row is None:
        conn.rollback()
        raise ApiError(
            "TL-4093",
            "没有可停用的 ACTIVE 版本",
            {"profile_id": profile_id, "status": "NOT_ACTIVE"},
        )

    marks = ", ".join("?" for _ in IN_FLIGHT_STATES)
    inflight = [
        item["job_id"]
        for item in conn.execute(
            f"SELECT job_id FROM job WHERE profile_id = ? AND state IN ({marks}) ORDER BY created_at",
            (profile_id, *IN_FLIGHT_STATES),
        ).fetchall()
    ]
    if inflight:
        conn.rollback()
        raise ApiError(
            "TL-4091",
            "存在在途任务引用该 profile，不能停用",
            {"reason": "IN_FLIGHT_JOBS", "profile_id": profile_id, "job_ids": inflight},
        )

    stamp = _now()
    cur = conn.execute(
        "UPDATE profile SET status = 'DISABLED', disabled_at = ?, disable_reason = ?"
        " WHERE profile_id = ? AND version = ? AND status = 'ACTIVE'",
        (stamp, reason, profile_id, row["version"]),
    )
    if cur.rowcount != 1:
        conn.rollback()
        raise ApiError("TL-4091", "并发停用冲突，请刷新后重试", {"profile_id": profile_id})
    conn.commit()
    return {"profile_id": profile_id, "version": row["version"], "status": "DISABLED", "disabled_at": stamp}


# canonical_json 供测试/调试核对冻结哈希，保持与 profile 模块同一实现
__all__ = ["router", "canonical_json"]
