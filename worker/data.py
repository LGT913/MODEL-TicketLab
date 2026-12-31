"""质检器：VR-01 ~ VR-10（05 §2.3）。

用法：
    python -m worker.data audit --input data/raw/<sha>.jsonl --out report.json
    python -m worker.data mask  --input data/raw/<sha>.jsonl --out data/teacher/clean.jsonl
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

if __package__ in (None, ""):  # 允许直接 python worker/data.py
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend.config import (  # noqa: E402
    CUTOFF_LEN,
    DUP_RATE_SOFT_LIMIT,
    ERROR_SAMPLE_LIMIT,
    LEAK_SAMPLE_LIMIT,
    NEAR_DUP_THRESHOLD,
    SPLITS_DIR,
    TRUNCATE_HARD_RATIO,
)
from backend.profiles import (  # noqa: E402
    default_definition,
    definition_field_names,
    schema_validate,
    token_len,
)
from worker.security import mask_any  # noqa: E402

NEAR_DUP_WINDOW = 200
MAX_COMPARISONS = 200_000
LEAK_CANDIDATE_CAP = 200


@dataclass
class AuditResult:
    dup_rate: float = 0.0
    len_p50: int = 0
    len_p95: int = 0
    truncate_ratio: float = 0.0
    schema_error_count: int = 0
    leak_count: int = 0
    hard_errors: list[dict] = field(default_factory=list)
    warnings: list[dict] = field(default_factory=list)
    error_samples: list[dict] = field(default_factory=list)
    field_dist: dict[str, dict[str, int]] = field(default_factory=dict)

    @property
    def hard_error_count(self) -> int:
        return len(self.hard_errors)

    def to_report(self) -> dict:
        return {**asdict(self), "hard_error_count": self.hard_error_count}


def shingles(text: str, size: int = 3) -> set[str]:
    compact = "".join(text.split())
    if len(compact) <= size:
        return {compact} if compact else set()
    return {compact[i : i + size] for i in range(len(compact) - size + 1)}


def jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    union = len(a | b)
    return len(a & b) / union if union else 0.0


def _percentile(values: list[int], ratio: float) -> int:
    if not values:
        return 0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round(ratio * (len(ordered) - 1)))))
    return ordered[index]


def load_frozen_inputs(splits_dir: Path | None = None) -> list[str]:
    target = (splits_dir or SPLITS_DIR) / "test_frozen.jsonl"
    if not target.exists():
        return []
    texts: list[str] = []
    for line in target.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            value = json.loads(line).get("input", "")
        except json.JSONDecodeError:
            continue
        if isinstance(value, str) and value:
            texts.append(value)
    return texts


def _near_dup_pairs(texts: list[str], threshold: float) -> list[tuple[int, int]]:
    """长度窗口 + 3-gram Jaccard；比较次数设上限，保证 5000 行仍可用。"""
    sets = [shingles(t) for t in texts]
    order = sorted(range(len(texts)), key=lambda i: len(texts[i]))
    pairs: list[tuple[int, int]] = []
    comparisons = 0
    for pos, i in enumerate(order):
        for j in order[max(0, pos - NEAR_DUP_WINDOW) : pos]:
            short_len = min(len(texts[i]), len(texts[j]))
            long_len = max(len(texts[i]), len(texts[j]))
            if short_len == 0 or long_len > short_len * 1.6:
                continue
            comparisons += 1
            if comparisons > MAX_COMPARISONS:
                return pairs
            if jaccard(sets[i], sets[j]) >= threshold:
                pairs.append((min(i, j), max(i, j)))
    return pairs


def find_leak_indices(inputs: list[str], frozen_inputs: list[str], threshold: float) -> list[int]:
    """用 3-gram 倒排索引把泄漏检测从 O(n×m) 降到 O(n×候选)。"""
    if not frozen_inputs or not inputs:
        return []
    frozen_sets = [shingles(t) for t in frozen_inputs]
    index: dict[str, list[int]] = {}
    for idx, shingle_set in enumerate(frozen_sets):
        for shingle in shingle_set:
            index.setdefault(shingle, []).append(idx)
    frozen_exact = set(frozen_inputs)

    hits: list[int] = []
    for i, text in enumerate(inputs):
        if text in frozen_exact:
            hits.append(i)
            continue
        own = shingles(text)
        candidates: set[int] = set()
        for shingle in own:
            bucket = index.get(shingle)
            if bucket:
                candidates.update(bucket)
                if len(candidates) >= LEAK_CANDIDATE_CAP:
                    break
        if any(jaccard(own, frozen_sets[j]) >= threshold for j in candidates):
            hits.append(i)
    return hits


def audit_rows(
    rows: list[dict],
    line_errors: list[dict] | None = None,
    cutoff_len: int = CUTOFF_LEN,
    frozen_inputs: list[str] | None = None,
    definition: dict | None = None,
) -> AuditResult:
    """分母口径：dup_rate / truncate_ratio 以「通过 VR-02 的有效行」为分母，
    schema_error_count 以「全部解析行」为分母，二者不混用。

    字段集合与约束一律取自 `definition`（profile 声明），未传时用内置示例 profile。
    """
    result = AuditResult()
    line_errors = line_errors or []
    frozen_inputs = frozen_inputs or []
    definition = definition or default_definition()
    field_names = definition_field_names(definition)
    field_dist: dict[str, dict[str, int]] = {name: {} for name in field_names}

    for err in line_errors:
        result.schema_error_count += 1
        result.hard_errors.append(
            {"line": err.get("line"), "code": err.get("code", "VR-01"), "reason": err.get("reason", "")}
        )

    lengths: list[int] = []
    inputs: list[str] = []
    input_lines: list[int] = []
    seen: set[str] = set()
    mask_counts: dict[str, int] = {}
    truncated = 0

    for row in rows:
        line = row.get("_line")
        missing = [f for f in ("instruction", "input", "output") if not isinstance(row.get(f), str) or not row.get(f, "").strip()]
        if missing:
            result.schema_error_count += 1
            result.hard_errors.append({"line": line, "code": "VR-02", "reason": f"{','.join(missing)} 缺失或为空"})
            continue

        text = row["input"]
        inputs.append(text)
        input_lines.append(line)
        length = token_len(text)
        lengths.append(length)
        if length > cutoff_len:
            truncated += 1
        seen.add(text)

        try:
            payload = json.loads(row["output"])
        except json.JSONDecodeError:
            result.schema_error_count += 1
            result.hard_errors.append({"line": line, "code": "VR-03", "reason": "output 不是合法 JSON"})
            continue
        if isinstance(payload, dict):
            for name in field_names:
                if name not in payload:
                    continue
                raw_value = payload[name]
                key = raw_value if isinstance(raw_value, str) else json.dumps(raw_value, ensure_ascii=False)
                field_dist[name][key] = field_dist[name].get(key, 0) + 1
        for problem in schema_validate(payload, definition):
            result.schema_error_count += 1
            result.hard_errors.append({"line": line, "code": problem.split()[0], "reason": problem})

        _, hit = mask_any(text)
        for key, value in hit.items():
            mask_counts[key] = mask_counts.get(key, 0) + value

    valid = len(inputs)
    result.dup_rate = round(1 - len(seen) / valid, 4) if valid else 0.0
    result.len_p50 = _percentile(lengths, 0.5)
    result.len_p95 = _percentile(lengths, 0.95)
    result.truncate_ratio = round(truncated / valid, 4) if valid else 0.0

    if result.truncate_ratio > TRUNCATE_HARD_RATIO:
        result.hard_errors.append(
            {"code": "VR-06", "reason": f"截断率 {result.truncate_ratio:.0%} 超过 20%，建议调大 cutoff_len 或裁剪样本"}
        )

    leak_indices = find_leak_indices(inputs, frozen_inputs, NEAR_DUP_THRESHOLD)
    result.leak_count = len(leak_indices)
    for i in leak_indices[:LEAK_SAMPLE_LIMIT]:
        result.hard_errors.append({"line": input_lines[i], "code": "VR-09", "reason": "与冻结测试集近重复"})
    if result.leak_count:
        result.hard_errors.append({"code": "VR-09", "reason": f"共 {result.leak_count} 条与冻结测试集近重复"})

    if result.dup_rate > DUP_RATE_SOFT_LIMIT:
        result.warnings.append(
            {"code": "VR-07", "reason": f"完全重复率 {result.dup_rate:.1%} 超过 {DUP_RATE_SOFT_LIMIT:.0%}，去重后仅保留首条"}
        )
    if mask_counts:
        result.warnings.append(
            {"code": "VR-10", "reason": "检测到个人信息，训练与评测将使用脱敏文本", "mask_counts": mask_counts}
        )
    if inputs:
        pairs = _near_dup_pairs(inputs, NEAR_DUP_THRESHOLD)
        if pairs:
            result.warnings.append(
                {
                    "code": "VR-08",
                    "reason": f"{len(pairs)} 组近重复，切分时同组不得跨集",
                    "pairs": [[input_lines[i], input_lines[j]] for i, j in pairs[:20]],
                }
            )

    result.field_dist = field_dist
    result.error_samples = result.hard_errors[:ERROR_SAMPLE_LIMIT]
    return result


def audit_file(
    path: Path,
    splits_dir: Path | None = None,
    cutoff_len: int = CUTOFF_LEN,
    definition: dict | None = None,
) -> AuditResult:
    from backend.ingest import parse_jsonl

    raw = Path(path).read_bytes()
    parsed = parse_jsonl(raw, str(path))
    return audit_rows(parsed.rows, parsed.line_errors, cutoff_len, load_frozen_inputs(splits_dir), definition)


def _main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="worker.data")
    sub = parser.add_subparsers(dest="cmd", required=True)

    audit = sub.add_parser("audit", help="质检一个 JSONL 数据集")
    audit.add_argument("--input", required=True)
    audit.add_argument("--out", default="")
    audit.add_argument("--cutoff-len", type=int, default=CUTOFF_LEN)
    audit.add_argument("--splits-dir", default=str(SPLITS_DIR))
    audit.add_argument("--profile", default="", help="profile YAML 路径；缺省用内置示例 profile")

    mask = sub.add_parser("mask", help="输出脱敏后的 JSONL")
    mask.add_argument("--input", required=True)
    mask.add_argument("--out", required=True)

    split = sub.add_parser("split", help="按组切分 train/val/test（07 §4.1）")
    split.add_argument("--input", required=True)
    split.add_argument("--out", default=str(SPLITS_DIR))
    split.add_argument("--seed", type=int, default=42)

    freeze = sub.add_parser("freeze", help="冻结测试集（FZ-01~FZ-06）")
    freeze.add_argument("--split", required=True)
    freeze.add_argument("--out", required=True)
    freeze.add_argument("--force", action="store_true", help="二次冻结，记 CHANGELOG")

    leak = sub.add_parser("leak", help="检查切分泄漏（LK-01/LK-02）")
    leak.add_argument("--splits-dir", default=str(SPLITS_DIR))

    verify = sub.add_parser("verify-frozen", help="校验冻结集 FZ-01/02/03/06")
    verify.add_argument("--frozen", required=True)
    verify.add_argument("--meta", default="")

    args = parser.parse_args(argv)
    if args.cmd == "audit":
        from backend.errors import ApiError
        from backend.profiles import load_definition_file

        try:
            definition = load_definition_file(args.profile) if args.profile else None
            result = audit_file(Path(args.input), Path(args.splits_dir), args.cutoff_len, definition)
        except ApiError as exc:
            print(json.dumps({"code": exc.code, "message": exc.message, "detail": exc.detail}, ensure_ascii=False), file=sys.stderr)
            return 2
        payload = json.dumps(result.to_report(), ensure_ascii=False, indent=2)
        if args.out:
            Path(args.out).write_text(payload, encoding="utf-8")
        print(payload)
        return 1 if result.hard_errors else 0

    if args.cmd == "mask":
        from backend.ingest import parse_jsonl

        parsed = parse_jsonl(Path(args.input).read_bytes(), args.input)
        out_lines = []
        for row in parsed.rows:
            masked, _ = mask_any(row)
            masked.pop("_line", None)
            out_lines.append(json.dumps(masked, ensure_ascii=False))
        Path(args.out).write_text("\n".join(out_lines) + "\n", encoding="utf-8")
        print(f"masked {len(out_lines)} rows -> {args.out}")
        return 0

    if args.cmd in ("split", "freeze", "leak", "verify-frozen"):
        from backend.errors import ApiError
        from worker.split import freeze_split, split_file, verify_frozen, verify_split_dir

        try:
            if args.cmd == "split":
                payload = split_file(Path(args.input), Path(args.out), args.seed)
            elif args.cmd == "freeze":
                payload = freeze_split(Path(args.split), Path(args.out), args.force)
            elif args.cmd == "leak":
                payload = verify_split_dir(Path(args.splits_dir))
            else:
                problems = verify_frozen(Path(args.frozen), Path(args.meta) if args.meta else None)
                payload = {"ok": not problems, "problems": problems}
        except ApiError as exc:
            print(json.dumps({"code": exc.code, "message": exc.message, "detail": exc.detail}, ensure_ascii=False), file=sys.stderr)
            return 2
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        if args.cmd in ("leak", "verify-frozen"):
            return 0 if payload["ok"] else 1
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
