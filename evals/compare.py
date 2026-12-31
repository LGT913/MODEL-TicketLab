"""两路配对评测（05 §4、12 §5.1）：同模板、同精度、同解码，逐题落 `eval_item`。

用法：
    python -m evals.compare --config configs/eval-test.yaml --allow-test
    python -m evals.compare --config configs/eval-selftest.yaml --allow-test

执行顺序固定（12 §5.1）：校验冻结哈希 → 跑基线全量 → 同进程挂载适配器 → 跑候选全量
→ 逐条归一化计分 → 写 `eval_run`/`eval_item` → 生成 report.md 与 run.yaml。

推理后端：
- `type: peft`：真实评测（需云端 GPU 与 transformers/peft），两路同进程串行；
- `type: replay`：回放固定响应，仅用于本机链路验证与自检，**不得作为实验结论**。
"""

from __future__ import annotations

import hashlib
import json
import platform
import re
import sqlite3
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import yaml

from backend.config import PROJECT_ROOT
from backend.db import init_db
from backend.errors import ApiError
from evals.metrics import evaluate
from worker.security import mask_any

REQUIRED_TEMPLATE = "qwen"
EXPERIMENTS_DIR = PROJECT_ROOT / "experiments"
RESPONSE_TIMEOUT_MS = 60_000
EXP_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
FORMAL_BACKEND = "peft"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _resolve_under(path, root: Path = PROJECT_ROOT) -> Path:
    """相对路径必须在项目根内（拒绝 `..` 越界）；绝对路径按原样使用（本地实验可在任意目录）。"""
    candidate = Path(path)
    if candidate.is_absolute():
        return candidate
    base = Path(root).resolve()
    resolved = (base / candidate).resolve()
    if resolved != base and base not in resolved.parents:
        raise ApiError("TL-4001", "配置路径越出项目目录", {"path": str(path), "root": str(base)})
    return resolved


def load_config(path: Path) -> dict:
    try:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ApiError("TL-4001", "评测配置无法解析", {"path": str(path), "error": str(exc)}) from None
    if not isinstance(data, dict):
        raise ApiError("TL-4001", "评测配置必须是映射", {"path": str(path)})
    missing = [key for key in ("exp_id", "split", "frozen", "baseline", "candidate") if not data.get(key)]
    if missing:
        raise ApiError("TL-4001", "评测配置缺字段", {"missing": missing})
    if str(data["split"]).upper() not in ("DEV", "TEST"):
        raise ApiError("TL-4001", "split 只能是 DEV 或 TEST", {"split": data["split"]})
    if not EXP_ID_PATTERN.match(str(data["exp_id"])):
        raise ApiError("TL-4001", "exp_id 只能是单个目录名（字母数字 . _ -，≤64）", {"exp_id": data["exp_id"]})
    return data


def _check_frozen(frozen: Path, split: str) -> tuple[list[dict], str, dict]:
    """一次读取完成哈希、结构与清单身份校验，并绑定 split 与冻结来源（FZ-01/02/03）。"""
    from worker.split import load_frozen_verified

    rows, digest, manifest = load_frozen_verified(frozen)
    source = manifest.get("source_split")
    if source and split == "TEST" and source != "test":
        raise ApiError("TL-4091", "TEST 评测必须使用 test 切分冻结的清单", {"frozen": str(frozen), "source_split": source})
    if source and split == "DEV" and source == "test":
        raise ApiError("TL-4091", "DEV 评测不得读取 TEST 冻结清单", {"frozen": str(frozen), "source_split": source})
    return rows, digest, manifest


def _load_replay(path: Path, expected_ids: set[str], label: str) -> dict[str, dict]:
    if not Path(path).exists():
        raise ApiError("TL-5001", "回放响应文件不存在", {"path": str(path), "side": label})
    items: dict[str, dict] = {}
    duplicated: list[str] = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line, parse_constant=_reject_constant)
        except (json.JSONDecodeError, ValueError):
            raise ApiError("TL-4001", "回放响应不是合法 JSON", {"path": str(path), "side": label}) from None
        sample_id = str(row["sample_id"])
        if sample_id in items:
            duplicated.append(sample_id)
        items[sample_id] = {"raw": row.get("raw"), "latency_ms": int(row.get("latency_ms") or 0),
                            "timed_out": bool(row.get("timed_out"))}
    if duplicated:
        raise ApiError("TL-4001", "回放响应存在重复 sample_id", {"duplicated": sorted(set(duplicated))[:10], "side": label})
    unexpected = sorted(set(items) - expected_ids)
    absent = sorted(expected_ids - set(items))
    if unexpected or absent:
        raise ApiError(
            "TL-5001",
            "回放响应的 sample_id 与冻结清单不一致，拒绝出结论",
            {"side": label, "unexpected": unexpected[:10], "absent": absent[:10]},
        )
    return items


