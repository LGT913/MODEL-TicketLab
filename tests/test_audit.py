import json

from backend.config import CUTOFF_LEN
from tests.conftest import make_payload
from worker.data import audit_file, audit_rows


def _rows(count: int, text_prefix: str) -> list[dict]:
    rows = []
    for i in range(count):
        row = make_payload(f"{text_prefix} 第 {i} 条工单")
        row["_line"] = i + 1
        rows.append(row)
    return rows


def test_audit_clean_dataset_has_no_hard_errors():
    result = audit_rows(_rows(3, "干净工单"))
    assert result.hard_errors == []
    assert result.schema_error_count == 0
    assert result.dup_rate == 0.0


def test_audit_invalid_output_counts_hard_error():
    rows = _rows(2, "坏输出")
    rows[0]["output"] = "{not json}"
    result = audit_rows(rows)
    assert result.schema_error_count == 1
    assert result.hard_errors[0]["code"] == "VR-03"


def test_audit_invalid_enum_counts_hard_error():
    rows = _rows(1, "非法枚举")
    payload = {"issue_type": "退货", "order_id": None, "sentiment": "angry", "refund_request": "yes", "product_category": None}
    rows[0]["output"] = json.dumps(payload, ensure_ascii=False)
    result = audit_rows(rows)
    codes = {e["code"] for e in result.hard_errors}
    # 目标 profile 驱动的错误码：枚举越界 VR-04、布尔类型错 VR-05
    assert {"VR-04", "VR-05"} <= codes


def test_audit_missing_required_and_extra_field_are_vr03():
    rows = _rows(2, "结构错误")
    rows[0]["output"] = json.dumps({"issue_type": "退款", "sentiment": "positive"}, ensure_ascii=False)
    rows[1]["output"] = json.dumps(
        {"issue_type": "退款", "sentiment": "positive", "refund_request": True, "extra": 1}, ensure_ascii=False
    )
    result = audit_rows(rows)
    codes = {e["code"] for e in result.hard_errors}
    assert "VR-03" in codes
    assert result.schema_error_count >= 2


def test_audit_truncate_ratio_escalates_to_hard_error():
    long_text = "客户" * (CUTOFF_LEN + 10)
    rows = [make_payload(long_text) for _ in range(3)]
    for i, row in enumerate(rows, start=1):
        row["_line"] = i
    result = audit_rows(rows)
    assert result.truncate_ratio > 0.2
    assert any(e["code"] == "VR-06" for e in result.hard_errors)


def test_audit_duplicate_rate_is_soft_warning():
    rows = [make_payload("同一句话重复出现") for _ in range(4)]
    for i, row in enumerate(rows, start=1):
        row["_line"] = i
    result = audit_rows(rows)
    assert result.dup_rate > 0.5
    assert any(w["code"] == "VR-07" for w in result.warnings)
    assert result.hard_errors == []


def test_audit_detects_leak_against_frozen_set(tmp_path):
    frozen = tmp_path / "test_frozen.jsonl"
    frozen.write_text(
        json.dumps({"sample_id": "s1", "input": "订单一直没到我要退款", "gold": {}}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    data = tmp_path / "data.jsonl"
    row = make_payload("订单一直没到我要退款")
    data.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")

    result = audit_file(data, splits_dir=tmp_path)
    assert result.leak_count == 1
    assert any(e["code"] == "VR-09" for e in result.hard_errors)


def test_leak_line_number_matches_original_file(tmp_path):
    frozen = tmp_path / "test_frozen.jsonl"
    frozen.write_text(
        json.dumps({"sample_id": "s1", "input": "订单一直没到我要退款", "gold": {}}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    broken = {"instruction": "你是客服工单信息抽取助手", "input": "", "output": "{}"}
    leak = make_payload("订单一直没到我要退款")
    data = tmp_path / "data.jsonl"
    data.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in (broken, leak)) + "\n",
        encoding="utf-8",
    )

    result = audit_file(data, splits_dir=tmp_path)
    leak_entry = next(e for e in result.hard_errors if e["code"] == "VR-09" and "line" in e)
    assert leak_entry["line"] == 2


def test_dup_rate_uses_valid_rows_as_denominator():
    rows = [make_payload("同一句话重复出现") for _ in range(2)]
    rows.append({"instruction": "", "input": "", "output": "", "_line": 3})
    for i, row in enumerate(rows, start=1):
        row["_line"] = i
    result = audit_rows(rows)
    assert result.dup_rate == 0.5
    assert result.schema_error_count == 1
