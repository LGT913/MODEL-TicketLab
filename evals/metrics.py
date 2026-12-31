"""评测指标与失败计分边界（07 §5、§5.1）——本项目唯一实现。

口径三条铁律：
1. 解析失败/缺字段/越界/错位一律**整单计错**，分母恒等于冻结清单条数（不剔除任何样本）；
2. 结论由 `ci_low/ci_high` 机械判定，不允许人工上调；
3. 四类错误（INVALID_JSON/MISSING_FIELD/ENUM_OUT/VALUE_SHIFT）覆盖所有不计分情形，
   schema 合法但取值不对的样本记作 `VALUE_SHIFT` 且 `detail.kind = wrong_value`，
   保证 P5「四类计数之和 = mismatch 总数」成立。
"""

from __future__ import annotations

import json
import random
from math import comb

from backend.errors import ApiError
from backend.profiles import (
    definition_field_names,
    definition_fields,
    schema_validate,
)
from evals.normalize import extra_fields, normalize_payload, shifted_fields, value_multiset

ERROR_TAGS = ("INVALID_JSON", "MISSING_FIELD", "ENUM_OUT", "VALUE_SHIFT")
MISMATCH_TAGS = (*ERROR_TAGS, "TIMEOUT")
SCHEMA_FAIL_TAGS = ("INVALID_JSON", "MISSING_FIELD", "ENUM_OUT")
INVALID = "<invalid>"
MIN_INDEPENDENT_GROUPS = 50
MIN_BOOT = 200


def parse_prediction(raw) -> tuple[dict | None, str | None, str]:
    """返回 (对象, 错误码, 证据)；空字符串与非法 JSON 都记 INVALID_JSON。

    `parse_constant` 拒绝 NaN/Infinity：标准 JSON 没有这两个字面量，出现即视为非法输出。
    """
    if not isinstance(raw, str) or not raw.strip():
        return None, "INVALID_JSON", "空输出"
    try:
        value = json.loads(raw, parse_constant=_reject_constant)
    except (json.JSONDecodeError, ValueError):
        return None, "INVALID_JSON", raw[:200]
    if not isinstance(value, dict):
        return None, "INVALID_JSON", raw[:200]
    return value, None, ""


def _reject_constant(value: str) -> None:
    raise ValueError(f"JSON 中出现非法常量 {value}")


def classify(raw_pred, gold: dict, timed_out: bool = False, definition: dict | None = None) -> dict:
    """单条判定：correct / error_tag / parsed / detail / warning。

    判定顺序（先到先得）：超时 → 解析 → 缺字段 → 值错位 → 枚举越界 → 等值比较。
    值错位放在枚举之前，否则错位的枚举值会先被判成 ENUM_OUT，四类分组会失真。
    """
    if timed_out:
        return {"correct": 0, "error_tag": "TIMEOUT", "parsed": None, "detail": {"reason": "推理超时"}, "warning": []}

    obj, error, evidence = parse_prediction(raw_pred)
    if error:
        return {"correct": 0, "error_tag": error, "parsed": None, "detail": {"raw": evidence}, "warning": []}

    specs = definition_fields(definition)
    missing = [spec["name"] for spec in specs if spec.get("required") and spec["name"] not in obj]
    if missing:
        return {"correct": 0, "error_tag": "MISSING_FIELD", "parsed": obj,
                "detail": {"missing": missing}, "warning": []}

    warning = [f"extra_field:{name}" for name in extra_fields(obj, definition)]
    gold_norm, pred_norm = normalize_payload(gold, definition), normalize_payload(obj, definition)
    problems = schema_validate(obj, definition)

    if value_multiset(obj, definition) == value_multiset(gold, definition) and pred_norm != gold_norm:
        return {"correct": 0, "error_tag": "VALUE_SHIFT", "parsed": obj,
                "detail": {"kind": "shift", "pairs": shifted_fields(gold, obj, definition), "problems": problems},
                "warning": warning}

    if problems:
        return {"correct": 0, "error_tag": "ENUM_OUT", "parsed": obj,
                "detail": {"problems": problems}, "warning": warning}

    if pred_norm == gold_norm:
        return {"correct": 1, "error_tag": None, "parsed": obj, "detail": {}, "warning": warning}
    return {"correct": 0, "error_tag": "VALUE_SHIFT", "parsed": obj,
            "detail": {"kind": "wrong_value", "expected": gold_norm, "actual": pred_norm}, "warning": warning}


def schema_passed(result: dict) -> bool:
    """Schema 合规率独立于主错误标签：错位样本若取值越界，不算合规（07 §5.1）。"""
    return (
        result["parsed"] is not None
        and result["error_tag"] not in SCHEMA_FAIL_TAGS
        and not result["detail"].get("problems")
    )