def _reject_constant(value: str) -> None:
    raise ValueError(f"JSON 中出现非法常量 {value}")


def _peft_load(base_model: str):
    try:
        import torch  # noqa: F401
        from peft import PeftModel
        from transformers import AutoModelForCausalLM, AutoTokenizer
    except ImportError as exc:
        raise ApiError(
            "TL-5001",
            "未安装 transformers/peft，无法执行真实推理；本机请用 replay 配置验证链路",
            {"error": str(exc)},
        ) from None
    tokenizer = AutoTokenizer.from_pretrained(base_model)
    model = AutoModelForCausalLM.from_pretrained(base_model, torch_dtype="auto", device_map="auto")
    return model, tokenizer, PeftModel


def _peft_generate(model, tokenizer, samples: list[dict], gen_cfg: dict) -> dict[str, dict]:
    import torch

    max_new_tokens = int(gen_cfg.get("max_new_tokens", 256))
    batch_size = max(1, int(gen_cfg.get("batch_size", 8)))
    timeout_ms = int(gen_cfg.get("timeout_ms", RESPONSE_TIMEOUT_MS))
    # 批量推理必须左填充 + 贪心：否则短 prompt 会被补齐位影响结果，配对比较失效
    tokenizer.padding_side = "left"
    outputs: dict[str, dict] = {}
    for start in range(0, len(samples), batch_size):
        chunk = samples[start : start + batch_size]
        prompts = [
            tokenizer.apply_chat_template(
                [{"role": "user", "content": sample["input"]}], tokenize=False, add_generation_prompt=True
            )
            for sample in chunk
        ]
        started = time.perf_counter()
        encoded = tokenizer(prompts, return_tensors="pt", padding=True, truncation=True).to(model.device)
        with torch.no_grad():
            generated = model.generate(
                **encoded,
                max_new_tokens=max_new_tokens,
                do_sample=False,
                num_beams=1,
                repetition_penalty=1.0,
                pad_token_id=tokenizer.pad_token_id or tokenizer.eos_token_id,
            )
        elapsed_ms = int((time.perf_counter() - started) * 1000 / len(chunk))
        for sample, sequence in zip(chunk, generated):
            text = tokenizer.decode(sequence[encoded["input_ids"].shape[1] :], skip_special_tokens=True)
            outputs[sample["sample_id"]] = {
                "raw": text,
                "latency_ms": elapsed_ms,
                "timed_out": elapsed_ms > timeout_ms,
            }
    return outputs


def run_pair(cfg: dict, samples: list[dict]) -> tuple[dict, dict]:
    """按 12 §5.1 的顺序跑两路；返回 (基线响应, 候选响应)。"""
    baseline, candidate = cfg["baseline"], cfg["candidate"]
    kinds = {str(baseline.get("type", "")), str(candidate.get("type", ""))}
    expected = {sample["sample_id"] for sample in samples}
    if kinds == {"replay"}:
        return (
            _load_replay(_resolve_under(baseline["responses"]), expected, "baseline"),
            _load_replay(_resolve_under(candidate["responses"]), expected, "candidate"),
        )
    if kinds == {"peft"}:
        gen_cfg = cfg.get("generation") or {}
        model, tokenizer, peft_model = _peft_load(str(baseline["model"]))
        baseline_out = _peft_generate(model, tokenizer, samples, gen_cfg)
        model = peft_model.from_pretrained(model, _resolve_under(str(candidate["adapter"])))
        candidate_out = _peft_generate(model, tokenizer, samples, gen_cfg)
        return baseline_out, candidate_out
    raise ApiError(
        "TL-4001",
        "两路必须使用同一推理后端（peft/peft 或 replay/replay）",
        {"baseline": baseline.get("type"), "candidate": candidate.get("type")},
    )


