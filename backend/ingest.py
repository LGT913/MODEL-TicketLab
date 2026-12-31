"""上传内容的结构性校验：编码、BOM、行数、逐行 JSON 对象（06 TL-4001）。"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import BinaryIO

from backend.config import MAX_ROWS, MAX_UPLOAD_BYTES
from backend.errors import ApiError


@dataclass
class ParsedUpload:
    content: bytes
    rows: list[dict] = field(default_factory=list)
    line_errors: list[dict] = field(default_factory=list)


def read_limited(stream: BinaryIO, limit: int = MAX_UPLOAD_BYTES) -> bytes:
    """分块读取，超限立即中断，避免先把整份大文件读进内存。"""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = stream.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise ApiError("TL-4001", "文件超过 50 MB", {"limit_bytes": limit})
        chunks.append(chunk)
    return b"".join(chunks)


def parse_jsonl(raw: bytes, filename: str) -> ParsedUpload:
    if not filename.lower().endswith(".jsonl"):
        raise ApiError("TL-4001", "只接受 .jsonl 文件", {"file": filename})
    if len(raw) > MAX_UPLOAD_BYTES:
        raise ApiError("TL-4001", "文件超过 50 MB", {"size_bytes": len(raw)})
    if raw.startswith(b"\xef\xbb\xbf"):
        raise ApiError("TL-4001", "文件含 UTF-8 BOM，请另存为无 BOM", {"file": filename})
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ApiError("TL-4001", "文件不是合法 UTF-8", {"file": filename, "reason": str(exc)})

    lines = [line for line in text.splitlines() if line.strip()]
    if not lines:
        raise ApiError("TL-4001", "文件为空", {"file": filename})
    if len(lines) > MAX_ROWS:
        raise ApiError("TL-4001", "行数超过 5000", {"rows": len(lines)})

    parsed = ParsedUpload(content=raw)
    for lineno, line in enumerate(lines, start=1):
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as exc:
            parsed.line_errors.append({"line": lineno, "code": "VR-01", "reason": str(exc)})
            continue
        if not isinstance(obj, dict):
            parsed.line_errors.append({"line": lineno, "code": "VR-01", "reason": "不是 JSON 对象"})
            continue
        obj["_line"] = lineno
        parsed.rows.append(obj)
    return parsed
