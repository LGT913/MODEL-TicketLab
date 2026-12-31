"""落盘与路径白名单（08 §4）。"""

from __future__ import annotations

import hashlib
from pathlib import Path

from backend.config import DATA_DIR, RAW_DIR, ensure_dirs
from backend.errors import ApiError


def sha256_bytes(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def safe_resolve(base: Path, candidate: str) -> Path:
    """把 candidate 解析到 base 之下，越界即拒绝。"""
    base_resolved = base.resolve()
    target = (base_resolved / candidate).resolve()
    try:
        target.relative_to(base_resolved)
    except ValueError:
        raise ApiError("TL-4001", "路径越界", {"path": candidate})
    return target


def save_raw(content: bytes, sha256: str) -> Path:
    ensure_dirs()
    target = safe_resolve(RAW_DIR, f"{sha256}.jsonl")
    if not target.exists():
        target.write_bytes(content)
    return target


def relative_to_data(path: Path) -> str:
    return path.resolve().relative_to(DATA_DIR.resolve()).as_posix()
