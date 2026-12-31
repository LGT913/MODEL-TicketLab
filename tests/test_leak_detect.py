import json
from pathlib import Path

from worker.split import leak_report, verify_split_dir


def row(sample_id: str, text: str, source: str | None = None) -> dict:
    payload = {
        "sample_id": sample_id,
        "input": text,
        "gold": {
            "issue_type": "物流",
            "order_id": None,
            "sentiment": "negative",
            "refund_request": False,
            "product_category": "耳机",
        },
    }
    if source:
        payload["source_id"] = source
    return payload


BASE = "客户：我12号下单的蓝牙耳机到现在还没到，物流三天没更新，请帮我查一下订单状态并回复我"


def test_clean_split_has_no_leak():
    splits = {
        "train": [row("s_t1", "客户：发票抬头需要改成公司名称，请重开一张电子发票给我")],
        "val": [row("s_v1", "客户：账号登录提示异常，收不到验证码，请协助恢复账号")],
        "test": [row("s_x1", BASE)],
    }
    assert leak_report(splits) == []


def test_near_duplicate_across_sets_is_lk01():
    splits = {
        "train": [row("s_t1", BASE + "！")],
        "val": [],
        "test": [row("s_x1", BASE)],
    }
    findings = leak_report(splits)
    assert [item["code"] for item in findings] == ["LK-01"]
    assert findings[0]["sample_id"] == "s_t1"


def test_shared_source_id_is_lk02():
    splits = {
        "train": [row("s_t1", "客户：订单 SF1000000001 的椅子需要开发票，请发电子版给我", "src_7")],
        "val": [row("s_v1", "客户：订单 SF1000000002 的台灯需要开发票，请发电子版给我", "src_8")],
        "test": [row("s_x1", "客户：订单 SF1000000003 的键盘需要开发票，请发电子版给我", "src_7")],
    }
    codes = sorted({(item["code"], item["sample_id"]) for item in leak_report(splits)})
    assert ("LK-02", "s_t1") in codes


def test_verify_split_dir_reports_findings(tmp_path):
    for name, rows in {
        "train": [row("s_t1", BASE + "！")],
        "val": [],
        "test": [row("s_x1", BASE)],
    }.items():
        path = tmp_path / f"{name}.jsonl"
        path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    result = verify_split_dir(tmp_path)
    assert result["ok"] is False
    assert result["findings"][0]["code"] == "LK-01"
