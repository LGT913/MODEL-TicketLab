import json

import pytest

from backend.errors import ApiError
from evals.metrics import (
    bootstrap_ci,
    classify,
    conclusion_of,
    evaluate,
    mcnemar_p,
    schema_passed,
)


def gold() -> dict:
    return {
        "issue_type": "物流",
        "order_id": "SF1234567890",
        "sentiment": "negative",
        "refund_request": True,
        "product_category": "耳机",
    }


def dump(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False)


def test_correct_after_normalization():
    result = classify(dump({"issue_type": "物流", "order_id": " sf1234567890 ", "sentiment": "negative",
                            "refund_request": True, "product_category": " 耳机 "}), gold())
    assert result["correct"] == 1
    assert result["error_tag"] is None


def test_invalid_json_boundary():
    for raw in ("", "  ", "抱歉我无法判断", "[1,2,3]", "{not json}"):
        result = classify(raw, gold())
        assert result["correct"] == 0
        assert result["error_tag"] == "INVALID_JSON"
        assert not schema_passed(result)


def test_missing_field():
    payload = gold()
    payload.pop("refund_request")
    result = classify(dump(payload), gold())
    assert result["error_tag"] == "MISSING_FIELD"
    assert result["detail"]["missing"] == ["refund_request"]


def test_enum_out():
    result = classify(dump({**gold(), "issue_type": "售后"}), gold())
    assert result["error_tag"] == "ENUM_OUT"


def test_value_shift_by_swap():
    gold_payload = {"issue_type": "物流", "order_id": None, "sentiment": "negative",
                    "refund_request": False, "product_category": "退款"}
    shifted = {"issue_type": "退款", "order_id": None, "sentiment": "negative",
               "refund_request": False, "product_category": "物流"}
    result = classify(dump(shifted), gold_payload)
    assert result["error_tag"] == "VALUE_SHIFT"
    assert result["detail"]["kind"] == "shift"
    assert ["issue_type", "product_category"] in result["detail"]["pairs"]


def test_wrong_value_keeps_four_tags_invariant():
    result = classify(dump({**gold(), "sentiment": "neutral"}), gold())
    assert result["error_tag"] == "VALUE_SHIFT"
    assert result["detail"]["kind"] == "wrong_value"
    assert schema_passed(result)


def test_extra_field_is_rejected():
    """07 §1.2：extra_fields=reject 下多余字段是 Schema 错误，不再「忽略并记 warning」。"""
    result = classify(dump({**gold(), "extra": 1}), gold())
    assert result["correct"] == 0
    assert result["error_tag"] == "ENUM_OUT"
    assert not schema_passed(result)


def test_bootstrap_ci_boundaries():
    delta, low, high = bootstrap_ci([0] * 200, [0] * 200, n_boot=200, seed=42)
    assert (delta, low, high) == (0.0, 0.0, 0.0)
    delta, low, high = bootstrap_ci([0] * 200, [1] * 200, n_boot=200, seed=42)
    assert (delta, low, high) == (1.0, 1.0, 1.0)
    with pytest.raises(ApiError):
        bootstrap_ci([], [], n_boot=10)
    with pytest.raises(ApiError):
        bootstrap_ci([1], [1, 0], n_boot=10)


def test_mcnemar_degenerate_and_exact():
    assert mcnemar_p([1, 0, 1], [1, 0, 1]) == 1.0
    assert mcnemar_p([1, 1, 0, 0], [1, 1, 1, 0]) == 1.0
    p = mcnemar_p([0] * 46 + [1] * 10, [1] * 46 + [0] * 10)
    assert p < 0.001


def test_conclusion_boundaries():
    assert conclusion_of(0.001, 0.2) == "IMPROVED"
    assert conclusion_of(-0.2, -0.001) == "REGRESSED"
    assert conclusion_of(0.0, 0.2) == "INCONCLUSIVE"
    assert conclusion_of(-0.2, 0.0) == "INCONCLUSIVE"
    assert conclusion_of(-0.1, 0.1) == "INCONCLUSIVE"


def make_items(n: int = 40):
    items = []
    for index in range(n):
        payload = {"issue_type": "物流", "order_id": None, "sentiment": "negative",
                   "refund_request": bool(index % 2), "product_category": "耳机"}
        items.append(
            {
                "sample_id": f"s_{index:03d}",
                "group_id": f"g_{index % 7}",
                "input": f"样本 {index}",
                "gold": payload,
                "raw_a": dump(payload) if index % 3 else "抱歉，无法判断",
                "raw_b": dump(payload) if index % 2 == 0 else "抱歉，无法判断",
            }
        )
    return items