def _percentile(ordered: list[float], ratio: float) -> float:
    if not ordered:
        return 0.0
    if len(ordered) == 1:
        return ordered[0]
    position = ratio * (len(ordered) - 1)
    low = int(position)
    high = min(low + 1, len(ordered) - 1)
    weight = position - low
    return ordered[low] * (1 - weight) + ordered[high] * weight


def bootstrap_ci(
    correct_a: list[int],
    correct_b: list[int],
    n_boot: int = 1000,
    seed: int = 42,
    alpha: float = 0.05,
) -> tuple[float, float, float]:
    """按题配对 bootstrap：返回 (delta, ci_low, ci_high)，分位取 alpha/2 与 1-alpha/2。"""
    n = len(correct_a)
    if n == 0 or n != len(correct_b):
        raise ApiError("TL-4001", "配对 bootstrap 需要等长且非空的逐题结果", {"n_a": len(correct_a), "n_b": len(correct_b)})
    if n_boot < 1:
        raise ApiError("TL-4001", "n_boot 必须 ≥ 1", {"n_boot": n_boot})
    delta = (sum(correct_b) - sum(correct_a)) / n
    rng = random.Random(seed)
    samples: list[float] = []
    for _ in range(n_boot):
        hits = 0
        for _ in range(n):
            index = rng.randrange(n)
            hits += correct_b[index] - correct_a[index]
        samples.append(hits / n)
    samples.sort()
    return delta, _percentile(samples, alpha / 2), _percentile(samples, 1 - alpha / 2)


def mcnemar_p(correct_a: list[int], correct_b: list[int]) -> float:
    """精确 McNemar：b = 仅候选项对，c = 仅基座对；b+c=0 时 p=1.0。"""
    if len(correct_a) != len(correct_b):
        raise ApiError("TL-4001", "McNemar 需要等长逐题结果", {})
    b = sum(1 for a, b_val in zip(correct_a, correct_b) if a == 0 and b_val == 1)
    c = sum(1 for a, b_val in zip(correct_a, correct_b) if a == 1 and b_val == 0)
    n = b + c
    if n == 0:
        return 1.0
    k = min(b, c)
    tail = sum(comb(n, i) for i in range(k + 1)) / (2**n)
    return round(min(1.0, 2 * tail), 6)


def conclusion_of(ci_low: float, ci_high: float) -> str:
    if ci_low > 0:
        return "IMPROVED"
    if ci_high < 0:
        return "REGRESSED"
    return "INCONCLUSIVE"


def _typed_value(obj: dict | None, name: str, spec: dict, definition: dict | None = None) -> tuple[str, object]:
    """字段取值 + 类型标签；缺失或类型非法统一记 `<invalid>`，不与合法 `null` 混同。"""
    if not isinstance(obj, dict) or name not in obj:
        return "invalid", INVALID
    value = normalize_payload(obj, definition)[name]
    raw = obj.get(name)
    if spec["type"] == "boolean":
        if not isinstance(raw, bool):
            return "invalid", INVALID
        return "bool", value
    if raw is not None and not isinstance(raw, str):
        return "invalid", INVALID
    return ("null", None) if value is None else ("str", value)


def field_scores(golds: list[dict], preds: list[dict | None], definition: dict | None = None) -> dict[str, float]:
    """单字段加权 F1（null 视为一个取值；缺失/类型非法的字段记 `<invalid>`，不会因 gold 为 null 而得分）。"""
    scores: dict[str, float] = {}
    for spec in definition_fields(definition):
        name = spec["name"]
        gold_values = [_typed_value(gold, name, spec, definition) for gold in golds]
        pred_values = [_typed_value(pred, name, spec, definition) for pred in preds]
        total, weighted = 0, 0.0
        for value in set(gold_values):
            support = gold_values.count(value)
            tp = sum(1 for g, p in zip(gold_values, pred_values) if g == value and p == value)
            predicted = pred_values.count(value)
            precision = tp / predicted if predicted else 0.0
            recall = tp / support if support else 0.0
            f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
            weighted += f1 * support
            total += support
        scores[name] = round(weighted / total, 4) if total else 0.0
    return scores


def _reason(conclusion: str, delta: float, ci_low: float, ci_high: float, groups: int, mismatch: int) -> str:
    if conclusion == "IMPROVED":
        reason = f"置信区间下界 {ci_low:.3f} > 0，候选优于基线（Δ={delta:+.3f}）"
    elif conclusion == "REGRESSED":
        reason = f"置信区间上界 {ci_high:.3f} < 0，候选劣于基线（Δ={delta:+.3f}）"
    elif mismatch == 0:
        reason = "两路逐题结果完全一致，差值为 0，未观测到显著差异"
    else:
        reason = f"置信区间跨零（[{ci_low:.3f}, {ci_high:.3f}]），未观测到显著差异"
    if groups < MIN_INDEPENDENT_GROUPS:
        reason += f"；独立样本组仅 {groups} 组，样本不足，结论仅供参考"
    return reason


