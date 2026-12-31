import json
from pathlib import Path

import pytest

from backend.db import init_db
from evals import compare
from test_eval_compare import make_frozen, write_config, write_responses

API = "/api/v1"


def varied_candidate(frozen: Path) -> list[dict]:
    rows = []
    for index, line in enumerate(frozen.read_text(encoding="utf-8").splitlines()):
        sample = json.loads(line)
        payload = sample["gold"]
        if index == 0:
            raw = "抱歉，我无法判断"
        elif index == 1:
            raw = json.dumps({k: v for k, v in payload.items() if k != "refund_request"}, ensure_ascii=False)
        elif index == 2:
            raw = json.dumps({**payload, "issue_type": "售后"}, ensure_ascii=False)
        elif index == 3:
            raw = json.dumps(
                {**payload, "issue_type": payload["product_category"], "product_category": payload["issue_type"]},
                ensure_ascii=False,
            )
        else:
            raw = json.dumps(payload, ensure_ascii=False)
        rows.append({"sample_id": sample["sample_id"], "raw": raw, "latency_ms": 20})
    return rows


def correct_responses(frozen: Path) -> list[dict]:
    rows = []
    for line in frozen.read_text(encoding="utf-8").splitlines():
        sample = json.loads(line)
        rows.append(
            {"sample_id": sample["sample_id"], "raw": json.dumps(sample["gold"], ensure_ascii=False), "latency_ms": 10}
        )
    return rows


@pytest.fixture(scope="module")
def eval_run(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("api")
    frozen = make_frozen(tmp_path)
    base = write_responses(tmp_path / "base.jsonl", correct_responses(frozen))
    cand = write_responses(tmp_path / "cand.jsonl", varied_candidate(frozen))
    config = write_config(tmp_path, frozen, base, cand, exp_id="exp_api")
    conn = init_db()
    try:
        summary = compare.run(config, conn=conn)
    finally:
        conn.close()
    frozen.chmod(0o666)
    return summary


def test_list_and_summary(client, eval_run):
    formal_only = client.get(f"{API}/evals", params={"limit": 5})
    assert formal_only.status_code == 200
    assert all(item["eval_run_id"] != eval_run["eval_run_id"] for item in formal_only.json()["items"])

    listed = client.get(f"{API}/evals", params={"limit": 5, "include_replay": "true"})
    assert listed.status_code == 200
    assert any(item["eval_run_id"] == eval_run["eval_run_id"] for item in listed.json()["items"])

    detail = client.get(f"{API}/evals/{eval_run['eval_run_id']}")
    assert detail.status_code == 200
    body = detail.json()
    assert body["conclusion"] == "REGRESSED"
    assert body["metrics"]["em_delta"] == -0.5
    assert body["n_samples"] == 8
    assert body["backend"] == "replay"
    assert body["formal"] is False
    assert body["error_counts"]["b"]["INVALID_JSON"] == 1
    assert "confidence" not in body  # 结论只认区间字段，不额外造概念


def test_items_only_mismatch_and_tag_grouping(client, eval_run):
    all_items = client.get(f"{API}/evals/{eval_run['eval_run_id']}/items").json()
    assert all_items["total"] == 8
    assert all_items["mismatch_count"] == 4

    mismatch = client.get(
        f"{API}/evals/{eval_run['eval_run_id']}/items", params={"only_mismatch": "true"}
    ).json()
    assert mismatch["total"] == 4
    assert sum(mismatch["mismatch_by_tag"].values()) == mismatch["mismatch_count"]
    assert {"INVALID_JSON", "MISSING_FIELD", "ENUM_OUT", "VALUE_SHIFT"} <= set(mismatch["mismatch_by_tag"])
    assert all(mismatch["mismatch_by_tag"][tag] == 1 for tag in ("INVALID_JSON", "MISSING_FIELD", "ENUM_OUT", "VALUE_SHIFT"))
    assert mismatch["mismatch_by_tag"]["TIMEOUT"] == 0

    enum_only = client.get(
        f"{API}/evals/{eval_run['eval_run_id']}/items",
        params={"only_mismatch": "true", "error_tag": "ENUM_OUT"},
    ).json()
    assert enum_only["total"] == 1
    assert enum_only["items"][0]["error_tag_b"] == "ENUM_OUT"


def test_items_reject_bad_params(client, eval_run):
    bad_tag = client.get(f"{API}/evals/{eval_run['eval_run_id']}/items", params={"error_tag": "UNKNOWN"})
    assert bad_tag.status_code == 400
    assert bad_tag.json()["code"] == "TL-4001"

    bad_page = client.get(f"{API}/evals/{eval_run['eval_run_id']}/items", params={"page": 0})
    assert bad_page.status_code == 400


def test_missing_eval_run(client):
    resp = client.get(f"{API}/evals/ev_not_exists")
    assert resp.status_code == 404
    assert resp.json()["code"] == "TL-4041"
