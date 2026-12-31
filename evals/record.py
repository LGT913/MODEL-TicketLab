"""实验记录校验（12 §7.3、TC-41）：check / verify-report / diff。

用法：
    python -m evals.record check --exp experiments/exp_20261231_01/run.yaml
    python -m evals.record verify-report --exp experiments/exp_20261231_01
    python -m evals.record diff --a experiments/a/run.yaml --b experiments/b/run.yaml

退出码：0 = 通过；1 = 有缺失/不一致（逐条列出）；2 = 文件或参数错误。
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import yaml

from backend.config import SPLITS_DIR
from backend.db import connect
from backend.errors import ApiError

REQUIRED: dict[str, tuple[str, ...]] = {
    "": ("exp_id", "created_at", "owner", "purpose"),
    "inputs": ("dataset_id", "dataset_sha256", "split_meta_sha256", "test_frozen_sha256",
               "schema_version", "template", "cutoff_len", "teacher_batch_id"),
    "baseline": ("kind", "model", "precision", "prompt_mode"),
    "candidate": ("kind", "model"),
    "recipe": ("id", "base_model", "lora_target", "lora_rank", "lora_alpha", "lr", "epochs",
               "batch_size", "grad_accum", "cutoff_len", "quantization_bit", "seed"),
    "code": ("git_tag", "git_commit", "llamafactory_commit"),
    "env": ("gpu", "python", "torch", "transformers", "peft", "bitsandbytes",
            "llama_cpp_release", "ollama_version"),
    "inference": ("max_new_tokens", "temperature", "do_sample", "batch_size"),
    "eval": ("split", "eval_run_id", "n_samples", "independent_groups"),
    "result": ("schema_pass_rate_a", "schema_pass_rate_b", "em_a", "em_b", "em_delta",
               "ci_low", "ci_high", "mcnemar_p", "macro_f1_a", "macro_f1_b",
               "conclusion", "conclusion_reason"),
    "review": ("reviewer", "reviewed_at", "invalidated", "notes"),
}
RESULT_KEYS = REQUIRED["result"]
CONCLUSIONS = ("IMPROVED", "REGRESSED", "INCONCLUSIVE")
NUMERIC_TOLERANCE = 1e-6


def _sha256(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def load_run(path: Path) -> dict:
    try:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ApiError("TL-4001", "实验记录无法解析", {"path": str(path), "error": str(exc)}) from None
    if not isinstance(data, dict):
        raise ApiError("TL-4001", "实验记录必须是映射", {"path": str(path)})
    return data


def missing_fields(run: dict) -> list[str]:
    missing: list[str] = []
    for section, keys in REQUIRED.items():
        block = run if not section else run.get(section)
        if not isinstance(block, dict):
            missing.append(section or "root")
            continue
        for key in keys:
            value = block.get(key)
            empty = value is None or (value == "" and key != "notes")
            if empty:
                missing.append(f"{section}.{key}" if section else key)
    return missing


def _check_hashes(run: dict, frozen: Path | None) -> list[str]:
    problems: list[str] = []
    inputs = run.get("inputs") or {}
    target = Path(frozen) if frozen else SPLITS_DIR / "test_frozen.jsonl"
    if not target.exists():
        problems.append(f"FZ-04 冻结集不存在：{target}")
        return problems
    actual = _sha256(target)
    # FZ-04：实验记录里的冻结哈希必须与当前文件一致（错误码沿用 FZ 编号）
    if inputs.get("test_frozen_sha256") != actual:
        problems.append(
            f"FZ-04 test_frozen_sha256 不一致：记录 {inputs.get('test_frozen_sha256')}，实际 {actual}"
        )
    meta = target.parent / "split_meta.json"
    if meta.exists() and inputs.get("split_meta_sha256") not in ("unknown", _sha256(meta)):
        problems.append("split_meta_sha256 与 split_meta.json 实际哈希不一致")
    return problems


def _check_db(run: dict) -> list[str]:
    eval_info = run.get("eval") or {}
    eval_run_id = eval_info.get("eval_run_id")
    if not eval_run_id:
        return ["eval.eval_run_id 为空，无法反算"]
    conn = connect()
    try:
        row = conn.execute("SELECT * FROM eval_run WHERE eval_run_id = ?", (eval_run_id,)).fetchone()
        items = conn.execute(
            "SELECT sample_id, COUNT(*) AS c FROM eval_item WHERE eval_run_id = ? GROUP BY sample_id",
            (eval_run_id,),
        ).fetchall()
    finally:
        conn.close()
    if row is None:
        return [f"eval_run {eval_run_id} 不存在于数据库，无法反算 result 段"]

    problems: list[str] = []
    result = run.get("result") or {}
    for key in RESULT_KEYS:
        if key in ("conclusion", "conclusion_reason", "bootstrap"):
            continue
        recorded, actual = result.get(key), row[key]
        if isinstance(actual, float) or isinstance(recorded, float):
            try:
                if abs(float(recorded) - float(actual)) > NUMERIC_TOLERANCE:
                    problems.append(f"result.{key} 与库中 {actual} 不一致（记录 {recorded}）")
            except (TypeError, ValueError):
                problems.append(f"result.{key} 不是数值：{recorded}")
        elif recorded != actual:
            problems.append(f"result.{key} 与库中 {actual} 不一致（记录 {recorded}）")
    if result.get("conclusion") != row["conclusion"]:
        problems.append(f"result.conclusion 与库中 {row['conclusion']} 不一致")
    for pair in (("n_samples", "n_samples"), ("independent_groups", "independent_groups"), ("split", "split")):
        if eval_info.get(pair[0]) != row[pair[1]]:
            problems.append(f"eval.{pair[0]} 与库中 {row[pair[1]]} 不一致")

    # 分母恒等：eval_item 条数、sample_id 唯一性都必须与 n_samples 对得上
    duplicated = [item["sample_id"] for item in items if item["c"] > 1]
    if duplicated:
        problems.append(f"eval_item 存在重复 sample_id：{duplicated[:5]}")
    if len(items) != row["n_samples"]:
        problems.append(f"eval_item {len(items)} 条与 n_samples={row['n_samples']} 不一致")
    recorded_frozen = (run.get("inputs") or {}).get("test_frozen_sha256")
    if recorded_frozen and row["test_frozen_sha256"] != recorded_frozen:
        problems.append(f"库中 test_frozen_sha256 与记录不一致（库 {row['test_frozen_sha256']}）")
    if (run.get("review") or {}).get("invalidated") and not row["invalidated"]:
        problems.append("记录标注 invalidated，但库中未置作废")
    return problems


def check(run_path: Path, frozen: Path | None = None) -> dict:
    run = load_run(run_path)
    missing = missing_fields(run)
    problems = _check_hashes(run, frozen)
    if not missing:
        problems.extend(_check_db(run))
    conclusion = (run.get("result") or {}).get("conclusion")
    if conclusion and conclusion not in CONCLUSIONS:
        problems.append(f"result.conclusion 取值非法：{conclusion}")
    return {
        "ok": not missing and not problems,
        "exp_id": run.get("exp_id"),
        "missing": missing,
        "problems": problems,
        "key_fields": {
            "eval_run_id": (run.get("eval") or {}).get("eval_run_id"),
            "n_samples": (run.get("eval") or {}).get("n_samples"),
            "independent_groups": (run.get("eval") or {}).get("independent_groups"),
            "em_delta": (run.get("result") or {}).get("em_delta"),
            "conclusion": conclusion,
        },
    }


def verify_report(exp_dir: Path) -> dict:
    exp_dir = Path(exp_dir)
    run_file = exp_dir / "run.yaml"
    report_file = exp_dir / "report.md"
    problems: list[str] = []
    if not run_file.exists():
        problems.append(f"缺少 run.yaml：{run_file}")
    if not report_file.exists():
        problems.append(f"缺少 report.md：{report_file}")
    if problems:
        return {"ok": False, "exp_dir": str(exp_dir), "problems": problems, "missing": []}

    run = load_run(run_file)
    expected = (run.get("result") or {}).get("conclusion")
    text = report_file.read_text(encoding="utf-8")
    if expected not in CONCLUSIONS:
        problems.append(f"result.conclusion 取值非法：{expected}")
    if expected and f"结论：{expected}" not in text:
        problems.append(f"report.md 未按「结论：{expected}」展示结论（07 §5.2 要求 INCONCLUSIVE 显式展示）")
    n_samples = (run.get("eval") or {}).get("n_samples")
    if n_samples is not None and f"n_samples={n_samples}" not in text:
        problems.append("report.md 未给出 n_samples 分母")
    inputs = run.get("inputs") or {}
    frozen_sha = inputs.get("test_frozen_sha256")
    if frozen_sha and frozen_sha not in text:
        problems.append("report.md 未给出冻结集 SHA256")
    result = run.get("result") or {}
    if isinstance(result.get("ci_low"), float) and isinstance(result.get("ci_high"), float):
        ci_text = f"[{result['ci_low']:.4f}, {result['ci_high']:.4f}]"
        if ci_text not in text:
            problems.append(f"report.md 置信区间与 run.yaml 不一致（应为 {ci_text}）")
    if isinstance(result.get("em_delta"), float) and f"em_delta={result['em_delta']:+.4f}" not in text:
        problems.append("report.md 差值 em_delta 与 run.yaml 不一致")
    return {"ok": not problems, "exp_dir": str(exp_dir), "conclusion": expected, "problems": problems}


def diff(a_path: Path, b_path: Path) -> dict:
    left, right = load_run(a_path), load_run(b_path)

    def flatten(data: dict, prefix: str = "") -> dict:
        flat: dict = {}
        for key, value in data.items():
            name = f"{prefix}.{key}" if prefix else key
            if isinstance(value, dict):
                flat.update(flatten(value, name))
            else:
                flat[name] = value
        return flat

    flat_a, flat_b = flatten(left), flatten(right)
    keys = sorted(set(flat_a) | set(flat_b))
    changes = [
        {"key": key, "a": flat_a.get(key), "b": flat_b.get(key)}
        for key in keys
        if flat_a.get(key) != flat_b.get(key)
    ]
    return {"ok": True, "changes": changes, "n_changes": len(changes)}


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="evals.record")
    sub = parser.add_subparsers(dest="cmd", required=True)
    check_cmd = sub.add_parser("check")
    check_cmd.add_argument("--exp", required=True, help="run.yaml 路径")
    check_cmd.add_argument("--frozen", default="", help="冻结集路径，默认 data/splits/test_frozen.jsonl")
    report_cmd = sub.add_parser("verify-report")
    report_cmd.add_argument("--exp", required=True, help="实验目录")
    diff_cmd = sub.add_parser("diff")
    diff_cmd.add_argument("--a", required=True)
    diff_cmd.add_argument("--b", required=True)
    args = parser.parse_args(argv)

    try:
        if args.cmd == "check":
            payload = check(Path(args.exp), Path(args.frozen) if args.frozen else None)
        elif args.cmd == "verify-report":
            payload = verify_report(Path(args.exp))
        else:
            payload = diff(Path(args.a), Path(args.b))
    except ApiError as exc:
        print(json.dumps({"code": exc.code, "message": exc.message, "detail": exc.detail}, ensure_ascii=False), file=sys.stderr)
        return 2

    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if payload["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
