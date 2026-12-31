"""产物查询（06 §3.8）与双路预览（06 §3.13）的接口契约。"""

import json
import time
import uuid

from backend.api import preview
from backend.db import connect
from tests.conftest import API, PROFILE, make_payload, upload


def _approved_dataset(client, name: str) -> str:
    resp = upload(client, [make_payload(f"{name} 的一行数据")], filename=f"{name}.jsonl")
    assert resp.status_code == 201, resp.text
    dataset_id = resp.json()["dataset_id"]
    approved = client.post(f"{API}/datasets/{dataset_id}/approve", json={"approved": True, "confirmed": True})
    assert approved.status_code == 200, approved.text
    return dataset_id


def _job(client, dataset_id: str) -> dict:
    resp = client.post(
        f"{API}/jobs",
        json={"profile_id": PROFILE["profile_id"], "dataset_id": dataset_id, "recipe_id": "rc_base_qv"},
        headers={"Idempotency-Key": uuid.uuid4().hex},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def _fake_side(results: dict):
    def runner(spec, system, text, max_new_tokens):
        return results[spec["model"]]

    return runner


# ---------------------------------------------------------------- 产物


def test_artifacts_listing_skips_deleted(client):
    job = _job(client, _approved_dataset(client, "产物"))
    conn = connect()
    try:
        for kind, deleted in (("ADAPTER", 0), ("GGUF", 1)):
            conn.execute(
                "INSERT INTO artifact (artifact_id, job_id, kind, path, sha256, size_bytes, meta_json, is_deleted, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    f"art_{uuid.uuid4().hex[:12]}",
                    job["job_id"],
                    kind,
                    f"artifacts/{job['job_id']}/adapter",
                    "ab" * 32,
                    1024,
                    json.dumps({"note": kind}),
                    deleted,
                    "2026-12-31T00:00:00+00:00",
                ),
            )
        conn.commit()
    finally:
        conn.close()

    resp = client.get(f"{API}/jobs/{job['job_id']}/artifacts")
    assert resp.status_code == 200
    body = resp.json()
    assert body["total"] == 1
    item = body["items"][0]
    assert item["kind"] == "ADAPTER"
    assert item["sha256"] == "ab" * 32
    assert item["meta"] == {"note": "ADAPTER"}

    missing = client.get(f"{API}/jobs/job_not_exist/artifacts")
    assert missing.status_code == 404
    assert missing.json()["code"] == "TL-4041"

    release = client.get(f"{API}/jobs/{job['job_id']}/release")
    assert release.status_code == 200
    assert release.json()["release_state"] == "NOT_REQUESTED"
    assert release.json()["artifacts"] == []


# ---------------------------------------------------------------- 预览


def test_preview_validates_input(client):
    empty = client.post(f"{API}/preview/compare", json={"input_text": "  "})
    assert empty.status_code == 400 and empty.json()["code"] == "TL-4001"

    long = client.post(f"{API}/preview/compare", json={"input_text": "字" * 2001})
    assert long.status_code == 400 and long.json()["code"] == "TL-4001"

    no_profile = client.post(
        f"{API}/preview/compare",
        json={"input_text": "你好", "baseline": {"type": "ollama", "model": "a"}, "candidate": {"type": "ollama", "model": "b"}},
    )
    assert no_profile.status_code == 400
    assert no_profile.json()["code"] == "TL-4001"

    bad_type = client.post(
        f"{API}/preview/compare",
        json={"input_text": "你好", **PROFILE, "baseline": {"type": "http", "model": "a"}, "candidate": {"type": "ollama", "model": "b"}},
    )
    assert bad_type.status_code == 400
    assert bad_type.json()["code"] == "TL-4001"