def _experiment_dir(exp_id: str, base: Path | None = None) -> Path:
    return Path(base or EXPERIMENTS_DIR) / str(exp_id)


def _check_test_once(conn, exp_id: str, split: str, force: bool) -> None:
    """TEST 只留一份未作废记录（12 §5.3）：重复评测需 `--force`，旧记录标 invalidated 而非覆盖。"""
    if split != "TEST":
        return
    row = conn.execute(
        "SELECT eval_run_id, formal FROM eval_run"
        " WHERE exp_id = ? AND split = 'TEST' AND invalidated = 0"
        " ORDER BY formal DESC, rowid DESC LIMIT 1",
        (exp_id,),
    ).fetchone()
    if row is None:
        return
    if not force:
        raise ApiError(
            "TL-4091",
            "该实验已有 TEST 记录，重复评测需新建 _r{n} 实验或显式 --force",
            {"eval_run_id": row["eval_run_id"], "exp_id": exp_id},
        )
    conn.execute("UPDATE eval_run SET invalidated = 1 WHERE eval_run_id = ?", (row["eval_run_id"],))
    conn.commit()


def _persist(conn, cfg: dict, metrics: dict, eval_run_id: str, frozen_sha: str, formal: bool) -> None:
    try:
        conn.execute(
            "INSERT INTO eval_run (eval_run_id, job_id, split, n_samples, independent_groups,"
            " schema_pass_rate_a, schema_pass_rate_b, em_a, em_b, em_delta, ci_low, ci_high, mcnemar_p,"
            " macro_f1_a, macro_f1_b, conclusion, conclusion_reason, error_counts_json, test_frozen_sha256,"
            " baseline_model, candidate_model, exp_id, backend, formal, invalidated, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                eval_run_id,
                cfg.get("job_id"),
                str(cfg["split"]).upper(),
                metrics["n_samples"],
                metrics["independent_groups"],
                metrics["schema_pass_rate_a"],
                metrics["schema_pass_rate_b"],
                metrics["em_a"],
                metrics["em_b"],
                metrics["em_delta"],
                metrics["ci_low"],
                metrics["ci_high"],
                metrics["mcnemar_p"],
                metrics["macro_f1_a"],
                metrics["macro_f1_b"],
                metrics["conclusion"],
                metrics["conclusion_reason"],
                json.dumps(metrics["error_counts"], ensure_ascii=False),
                frozen_sha,
                str(cfg["baseline"].get("model", "")),
                str(cfg["candidate"].get("model", "")),
                str(cfg["exp_id"]),
                str(cfg["baseline"].get("type", FORMAL_BACKEND)),
                1 if formal else 0,
                0,
                _now(),
            ),
        )
    except sqlite3.IntegrityError as exc:
        conn.rollback()
        if "ux_eval_run_formal_test" in str(exc):
            raise ApiError(
                "TL-4091",
                "该实验已有正式 TEST 记录（并发占用），本次不入库",
                {"exp_id": cfg["exp_id"]},
            ) from None
        raise ApiError("TL-4001", "评测结果入库失败", {"error": str(exc)}) from None
    except Exception as exc:  # FK 失败等：明确报错，不写半截数据
        conn.rollback()
        raise ApiError("TL-4001", "评测结果入库失败", {"error": str(exc)}) from None

    for item in metrics["items"]:
        masked, _ = mask_any(item["input"])
        conn.execute(
            "INSERT INTO eval_item (eval_run_id, sample_id, group_id, input_text, gold_json, pred_a_json,"
            " pred_b_json, correct_a, correct_b, error_tag_a, error_tag_b, latency_a_ms, latency_b_ms)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                eval_run_id,
                item["sample_id"],
                item["group_id"],
                masked,
                json.dumps(item["gold"], ensure_ascii=False),
                json.dumps(item.get("parsed_a"), ensure_ascii=False) if item.get("parsed_a") else None,
                json.dumps(item.get("parsed_b"), ensure_ascii=False) if item.get("parsed_b") else None,
                item["correct_a"],
                item["correct_b"],
                item["error_tag_a"],
                item["error_tag_b"],
                item.get("latency_a_ms"),
                item.get("latency_b_ms"),
            ),
        )
    conn.commit()


