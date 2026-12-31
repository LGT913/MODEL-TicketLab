"""脱敏（VR-10，08 §3）：手机号 / 身份证 / 地址 / 联系人。"""

from __future__ import annotations

import re
from typing import Any

PATTERNS: dict[str, re.Pattern[str]] = {
    "phone": re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"),
    "id_card": re.compile(r"(?<![0-9A-Za-z])\d{17}[\dXx](?![0-9A-Za-z])"),
    "address": re.compile(r"[\u4e00-\u9fa5]{2,10}(?:路|街|大道|道|巷)\d{1,4}号"),
    "name": re.compile(r"(?:联系人|收货人|客户)\s*[:：]\s*[\u4e00-\u9fa5]{2,4}(?=[，,。；;、\s]|$)"),
}

PLACEHOLDERS = {
    "phone": "<PHONE>",
    "id_card": "<ID>",
    "address": "<ADDR>",
    "name": "<NAME>",
}


def mask_text(text: str) -> tuple[str, dict[str, int]]:
    counts: dict[str, int] = {}
    masked = text
    for key, pattern in PATTERNS.items():
        masked, hit = pattern.subn(PLACEHOLDERS[key], masked)
        if hit:
            counts[key] = hit
    return masked, counts


def mask_any(value: Any) -> tuple[Any, dict[str, int]]:
    """递归脱敏字符串；非字符串原样返回。"""
    if isinstance(value, str):
        return mask_text(value)
    if isinstance(value, dict):
        total: dict[str, int] = {}
        out: dict[str, Any] = {}
        for key, item in value.items():
            out[key], hit = mask_any(item)
            for k, v in hit.items():
                total[k] = total.get(k, 0) + v
        return out, total
    if isinstance(value, list):
        total = {}
        items = []
        for item in value:
            new_item, hit = mask_any(item)
            items.append(new_item)
            for k, v in hit.items():
                total[k] = total.get(k, 0) + v
        return items, total
    return value, {}