def test_preview_uses_job_snapshot_and_reports_diff(client, monkeypatch):
    job = _job(client, _approved_dataset(client, "预览"))
    good = {"issue_type": "退款", "order_id": "AB12345678", "sentiment": "negative", "refund_request": True, "product_category": "家电"}
    other = {**good, "issue_type": "物流", "sentiment": "neutral"}
    monkeypatch.setattr(
        preview,
        "_run_side",
        _fake_side(
            {
                "base": {"raw": json.dumps(good, ensure_ascii=False), "error": "", "timed_out": False, "latency_ms": 12},
                "lora": {"raw": json.dumps(other, ensure_ascii=False), "error": "", "timed_out": False, "latency_ms": 30},
            }
        ),
    )

    resp = client.post(
        f"{API}/preview/compare",
        json={
            "job_id": job["job_id"],
            "input_text": "退款什么时候到账",
            "baseline": {"type": "ollama", "model": "base"},
            "candidate": {"type": "ollama", "model": "lora"},
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["baseline"]["schema_ok"] is True
    assert body["candidate"]["parsed"]["issue_type"] == "物流"
    assert body["diff"]["changed_fields"] == ["issue_type", "sentiment"]
    assert body["profile"]["profile_id"] == PROFILE["profile_id"]
    assert body["profile"]["definition_sha256"] == job["definition_sha256"]


def test_preview_rejects_snapshot_mismatch(client):
    job = _job(client, _approved_dataset(client, "快照不一致"))
    conn = connect()
    try:
        conn.execute("UPDATE job SET definition_sha256 = ? WHERE job_id = ?", ("deadbeef", job["job_id"]))
        conn.commit()
    finally:
        conn.close()
    resp = client.post(
        f"{API}/preview/compare",
        json={
            "job_id": job["job_id"],
            "input_text": "快照不一致",
            "baseline": {"type": "ollama", "model": "base"},
            "candidate": {"type": "ollama", "model": "lora"},
        },
    )
    assert resp.status_code == 409
    assert resp.json()["code"] == "TL-4093"
    assert resp.json()["detail"]["reason"] == "PROFILE_SNAPSHOT_MISMATCH"


def test_preview_keeps_going_when_one_side_fails(client, monkeypatch):
    good = {"issue_type": "退款", "order_id": None, "sentiment": "negative", "refund_request": True, "product_category": None}
    monkeypatch.setattr(
        preview,
        "_run_side",
        _fake_side(
            {
                "base": {"raw": "not json", "error": "", "timed_out": False, "latency_ms": 5},
                "lora": {"raw": json.dumps(good, ensure_ascii=False), "error": "", "timed_out": False, "latency_ms": 8},
            }
        ),
    )
    resp = client.post(
        f"{API}/preview/compare",
        json={
            "input_text": "你们几点下班",
            **PROFILE,
            "baseline": {"type": "ollama", "model": "base"},
            "candidate": {"type": "ollama", "model": "lora"},
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["baseline"]["error"] == "INVALID_JSON"
    assert body["baseline"]["schema_ok"] is False
    assert body["candidate"]["schema_ok"] is True
    # 一侧不可解析时是"无法比较"，不是"无差异"
    assert body["diff"]["comparable"] is False
    assert body["diff"]["changed_fields"] is None


def test_preview_both_timeout_is_504(client, monkeypatch):
    timeout = {"raw": None, "error": "TIMEOUT", "timed_out": True, "latency_ms": 60001}
    monkeypatch.setattr(preview, "_run_side", _fake_side({"base": timeout, "lora": timeout}))
    resp = client.post(
        f"{API}/preview/compare",
        json={
            "input_text": "超时测试",
            **PROFILE,
            "baseline": {"type": "ollama", "model": "base"},
            "candidate": {"type": "ollama", "model": "lora"},
        },
    )
    assert resp.status_code == 504
    assert resp.json()["code"] == "TL-5041"


def test_preview_rejects_non_string_input(client):
    number = client.post(
        f"{API}/preview/compare",
        json={
            "input_text": 123,
            **PROFILE,
            "baseline": {"type": "ollama", "model": "base"},
            "candidate": {"type": "ollama", "model": "lora"},
        },
    )
    assert number.status_code == 400 and number.json()["code"] == "TL-4001"

    over = client.post(
        f"{API}/preview/compare",
        json={
            "input_text": "  " + "字" * 2000 + "  ",
            **PROFILE,
            "baseline": {"type": "ollama", "model": "base"},
            "candidate": {"type": "ollama", "model": "lora"},
        },
    )
    assert over.status_code == 400 and over.json()["code"] == "TL-4001"


def test_preview_strict_json_and_type_aware_diff(client, monkeypatch):
    # 布尔与整数在 Python 里相等，但 JSON 里不同；缺字段与显式 null 也不同
    left = {"issue_type": "退款", "order_id": None, "sentiment": "negative", "refund_request": True, "product_category": None}
    right = {"issue_type": "退款", "sentiment": "negative", "refund_request": 1, "product_category": None}
    monkeypatch.setattr(
        preview,
        "_run_side",
        _fake_side(
            {
                "base": {"raw": json.dumps(left, ensure_ascii=False), "error": "", "timed_out": False, "latency_ms": 3},
                "lora": {"raw": json.dumps(right, ensure_ascii=False), "error": "", "timed_out": False, "latency_ms": 4},
            }
        ),
    )
    resp = client.post(
        f"{API}/preview/compare",
        json={
            "input_text": "类型差异",
            **PROFILE,
            "baseline": {"type": "ollama", "model": "base"},
            "candidate": {"type": "ollama", "model": "lora"},
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["diff"]["comparable"] is True
    assert body["diff"]["changed_fields"] == ["order_id", "refund_request"]
    # 严格 JSON：NaN 不是合法 JSON，不能让它在响应序列化时才炸
    assert preview._parse('{"x": NaN}') == (None, "INVALID_JSON")


def test_preview_diff_not_comparable_when_one_side_unparsed(client, monkeypatch):
    good = {"issue_type": "退款", "order_id": None, "sentiment": "negative", "refund_request": True, "product_category": None}
    monkeypatch.setattr(
        preview,
        "_run_side",
        _fake_side(
            {
                "base": {"raw": "not json", "error": "", "timed_out": False, "latency_ms": 5},
                "lora": {"raw": json.dumps(good, ensure_ascii=False), "error": "", "timed_out": False, "latency_ms": 8},
            }
        ),
    )
    resp = client.post(
        f"{API}/preview/compare",
        json={
            "input_text": "一侧不可解析",
            **PROFILE,
            "baseline": {"type": "ollama", "model": "base"},
            "candidate": {"type": "ollama", "model": "lora"},
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["diff"] == {"changed_fields": None, "comparable": False}
    assert body["baseline"]["parsed"] is None


def test_preview_peft_paths_are_confined(client):
    def post(candidate: dict):
        return client.post(
            f"{API}/preview/compare",
            json={
                "input_text": "路径边界",
                **PROFILE,
                "baseline": {"type": "ollama", "model": "base"},
                "candidate": candidate,
            },
        )

    escaped = post({"type": "peft", "model": "../../../etc"})
    assert escaped.status_code == 400 and escaped.json()["code"] == "TL-4001"

    unregistered = post({"type": "peft", "model": "some-random/hf-model"})
    assert unregistered.status_code == 400 and unregistered.json()["code"] == "TL-4001"

    # 路径在 data/ 内但目录不存在：不许让 transformers 去猜一个远程仓库
    missing_dir = post({"type": "peft", "model": "./models/qwen-not-exist"})
    assert missing_dir.status_code == 400 and missing_dir.json()["code"] == "TL-4001"

    bad_adapter = post({"type": "peft", "model": "Qwen/Qwen2.5-1.5B-Instruct", "adapter": "../../secret"})
    assert bad_adapter.status_code == 400 and bad_adapter.json()["code"] == "TL-4001"

    missing_adapter = post({"type": "peft", "model": "Qwen/Qwen2.5-1.5B-Instruct", "adapter": "artifacts/none/adapter"})
    assert missing_adapter.status_code == 400 and missing_adapter.json()["code"] == "TL-4001"


def test_preview_side_deadline(client, monkeypatch):
    def slow(spec, system, text, max_new_tokens):
        if spec["model"] == "slow":
            time.sleep(0.3)
        return {"raw": '{"issue_type": "退款"}', "error": "", "timed_out": False, "latency_ms": 1}

    monkeypatch.setattr(preview, "_run_side", slow)
    monkeypatch.setattr(preview, "PREVIEW_TIMEOUT_SECONDS", 0.05)

    one = client.post(
        f"{API}/preview/compare",
        json={
            "input_text": "单侧卡住",
            **PROFILE,
            "baseline": {"type": "ollama", "model": "slow"},
            "candidate": {"type": "ollama", "model": "fast"},
        },
    )
    assert one.status_code == 200, one.text
    assert one.json()["baseline"]["error"] == "TIMEOUT"
    assert one.json()["candidate"]["raw"]

    both = client.post(
        f"{API}/preview/compare",
        json={
            "input_text": "两侧卡住",
            **PROFILE,
            "baseline": {"type": "ollama", "model": "slow"},
            "candidate": {"type": "ollama", "model": "slow"},
        },
    )
    assert both.status_code == 504 and both.json()["code"] == "TL-5041"


def test_job_detail_hides_deleted_artifact(client):
    job = _job(client, _approved_dataset(client, "详情产物"))
    conn = connect()
    try:
        for kind, deleted in (("ADAPTER", 0), ("GGUF", 1)):
            conn.execute(
                "INSERT INTO artifact (artifact_id, job_id, kind, path, sha256, size_bytes, meta_json, is_deleted, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    f"art_{uuid.uuid4().hex[:12]}",
                    job["job_id"],
                    kind,
                    f"artifacts/{job['job_id']}/{kind.lower()}",
                    "cd" * 32,
                    10,
                    "{}",
                    deleted,
                    "2026-12-31T00:00:00+00:00",
                ),
            )
        conn.commit()
    finally:
        conn.close()

    detail = client.get(f"{API}/jobs/{job['job_id']}")
    assert detail.status_code == 200
    assert [item["kind"] for item in detail.json()["artifacts"]] == ["ADAPTER"]