def _run_yaml(cfg: dict, metrics: dict, eval_run_id: str, frozen_sha: str, split_meta_sha: str,
              formal: bool, source_split: str | None) -> dict:
    baseline, candidate = cfg["baseline"], cfg["candidate"]
    generation = cfg.get("generation") or {}
    environment = cfg.get("env") or {}
    inputs = cfg.get("inputs") or {}
    return {
        "exp_id": cfg["exp_id"],
        "parent": cfg.get("parent"),
        "created_at": _now(),
        "owner": cfg.get("owner", "self"),
        "purpose": cfg.get("purpose", "baseline_vs_adapter"),
        "inputs": {
            "dataset_id": inputs.get("dataset_id", "replay"),
            "dataset_sha256": inputs.get("dataset_sha256", "unknown"),
            "split_meta_sha256": split_meta_sha,
            "test_frozen_sha256": frozen_sha,
            "schema_version": inputs.get("schema_version", "ticket-schema-v1"),
            "template": generation.get("template", REQUIRED_TEMPLATE),
            "cutoff_len": inputs.get("cutoff_len", 1024),
            "teacher_batch_id": inputs.get("teacher_batch_id", "unknown"),
            "source_split": source_split or "unknown",
        },
        "baseline": {
            "kind": baseline.get("kind", "base"),
            "model": baseline.get("model", ""),
            "precision": baseline.get("precision", "bf16"),
            "prompt_mode": baseline.get("prompt_mode", "zero_shot"),
            "backend": baseline.get("type", "peft"),
        },
        "candidate": {
            "kind": candidate.get("kind", "adapter"),
            "model": candidate.get("model", ""),
            "sha256": candidate.get("sha256", "unknown"),
            "backend": candidate.get("type", "peft"),
        },
        "recipe": cfg.get("recipe", {}),
        "code": cfg.get("code", {"git_tag": "unknown", "git_commit": "unknown", "llamafactory_commit": "unknown"}),
        "env": {
            "gpu": environment.get("gpu", "unknown"),
            "python": environment.get("python", platform.python_version()),
            "torch": environment.get("torch", "unknown"),
            "transformers": environment.get("transformers", "unknown"),
            "peft": environment.get("peft", "unknown"),
            "bitsandbytes": environment.get("bitsandbytes", "unknown"),
            "llama_cpp_release": environment.get("llama_cpp_release", "unknown"),
            "ollama_version": environment.get("ollama_version", "unknown"),
        },
        "inference": {
            "max_new_tokens": generation.get("max_new_tokens", 256),
            "temperature": generation.get("temperature", 0.0),
            "do_sample": False,
            "batch_size": generation.get("batch_size", 8),
            "decoding": {
                "do_sample": False,
                "num_beams": 1,
                "repetition_penalty": 1.0,
                "padding_side": "left",
                "timeout_ms": generation.get("timeout_ms", RESPONSE_TIMEOUT_MS),
            },
        },
        "eval": {
            "split": str(cfg["split"]).upper(),
            "eval_run_id": eval_run_id,
            "n_samples": metrics["n_samples"],
            "independent_groups": metrics["independent_groups"],
            "backend": str(baseline.get("type", FORMAL_BACKEND)),
            "formal": bool(formal),
        },
        "result": {
            "schema_pass_rate_a": metrics["schema_pass_rate_a"],
            "schema_pass_rate_b": metrics["schema_pass_rate_b"],
            "em_a": metrics["em_a"],
            "em_b": metrics["em_b"],
            "em_delta": metrics["em_delta"],
            "ci_low": metrics["ci_low"],
            "ci_high": metrics["ci_high"],
            "mcnemar_p": metrics["mcnemar_p"],
            "macro_f1_a": metrics["macro_f1_a"],
            "macro_f1_b": metrics["macro_f1_b"],
            "bootstrap": metrics.get("bootstrap", {}),
            "conclusion": metrics["conclusion"],
            "conclusion_reason": metrics["conclusion_reason"],
        },
        "artifacts": cfg.get("artifacts", []),
        "review": {
            "reviewer": cfg.get("reviewer", "self"),
            "reviewed_at": _now(),
            "invalidated": False,
            "notes": cfg.get("notes", ""),
        },
    }