def evaluate(
    items: list[dict],
    n_boot: int = 1000,
    seed: int = 42,
    definition: dict | None = None,
) -> dict:
    """对逐题结果做全量计算；缺样本时拒绝出结论（denominator 恒等）。"""
    if not items:
        raise ApiError("TL-4001", "评测样本为空", {})
    if n_boot < MIN_BOOT:
        raise ApiError("TL-4001", f"n_boot 必须 ≥ {MIN_BOOT}", {"n_boot": n_boot})

    sample_ids = [item["sample_id"] for item in items]
    duplicated = sorted({sid for sid in sample_ids if sample_ids.count(sid) > 1})
    if duplicated:
        raise ApiError("TL-4001", "逐题结果存在重复 sample_id", {"duplicated": duplicated[:10]})

    missing = [
        item["sample_id"]
        for item in items
        if (item.get("raw_a") is None and not item.get("timeout_a"))
        or (item.get("raw_b") is None and not item.get("timeout_b"))
    ]
    if missing:
        raise ApiError("TL-5001", "结果条数少于样本数，补齐前不得出结论", {"missing_sample_ids": missing})

    results_a = [classify(item.get("raw_a"), item["gold"], bool(item.get("timeout_a")), definition) for item in items]
    results_b = [classify(item.get("raw_b"), item["gold"], bool(item.get("timeout_b")), definition) for item in items]
    correct_a = [res["correct"] for res in results_a]
    correct_b = [res["correct"] for res in results_b]

    delta, ci_low, ci_high = bootstrap_ci(correct_a, correct_b, n_boot=n_boot, seed=seed)
    # 先按入库精度取整，再判定结论：避免展示 0.0000 却判 IMPROVED 的自相矛盾
    em_delta = round(delta, 4)
    ci_low_r, ci_high_r = round(ci_low, 4), round(ci_high, 4)
    conclusion = conclusion_of(ci_low_r, ci_high_r)
    groups = len({item.get("group_id") or item["sample_id"] for item in items})

    error_counts = {"a": {tag: 0 for tag in MISMATCH_TAGS}, "b": {tag: 0 for tag in MISMATCH_TAGS}}
    for result, side in [(res, "a") for res in results_a] + [(res, "b") for res in results_b]:
        if result["error_tag"]:
            error_counts[side][result["error_tag"]] += 1

    mismatch_by_tag = {tag: 0 for tag in MISMATCH_TAGS}
    mismatch = 0
    for a_res, b_res in zip(results_a, results_b):
        if a_res["correct"] == b_res["correct"]:
            continue
        mismatch += 1
        failed = a_res if a_res["correct"] == 0 else b_res
        mismatch_by_tag[failed["error_tag"]] += 1

    golds = [item["gold"] for item in items]
    f1_a = field_scores(golds, [res["parsed"] for res in results_a], definition)
    f1_b = field_scores(golds, [res["parsed"] for res in results_b], definition)

    enriched = []
    for item, a_res, b_res in zip(items, results_a, results_b):
        enriched.append(
            {
                **item,
                "parsed_a": a_res["parsed"],
                "parsed_b": b_res["parsed"],
                "correct_a": a_res["correct"],
                "correct_b": b_res["correct"],
                "error_tag_a": a_res["error_tag"],
                "error_tag_b": b_res["error_tag"],
                "detail_a": a_res["detail"],
                "detail_b": b_res["detail"],
                "warning_a": a_res["warning"],
                "warning_b": b_res["warning"],
            }
        )

    return {
        "n_samples": len(items),
        "independent_groups": groups,
        "schema_pass_rate_a": round(sum(schema_passed(res) for res in results_a) / len(items), 4),
        "schema_pass_rate_b": round(sum(schema_passed(res) for res in results_b) / len(items), 4),
        "em_a": round(sum(correct_a) / len(items), 4),
        "em_b": round(sum(correct_b) / len(items), 4),
        "em_delta": em_delta,
        "ci_low": ci_low_r,
        "ci_high": ci_high_r,
        "mcnemar_p": mcnemar_p(correct_a, correct_b),
        "macro_f1_a": round(sum(f1_a.values()) / len(f1_a), 4) if f1_a else 0.0,
        "macro_f1_b": round(sum(f1_b.values()) / len(f1_b), 4) if f1_b else 0.0,
        "field_f1_a": f1_a,
        "field_f1_b": f1_b,
        "bootstrap": {"n_boot": n_boot, "seed": seed, "unit": "question"},
        "conclusion": conclusion,
        "conclusion_reason": _reason(conclusion, em_delta, ci_low_r, ci_high_r, groups, mismatch),
        "error_counts": error_counts,
        "mismatch_count": mismatch,
        "mismatch_by_tag": mismatch_by_tag,
        "items": enriched,
    }