def test_evaluate_invariants():
    metrics = evaluate(make_items(), n_boot=200, seed=42)
    assert metrics["n_samples"] == 40
    assert metrics["independent_groups"] == 7
    assert metrics["mismatch_count"] > 0
    assert sum(metrics["mismatch_by_tag"].values()) == metrics["mismatch_count"]
    assert 0 <= metrics["em_a"] <= 1 and 0 <= metrics["em_b"] <= 1
    assert metrics["conclusion"] in ("IMPROVED", "REGRESSED", "INCONCLUSIVE")
    assert "样本不足" in metrics["conclusion_reason"]
    assert len(metrics["items"]) == 40
    assert metrics["items"][0]["parsed_a"] is not None or metrics["items"][0]["error_tag_a"]


def test_evaluate_identity_has_zero_delta():
    items = make_items()
    for item in items:
        item["raw_b"] = item["raw_a"]
    metrics = evaluate(items, n_boot=200, seed=42)
    assert metrics["em_delta"] == 0
    assert metrics["mcnemar_p"] == 1.0
    assert metrics["mismatch_count"] == 0
    assert metrics["conclusion"] == "INCONCLUSIVE"
    assert "完全一致" in metrics["conclusion_reason"]


def test_evaluate_rejects_missing_response():
    items = make_items()
    items[3]["raw_a"] = None
    with pytest.raises(ApiError) as exc:
        evaluate(items, n_boot=200)
    assert exc.value.code == "TL-5001"
    assert items[3]["sample_id"] in exc.value.detail["missing_sample_ids"]


def test_evaluate_timeout_counts_as_wrong_not_missing():
    items = make_items()
    items[0]["raw_b"] = None
    items[0]["timeout_b"] = True
    metrics = evaluate(items, n_boot=200, seed=42)
    assert metrics["items"][0]["correct_b"] == 0
    assert metrics["items"][0]["error_tag_b"] == "TIMEOUT"
    assert metrics["error_counts"]["b"]["TIMEOUT"] == 1
    assert sum(metrics["mismatch_by_tag"].values()) == metrics["mismatch_count"]


def test_evaluate_rejects_small_bootstrap_and_duplicate_ids():
    with pytest.raises(ApiError) as exc:
        evaluate(make_items(), n_boot=1)
    assert exc.value.code == "TL-4001"

    items = make_items()
    items[1]["sample_id"] = items[0]["sample_id"]
    with pytest.raises(ApiError) as exc:
        evaluate(items, n_boot=200)
    assert exc.value.code == "TL-4001"
    assert exc.value.detail["duplicated"]


def test_nan_literal_is_invalid_json():
    raw = '{"issue_type":"物流","order_id":null,"sentiment":"negative","refund_request":true,' \
          '"product_category":NaN}'
    result = classify(raw, gold())
    assert result["error_tag"] == "INVALID_JSON"


def test_shift_with_enum_out_is_not_schema_passed():
    gold_payload = {"issue_type": "退款", "order_id": None, "sentiment": "negative",
                    "refund_request": False, "product_category": "negative"}
    # 值互换后 issue_type / sentiment 落到非法枚举：主标签仍是 VALUE_SHIFT，但 schema 不合规
    shifted = {"issue_type": "negative", "order_id": None, "sentiment": "退款",
               "refund_request": False, "product_category": "negative"}
    result = classify(dump(shifted), gold_payload)
    assert result["error_tag"] == "VALUE_SHIFT"
    assert result["detail"]["problems"]
    assert schema_passed(result) is False


def test_missing_field_does_not_score_field_f1():
    items = [
        {
            "sample_id": "s_1",
            "group_id": "g_1",
            "input": "x",
            "gold": {"issue_type": "物流", "order_id": None, "sentiment": "negative",
                     "refund_request": False, "product_category": None},
            "raw_a": dump({"issue_type": "物流", "sentiment": "negative",
                           "refund_request": False, "product_category": None}),
            "raw_b": dump({"issue_type": "物流", "order_id": None, "sentiment": "negative",
                           "refund_request": False, "product_category": None}),
        }
    ]
    metrics = evaluate(items, n_boot=200, seed=42)
    # 缺 order_id 不应因为 gold 为 null 而拿到该字段分
    assert metrics["field_f1_a"]["order_id"] == 0.0
    assert metrics["field_f1_b"]["order_id"] == 1.0