def _md_cell(value) -> str:
    """Markdown 单元格转义：竖线截断表格、换行打断行结构，来源是模型输出（不可信）。"""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text.replace("\\", "\\\\").replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def _report_md(cfg: dict, metrics: dict, eval_run_id: str, frozen_sha: str, formal: bool) -> str:
    backend = str(cfg["baseline"].get("type", FORMAL_BACKEND))
    lines = [
        f"# 评测报告 {cfg['exp_id']}",
        "",
    ]
    if not formal:
        lines += [
            "> **回放自检（不作结论）**：`type: replay` 仅验证「两路 → 指标 → 落库 → 报告」链路，",
            "> 结论不得引用为实验结果（12 §5.3）。",
            "",
        ]
    lines += [
        f"## 结论：{metrics['conclusion']}",
        "",
        f"- 理由：{metrics['conclusion_reason']}",
        f"- 分母：`n_samples={metrics['n_samples']}`，`independent_groups={metrics['independent_groups']}`",
        f"- 推理后端：`{backend}`（正式性：{'正式' if formal else '回放自检'}）",
        f"- 基线：{_md_cell(cfg['baseline'].get('model', ''))}（{backend}）",
        f"- 候选：{_md_cell(cfg['candidate'].get('model', ''))}（{backend}）",
        f"- `eval_run_id`：{eval_run_id}",
        f"- 冻结集 SHA256：`{frozen_sha}`",
        "",
        "## 主指标",
        "",
        "| 指标 | 基线 A | 候选 B |",
        "|---|---|---|",
        f"| Schema 合规率 | {metrics['schema_pass_rate_a']:.3f} | {metrics['schema_pass_rate_b']:.3f} |",
        f"| 整单 EM | {metrics['em_a']:.3f} | {metrics['em_b']:.3f} |",
        f"| 宏平均 F1 | {metrics['macro_f1_a']:.3f} | {metrics['macro_f1_b']:.3f} |",
        "",
        f"- 差值：`em_delta={metrics['em_delta']:+.4f}`",
        f"- 95% 置信区间：`[{metrics['ci_low']:.4f}, {metrics['ci_high']:.4f}]`"
        f"（按题配对 bootstrap {metrics.get('bootstrap', {}).get('n_boot', '?')} 次，seed={metrics.get('bootstrap', {}).get('seed', '?')}，未校正组内相关）",
        f"- McNemar 精确检验：`p={metrics['mcnemar_p']}`（按题，未校正组相关）",
        "",
        "## 失败分布（按 error_tag）",
        "",
        "| 标签 | 基线 A | 候选 B |",
        "|---|---|---|",
    ]
    for tag in ("INVALID_JSON", "MISSING_FIELD", "ENUM_OUT", "VALUE_SHIFT", "TIMEOUT"):
        lines.append(f"| {tag} | {metrics['error_counts']['a'].get(tag, 0)} | {metrics['error_counts']['b'].get(tag, 0)} |")
    lines += [
        "",
        f"差异题共 {metrics['mismatch_count']} 条，按失败侧标签分组："
        + "、".join(f"{tag}={count}" for tag, count in metrics["mismatch_by_tag"].items()),
        "",
        "## Badcase（前 20 条差异样本）",
        "",
        "| sample_id | gold | pred_a | pred_b | 标签 A | 标签 B |",
        "|---|---|---|---|---|---|",
    ]
    shown = 0
    for item in metrics["items"]:
        if item["correct_a"] == item["correct_b"] or shown >= 20:
            continue
        shown += 1
        lines.append(
            f"| {_md_cell(item['sample_id'])} | {_md_cell(item['gold'])} | "
            f"{_md_cell(item.get('parsed_a'))} | {_md_cell(item.get('parsed_b'))} | "
            f"{item['error_tag_a'] or 'OK'} | {item['error_tag_b'] or 'OK'} |"
        )
    if shown == 0:
        lines.append("| — | 两路逐题一致，无差异样本 | — | — | — | — |")
    lines.append("")
    return "\n".join(lines)


