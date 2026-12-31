"""5 字段 Schema 校验与归一化（07 §1，训练/评测/预览共用）。"""

from __future__ import annotations

import re
from typing import Any

from backend.config import ISSUE_TYPES, REQUIRED_OUTPUT_FIELDS, SENTIMENTS

ORDER_ID_RE = re.compile(r"^[A-Z]{2}\d{8,12}$")


def normalize_order_id(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    candidate = value.strip().upper()
    return candidate if ORDER_ID_RE.match(candidate) else None


def normalize_category(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = "".join(value.split())
    return text[:16] or None


def validate_payload(obj: Any) -> list[str]:
    """返回错误描述列表，空列表表示通过。"""
    if not isinstance(obj, dict):
        return ["VR-03 输出不是 JSON 对象"]
    errors: list[str] = []
    missing = [f for f in REQUIRED_OUTPUT_FIELDS if f not in obj]
    if missing:
        errors.append(f"VR-03 缺字段 {','.join(missing)}")
    if "issue_type" in obj and obj["issue_type"] not in ISSUE_TYPES:
        errors.append("VR-04 issue_type 枚举非法")
    if "sentiment" in obj and obj["sentiment"] not in SENTIMENTS:
        errors.append("VR-05 sentiment 枚举非法")
    if "refund_request" in obj and not isinstance(obj["refund_request"], bool):
        errors.append("VR-03 refund_request 必须是布尔")
    if "order_id" in obj and obj["order_id"] is not None:
        if not isinstance(obj["order_id"], str) or not ORDER_ID_RE.match(obj["order_id"].strip().upper()):
            errors.append("VR-03 order_id 不符合 ^[A-Z]{2}\\d{8,12}$")
    if "product_category" in obj and obj["product_category"] is not None:
        if not isinstance(obj["product_category"], str) or len(obj["product_category"]) > 16:
            errors.append("VR-03 product_category 非法")
    return errors
