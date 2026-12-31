"""切分与冻结（07 §4）：按组切分、冻结清单哈希、FZ-01~FZ-06 与 LK-01/LK-02 校验。

用法（命令入口在 worker/data.py）：
    python -m worker.data split  --input data/teacher/clean.jsonl --out data/splits --seed 42
    python -m worker.data freeze --split data/splits/test.jsonl --out data/splits/test_frozen.jsonl
    python -m worker.data leak   --splits-dir data/splits
    python -m worker.data verify-frozen --frozen data/splits/test_frozen.jsonl

约束：
- 按**组**切分，不按行；组 = `source_id` 相同 + 近重复簇（相似度 ≥ 0.9）合并；
- 冻结集只含 `sample_id / input / gold` 三字段，写 `.sha256` 与 `split_meta.json`，并置只读（FZ-06）；
- 任何"剔除样本""改冻结集重跑"都不在本文提供的能力范围内，二次冻结必须显式 `--force` 并留 CHANGELOG。
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import stat
from datetime import datetime, timezone
from pathlib import Path

from backend.config import NEAR_DUP_THRESHOLD, PROJECT_ROOT, SPLITS_DIR
from backend.errors import ApiError
from backend.profiles import validate_payload
from worker.data import find_leak_indices

SPLIT_RATIOS = {"train": 0.7, "val": 0.15, "test": 0.15}
FROZEN_FIELDS = {"sample_id", "input", "gold"}
MIN_TEST_ROWS = 100
MIN_TEST_GROUPS = 50
CHANGELOG = PROJECT_ROOT / "CHANGELOG.md"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _sha256(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def sample_id_for(text: str) -> str:
    return "s_" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def group_id_for(members: list[str]) -> str:
    joined = "|".join(sorted(members))
    return "g_" + hashlib.sha256(joined.encode("utf-8")).hexdigest()[:10]


# ---------------------------------------------------------------- 读写


def read_jsonl(path: Path) -> list[dict]:
    rows: list[dict] = []
    for index, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), start=1):
        line = line.strip()
        if not line:
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ApiError("TL-4001", "JSONL 行无法解析", {"line": index, "error": str(exc)}) from None
        if not isinstance(value, dict):
            raise ApiError("TL-4001", "JSONL 行必须是对象", {"line": index})
        rows.append(value)
    return rows


def write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = "\n".join(json.dumps(row, ensure_ascii=False) for row in rows)
    path.write_text(body + ("\n" if rows else ""), encoding="utf-8")


def gold_of(row: dict) -> dict:
    """gold 允许是对象（评测集）或字符串化 JSON（训练集 output）。"""
    gold = row.get("gold")
    if isinstance(gold, dict):
        return gold
    raw = gold if isinstance(gold, str) else row.get("output")
    if not isinstance(raw, str):
        raise ApiError("TL-4001", "样本缺少 gold/output", {"sample_id": row.get("sample_id")})
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        raise ApiError("TL-4001", "gold 不是合法 JSON", {"sample_id": row.get("sample_id")}) from None
    if not isinstance(payload, dict):
        raise ApiError("TL-4001", "gold 必须是 JSON 对象", {"sample_id": row.get("sample_id")})
    return payload


def _normalize_rows(rows: list[dict]) -> tuple[list[dict], int]:
    """补齐 sample_id、去完全重复行，并校验 gold 满足 5 字段 Schema；返回 (行, 去重条数)。"""
    seen: set[str] = set()
    normalized: list[dict] = []
    duplicates = 0
    for index, row in enumerate(rows, start=1):
        text = str(row.get("input", "")).strip()
        if not text:
            raise ApiError("TL-4001", "样本 input 为空", {"line": index})
        sid = str(row.get("sample_id") or sample_id_for(text))
        if sid in seen:
            duplicates += 1
            continue
        seen.add(sid)
        gold = gold_of(row)
        problems = validate_payload(gold)
        if problems:
            raise ApiError("TL-4001", "gold 未通过 profile 字段校验", {"sample_id": sid, "problems": problems})
        item = {"sample_id": sid, "input": text, "gold": gold}
        if row.get("group_id"):
            item["group_id"] = str(row["group_id"])
        if row.get("source_id"):
            item["source_id"] = str(row["source_id"])
        normalized.append(item)
    return normalized, duplicates


# ---------------------------------------------------------------- 分组


class _UnionFind:
    def __init__(self, size: int):
        self.parent = list(range(size))

    def find(self, index: int) -> int:
        while self.parent[index] != index:
            self.parent[index] = self.parent[self.parent[index]]
            index = self.parent[index]
        return index

    def union(self, left: int, right: int) -> None:
        root_l, root_r = self.find(left), self.find(right)
        if root_l != root_r:
            self.parent[max(root_l, root_r)] = min(root_l, root_r)


def assign_groups(rows: list[dict], threshold: float = NEAR_DUP_THRESHOLD) -> list[str]:
    """组键 = `source_id` + 近重复簇；返回与 rows 等长的 group_id 列表。"""
    finder = _UnionFind(len(rows))
    by_source: dict[str, int] = {}
    for index, row in enumerate(rows):
        source = row.get("source_id")
        if not source:
            continue
        if source in by_source:
            finder.union(by_source[source], index)
        else:
            by_source[source] = index

    texts = [row["input"] for row in rows]
    for left, right in _near_dup_indices(texts, threshold):
        finder.union(left, right)

    members: dict[int, list[str]] = {}
    for index, row in enumerate(rows):
        members.setdefault(finder.find(index), []).append(row["sample_id"])
    cache = {root: group_id_for(ids) for root, ids in members.items()}
    return [cache[finder.find(index)] for index in range(len(rows))]


def _near_dup_indices(texts: list[str], threshold: float) -> list[tuple[int, int]]:
    from worker.data import _near_dup_pairs

    return _near_dup_pairs(texts, threshold)


# ---------------------------------------------------------------- 切分


def split_rows(
    rows: list[dict],
    seed: int = 42,
    ratios: dict[str, float] | None = None,
    threshold: float = NEAR_DUP_THRESHOLD,
    duplicates_removed: int = 0,
) -> tuple[dict[str, list[dict]], dict]:
    """按组切分；返回 (各 split 的行, meta)。同一 group_id 只出现在一个 split。"""
    ratios = ratios or SPLIT_RATIOS
    groups = assign_groups(rows, threshold)
    for row, gid in zip(rows, groups):
        row["group_id"] = gid

    order_by_group: dict[str, list[dict]] = {}
    for row in rows:
        order_by_group.setdefault(row["group_id"], []).append(row)

    group_ids = sorted(order_by_group)
    random.Random(seed).shuffle(group_ids)

    total = len(rows)
    targets = {name: ratio * total for name, ratio in ratios.items()}
    current = {name: 0 for name in ratios}
    buckets: dict[str, list[dict]] = {name: [] for name in ratios}
    for gid in group_ids:
        size = len(order_by_group[gid])
        # 选“缺口最大”的 split；并列按 ratios 声明顺序，保证确定性
        choice = max(ratios, key=lambda name: (targets[name] - current[name], -list(ratios).index(name)))
        buckets[choice].extend(order_by_group[gid])
        current[choice] += size

    test_groups = len({row["group_id"] for row in buckets["test"]})
    warnings: list[str] = []
    if len(buckets["test"]) < MIN_TEST_ROWS or test_groups < MIN_TEST_GROUPS:
        warnings.append(
            f"测试集仅 {len(buckets['test'])} 条 / {test_groups} 组，样本不足，结论仅供参考"
        )
    duplicates = duplicates_removed
    meta = {
        "seed": seed,
        "ratios": ratios,
        "threshold": threshold,
        "created_at": _now(),
        "duplicates_removed": duplicates,
        "files": {
            name: {
                "rows": len(items),
                "groups": len({row["group_id"] for row in items}),
            }
            for name, items in buckets.items()
        },
        "warnings": warnings,
        "frozen_manifest": None,
    }
    return buckets, meta


def split_file(input_path: Path, out_dir: Path, seed: int = 42) -> dict:
    rows, duplicates = _normalize_rows(read_jsonl(input_path))
    if len(rows) < 3:
        raise ApiError("TL-4001", "样本不足，无法切分", {"rows": len(rows)})
    buckets, meta = split_rows(rows, seed=seed, duplicates_removed=duplicates)
    out_dir.mkdir(parents=True, exist_ok=True)
    for name, items in buckets.items():
        target = out_dir / f"{name}.jsonl"
        write_jsonl(target, items)
        meta["files"][name]["file"] = target.name
        meta["files"][name]["sha256"] = _sha256(target)
    meta["groups"] = {row["sample_id"]: row["group_id"] for items in buckets.values() for row in items}
    (out_dir / "split_meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return meta


# ---------------------------------------------------------------- 冻结


def _set_readonly(path: Path, readonly: bool = True) -> None:
    mode = stat.S_IREAD if readonly else stat.S_IWRITE | stat.S_IREAD
    os.chmod(path, mode)


def _log_changelog(entry: str, changelog: Path | None = None) -> None:
    """FZ-03：冻结/重冻结必须留在 CHANGELOG 的 Unreleased 段里。"""
    line = f"- {entry}\n"
    target = Path(changelog) if changelog else CHANGELOG
    if not target.exists():
        target.write_text(
            "# Changelog\n\n本项目遵循语义化版本。\n\n## [Unreleased]\n\n### Changed\n\n" + line,
            encoding="utf-8",
        )
        return
    text = target.read_text(encoding="utf-8")
    marker = "## [Unreleased]"
    if marker not in text:
        target.write_text(text.rstrip("\n") + "\n\n" + marker + "\n\n### Changed\n\n" + line, encoding="utf-8")
        return
    head, _, tail = text.partition(marker)
    next_section = tail.find("\n## ")
    section, rest = (tail, "") if next_section == -1 else (tail[:next_section], tail[next_section:])
    if "### Changed" in section:
        section = section.replace("### Changed\n\n", "### Changed\n\n" + line, 1)
        if line not in section:
            section = section.replace("### Changed\n", "### Changed\n\n" + line, 1)
    else:
        section = section.rstrip("\n") + "\n\n### Changed\n\n" + line
    target.write_text(head + marker + section + rest, encoding="utf-8")


def freeze_split(
    split_path: Path,
    frozen_path: Path,
    force: bool = False,
    changelog: Path | None = None,
) -> dict:
    """把 test split 冻结为 3 字段清单 + sha256 文件 + split_meta.frozen_manifest。"""
    split_path, frozen_path = Path(split_path), Path(frozen_path)
    if frozen_path.exists() and not force:
        raise ApiError(
            "TL-4091",
            "冻结集已存在，二次冻结需显式 --force 并记 CHANGELOG",
            {"frozen": str(frozen_path)},
        )
    rows, _ = _normalize_rows(read_jsonl(split_path))
    if not rows:
        raise ApiError("TL-4001", "待冻结的切分为空", {"split": str(split_path)})

    frozen_rows = []
    for row in rows:
        item = {"sample_id": row["sample_id"], "input": row["input"], "gold": row["gold"]}
        frozen_rows.append(item)

    if frozen_path.exists():  # --force：先解除只读再覆盖
        _set_readonly(frozen_path, False)
    write_jsonl(frozen_path, frozen_rows)
    digest = _sha256(frozen_path)

    sha_path = frozen_path.with_suffix(".sha256")
    if sha_path.exists():
        _set_readonly(sha_path, False)
    sha_path.write_text(digest + "\n", encoding="utf-8")

    _set_readonly(frozen_path)
    _set_readonly(sha_path)

    meta_path = frozen_path.parent / "split_meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
    source_split = split_path.stem
    split_digest = _sha256(split_path)
    recorded = ((meta.get("files") or {}).get(source_split) or {}).get("sha256")
    if recorded and recorded != split_digest:
        raise ApiError(
            "TL-4001",
            "待冻结的切分与 split_meta.json 记录的哈希不一致（切分后被改动）",
            {"split": str(split_path), "recorded": recorded, "actual": split_digest},
        )
    groups = {}
    for row in rows:
        if row.get("group_id"):
            groups[row["sample_id"]] = row["group_id"]
        elif row.get("source_id"):
            groups[row["sample_id"]] = group_id_for([row["source_id"]])
        else:
            groups[row["sample_id"]] = group_id_for([row["sample_id"]])
    meta.update(
        {
            "frozen_manifest": {
                "file": frozen_path.name,
                "sha256": digest,
                "n_samples": len(frozen_rows),
                "independent_groups": len(set(groups.values())),
                "source_split": source_split,
                "source_split_sha256": split_digest,
                "frozen_at": _now(),
            },
            "groups": {**meta.get("groups", {}), **groups},
        }
    )
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    action = "重新冻结" if force else "冻结"
    _log_changelog(
        f"data: {action}测试集 `{frozen_path.name}` sha256={digest[:16]}…（{len(frozen_rows)} 条）", changelog
    )
    return {"frozen": str(frozen_path), "sha256": digest, "n_samples": len(frozen_rows),
            "independent_groups": len(set(groups.values())), "forced": force}


# ---------------------------------------------------------------- 校验


def verify_frozen(frozen_path: Path, meta_path: Path | None = None) -> list[str]:
    """FZ-01 / FZ-02 / FZ-03 / FZ-06；返回违反项清单，空表示通过。

    FZ-04 由 `evals.record check` 对实验记录校验，FZ-05 由 `leak_report` 校验。
    """
    problems: list[str] = []
    frozen_path = Path(frozen_path)
    if not frozen_path.exists():
        return [f"FZ-01 冻结集不存在：{frozen_path}"]

    bad_fields = 0
    duplicate_ids: set[str] = set()
    bad_rows: list[str] = []
    seen: set[str] = set()
    for line in frozen_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            bad_fields += 1
            continue
        if not isinstance(value, dict) or set(value) != FROZEN_FIELDS:
            bad_fields += 1
            continue
        problems_found = _row_problems(value)
        if problems_found:
            bad_rows.append(f"{value.get('sample_id')}: {problems_found}")
        sample_id = value.get("sample_id")
        if sample_id in seen:
            duplicate_ids.add(str(sample_id))
        seen.add(sample_id)
    if bad_fields:
        problems.append(f"FZ-01 有 {bad_fields} 行字段不是 sample_id/input/gold 三字段")
    if bad_rows:
        problems.append(f"FZ-01 有 {len(bad_rows)} 行结构非法：{bad_rows[:3]}")
    if duplicate_ids:
        problems.append(f"FZ-01 sample_id 重复：{sorted(duplicate_ids)[:5]}")

    digest = _sha256(frozen_path)
    sha_path = frozen_path.with_suffix(".sha256")
    if not sha_path.exists():
        problems.append("FZ-02 缺少同名 .sha256 文件")
    elif sha_path.read_text(encoding="utf-8").split()[0] != digest:
        problems.append("FZ-02 .sha256 与冻结集实际哈希不一致")

    meta_file = Path(meta_path) if meta_path else frozen_path.parent / "split_meta.json"
    manifest = {}
    if meta_file.exists():
        manifest = json.loads(meta_file.read_text(encoding="utf-8")).get("frozen_manifest") or {}
    if not manifest:
        problems.append("FZ-03 split_meta.json 缺少 frozen_manifest")
    elif manifest.get("sha256") != digest or manifest.get("file") != frozen_path.name:
        problems.append("FZ-03 frozen_manifest 的文件名或哈希与当前冻结集不一致")

    mode = os.stat(frozen_path).st_mode
    if mode & stat.S_IWRITE or os.access(frozen_path, os.W_OK):
        problems.append("FZ-06 冻结集未置只读")
    return problems


def _row_problems(row: dict) -> list[str]:
    """冻结清单单行结构校验：sample_id 非空、input 非空、gold 为合法对象。"""
    errors: list[str] = []
    sample_id = row.get("sample_id")
    if not isinstance(sample_id, str) or not sample_id.strip():
        errors.append("sample_id 为空")
    text = row.get("input")
    if not isinstance(text, str) or not text.strip():
        errors.append("input 为空")
    gold = row.get("gold")
    if not isinstance(gold, dict) or not gold:
        errors.append("gold 不是对象")
    elif validate_payload(gold):
        errors.append(f"gold 不合法：{validate_payload(gold)}")
    return errors


def load_frozen_verified(frozen_path: Path, meta_path: Path | None = None) -> tuple[list[dict], str, dict]:
    """一次读取、对同一份字节做哈希与解析（FZ-01/02/03），返回 (行, sha256, manifest)。

    评测入口必须走这里：先读字节 → 算哈希 → 解清单 → 结构校验，避免"校验一份、计分另一份"。
    """
    frozen_path = Path(frozen_path)
    if not frozen_path.exists():
        raise ApiError("TL-5002", "冻结集不存在", {"frozen": str(frozen_path)})
    raw = frozen_path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()

    problems: list[str] = []
    sha_path = frozen_path.with_suffix(".sha256")
    if not sha_path.exists():
        problems.append("FZ-02 缺少同名 .sha256 文件")
    else:
        recorded = sha_path.read_text(encoding="utf-8").split()
        if not recorded or recorded[0] != digest:
            problems.append("FZ-02 .sha256 与冻结集实际哈希不一致")

    meta_file = Path(meta_path) if meta_path else frozen_path.parent / "split_meta.json"
    manifest: dict = {}
    if meta_file.exists():
        try:
            manifest = json.loads(meta_file.read_text(encoding="utf-8")).get("frozen_manifest") or {}
        except json.JSONDecodeError:
            problems.append("FZ-03 split_meta.json 无法解析")
    if not manifest:
        problems.append("FZ-03 split_meta.json 缺少 frozen_manifest")
    elif manifest.get("sha256") != digest or manifest.get("file") != frozen_path.name:
        problems.append("FZ-03 frozen_manifest 的文件名或哈希与当前冻结集不一致")

    rows: list[dict] = []
    seen: set[str] = set()
    for index, line in enumerate(raw.decode("utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            value = json.loads(line, parse_constant=_reject_constant)
        except (json.JSONDecodeError, ValueError):
            problems.append(f"FZ-01 第 {index} 行不是合法 JSON")
            continue
        if not isinstance(value, dict) or set(value) != FROZEN_FIELDS:
            problems.append(f"FZ-01 第 {index} 行字段不是 sample_id/input/gold")
            continue
        errors = _row_problems(value)
        if errors:
            problems.append(f"FZ-01 第 {index} 行结构非法：{errors}")
            continue
        if value["sample_id"] in seen:
            problems.append(f"FZ-01 sample_id 重复：{value['sample_id']}")
            continue
        seen.add(value["sample_id"])
        rows.append(value)

    if not rows:
        problems.append("FZ-01 冻结集为空")
    if manifest.get("n_samples") not in (None, len(rows)):
        problems.append(f"FZ-03 manifest 记录 {manifest.get('n_samples')} 条，实际 {len(rows)} 条")
    if problems:
        raise ApiError("TL-5002", "冻结集校验失败，拒绝评测", {"frozen": str(frozen_path), "problems": problems})
    return rows, digest, manifest


def _reject_constant(value: str) -> None:
    """拒绝 NaN/Infinity：JSON 标准不允许，出现即视为非法输出。"""
    raise ValueError(f"JSON 中出现非法常量 {value}")


def leak_report(
    splits: dict[str, list[dict]],
    threshold: float = NEAR_DUP_THRESHOLD,
) -> list[dict]:
    """LK-01（训练/验证与测试近重复）与 LK-02（同一 source_id 跨集）。"""
    test_rows = splits.get("test", [])
    if not test_rows:
        return []
    test_inputs = [row["input"] for row in test_rows]
    test_sources = {row["source_id"] for row in test_rows if row.get("source_id")}
    findings: list[dict] = []
    for name in ("train", "val"):
        rows = splits.get(name, [])
        if not rows:
            continue
        hits = find_leak_indices([row["input"] for row in rows], test_inputs, threshold)
        for index in hits:
            findings.append(
                {
                    "code": "LK-01",
                    "split": name,
                    "sample_id": rows[index]["sample_id"],
                    "reason": "与测试集近重复（相似度 ≥ %.2f）" % threshold,
                }
            )
        for row in rows:
            source = row.get("source_id")
            if source and source in test_sources:
                findings.append(
                    {"code": "LK-02", "split": name, "sample_id": row["sample_id"],
                     "reason": f"source_id {source} 同时出现在测试集"}
                )
    return findings


def verify_split_dir(splits_dir: Path | None = None) -> dict:
    """对目录内 train/val/test 做 LK 校验并汇总。"""
    base = Path(splits_dir or SPLITS_DIR)
    splits = {}
    for name in ("train", "val", "test"):
        path = base / f"{name}.jsonl"
        splits[name], _ = _normalize_rows(read_jsonl(path)) if path.exists() else ([], 0)
    findings = leak_report(splits)
    return {"ok": not findings, "findings": findings, "splits": {name: len(items) for name, items in splits.items()}}


def frozen_groups(frozen_path: Path, require_complete: bool = False) -> dict[str, str]:
    """从 split_meta.json 取 sample_id → group_id。

    `require_complete=True` 时缺任何一条都报错（评测入口用）：组映射缺失会让独立组数虚高，
    静默按单样本成组等于伪造"独立"。
    """
    frozen_path = Path(frozen_path)
    meta_path = frozen_path.parent / "split_meta.json"
    groups: dict[str, str] = {}
    if meta_path.exists():
        groups = json.loads(meta_path.read_text(encoding="utf-8")).get("groups") or {}
    missing = [row["sample_id"] for row in read_jsonl(frozen_path) if row["sample_id"] not in groups]
    if missing and require_complete:
        raise ApiError(
            "TL-5002",
            "split_meta.json 的组映射缺少冻结集样本，拒绝评测",
            {"missing": missing[:10], "missing_count": len(missing)},
        )
    for sample_id in missing:
        groups[sample_id] = group_id_for([sample_id])
    return groups