def run(
    config_path: Path,
    *,
    allow_test: bool = False,
    force: bool = False,
    conn=None,
    write_experiment: bool = True,
    experiments_dir: Path | None = None,
) -> dict:
    cfg = load_config(config_path)
    split = str(cfg["split"]).upper()
    generation = cfg.get("generation") or {}
    if generation.get("template", REQUIRED_TEMPLATE) != REQUIRED_TEMPLATE:
        raise ApiError("TL-4001", "template 必须为 qwen（RISK-05）", {"template": generation.get("template")})
    if float(generation.get("temperature", 0.0)) != 0.0:
        raise ApiError("TL-4001", "配对评测要求 temperature=0", {"temperature": generation.get("temperature")})
    if split == "TEST" and not (allow_test or cfg.get("allow_test")):
        raise ApiError("TL-4091", "TEST 评测必须显式 --allow-test", {"split": split})
    write_experiment = write_experiment and bool(cfg.get("write_experiment", True))
    formal = str(cfg["baseline"].get("type", FORMAL_BACKEND)) == FORMAL_BACKEND

    owned_conn = conn is None
    connection = conn or init_db()
    try:
        if split == "TEST":
            _check_test_once(connection, str(cfg["exp_id"]), split, force)

        frozen = _resolve_under(str(cfg["frozen"]))
        samples, frozen_sha, manifest = _check_frozen(frozen, split)
        from worker.split import frozen_groups

        groups = frozen_groups(frozen, require_complete=True)
        meta_file = frozen.parent / "split_meta.json"
        split_meta_sha = hashlib.sha256(meta_file.read_bytes()).hexdigest() if meta_file.exists() else "unknown"

        baseline_out, candidate_out = run_pair(cfg, samples)
        items = []
        for sample in samples:
            sid = sample["sample_id"]
            base = baseline_out.get(sid) or {}
            cand = candidate_out.get(sid) or {}
            items.append(
                {
                    "sample_id": sid,
                    "group_id": groups.get(sid, sid),
                    "input": sample["input"],
                    "gold": sample["gold"],
                    "raw_a": base.get("raw"),
                    "raw_b": cand.get("raw"),
                    "timeout_a": bool(base.get("timed_out")),
                    "timeout_b": bool(cand.get("timed_out")),
                    "latency_a_ms": base.get("latency_ms"),
                    "latency_b_ms": cand.get("latency_ms"),
                }
            )

        metrics = evaluate(items, n_boot=int(cfg.get("n_boot", 1000)), seed=int(cfg.get("seed", 42)))
        eval_run_id = "ev_" + uuid.uuid4().hex[:10]
        _persist(connection, cfg, metrics, eval_run_id, frozen_sha, formal)
    finally:
        if owned_conn:
            connection.close()

    summary = {key: value for key, value in metrics.items() if key != "items"}
    summary["eval_run_id"] = eval_run_id
    summary["test_frozen_sha256"] = frozen_sha
    summary["exp_id"] = cfg["exp_id"]
    summary["backend"] = str(cfg["baseline"].get("type", FORMAL_BACKEND))
    summary["formal"] = formal

    if write_experiment:
        target = _experiment_dir(str(cfg["exp_id"]), experiments_dir)
        target.mkdir(parents=True, exist_ok=True)
        (target / "run.yaml").write_text(
            yaml.safe_dump(
                _run_yaml(cfg, metrics, eval_run_id, frozen_sha, split_meta_sha, formal, manifest.get("source_split")),
                allow_unicode=True,
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        (target / "report.md").write_text(
            _report_md(cfg, metrics, eval_run_id, frozen_sha, formal), encoding="utf-8"
        )
        with (target / "items.jsonl").open("w", encoding="utf-8") as handle:
            for item in metrics["items"]:
                handle.write(
                    json.dumps(
                        {
                            "sample_id": item["sample_id"],
                            "group_id": item["group_id"],
                            "input": item["input"],
                            "gold": item["gold"],
                            "pred_a": item.get("parsed_a"),
                            "pred_b": item.get("parsed_b"),
                            "correct_a": item["correct_a"],
                            "correct_b": item["correct_b"],
                            "error_tag_a": item["error_tag_a"],
                            "error_tag_b": item["error_tag_b"],
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )
        summary["report"] = str(target / "report.md")
        summary["run_yaml"] = str(target / "run.yaml")
    return summary


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="evals.compare")
    parser.add_argument("--config", required=True)
    parser.add_argument("--allow-test", action="store_true", help="显式允许在 TEST 集出正式结论")
    parser.add_argument("--force", action="store_true", help="已有同 exp_id 的 TEST 记录时仍然重跑")
    args = parser.parse_args(argv)
    try:
        summary = run(Path(args.config), allow_test=args.allow_test, force=args.force)
    except ApiError as exc:
        print(json.dumps({"code": exc.code, "message": exc.message, "detail": exc.detail}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
