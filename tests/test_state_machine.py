import threading
import uuid

import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.config import DATA_DIR
from backend.db import connect
from backend.scheduler import reclaim_expired
from backend.storage import sha256_bytes
from tests.conftest import API, PROFILE, make_payload, to_jsonl

RECIPE = "rc_base_qv"


@pytest.fixture(scope="module")
def approved_dataset(client):
    rows = [make_payload("并发与租约测试用的工单样本")]
    resp = client.post(
        f"{API}/datasets",
        files={"file": ("lease.jsonl", to_jsonl(rows), "application/jsonl")},
        data={"name": "租约测试", **PROFILE},
    )
    dataset_id = resp.json()["dataset_id"]
    client.post(f"{API}/datasets/{dataset_id}/approve", json={"approved": True})
    return dataset_id


def create_job(client, dataset_id, key=None):
    return client.post(
        f"{API}/jobs",
        json={"profile_id": PROFILE["profile_id"], "dataset_id": dataset_id, "recipe_id": RECIPE},
        headers={"Idempotency-Key": key or uuid.uuid4().hex},
    )


def claim(client, worker_id="worker-01", expect_job=None):
    """共享队列里可能有其它用例遗留任务，非目标任务就地置 FAILED 清场。"""
    for _ in range(20):
        resp = client.post("/internal/worker/claim", json={"worker_id": worker_id, "gpu": "T4"})
        if resp.status_code == 204:
            break
        body = resp.json()
        if expect_job is None or body["job_id"] == expect_job:
            return resp
        client.post(
            f"/internal/worker/{body['job_id']}/fail",
            json={"worker_id": worker_id, "attempt": body["attempt"], "error_code": "TL-5001", "message": "cleanup"},
        )
    raise AssertionError(f"未能领取目标任务 {expect_job}")


def make_adapter(job_id: str) -> dict:
    target = DATA_DIR / "artifacts" / job_id / "adapter.bin"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"fake-adapter-weights")
    return {"kind": "ADAPTER", "path": f"artifacts/{job_id}/adapter.bin", "sha256": sha256_bytes(target.read_bytes())}


def job_row(job_id: str):
    conn = connect()
    try:
        return conn.execute("SELECT * FROM job WHERE job_id = ?", (job_id,)).fetchone()
    finally:
        conn.close()


def test_r01_concurrent_same_key_creates_one_job(approved_dataset):
    key = uuid.uuid4().hex
    results: list[tuple[int, str]] = []
    lock = threading.Lock()

    def worker():
        with TestClient(create_app()) as local:
            resp = create_job(local, approved_dataset, key)
            with lock:
                results.append((resp.status_code, resp.json()["job_id"]))

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    codes = sorted(code for code, _ in results)
    job_ids = {job_id for _, job_id in results}
    assert codes == [200, 201]
    assert len(job_ids) == 1

    conn = connect()
    try:
        count = conn.execute("SELECT COUNT(*) AS c FROM job WHERE idempotency_key = ?", (key,)).fetchone()["c"]
    finally:
        conn.close()
    assert count == 1


def test_r02_same_key_different_body_conflicts(client, approved_dataset):
    key = uuid.uuid4().hex
    first = create_job(client, approved_dataset, key)
    assert first.status_code == 201

    conn = connect()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO recipe (recipe_id, name, base_model, template, lora_target, lora_rank,"
            " lora_alpha, lr, epochs, batch_size, grad_accum, cutoff_len, is_active)"
            " VALUES ('rc_alt','备用','Qwen/Qwen2.5-1.5B-Instruct','qwen','q_proj',8,16,5e-5,3,2,4,1024,1)"
        )
        conn.commit()
    finally:
        conn.close()

    conflict = client.post(
        f"{API}/jobs",
        json={"profile_id": PROFILE["profile_id"], "dataset_id": approved_dataset, "recipe_id": "rc_alt"},
        headers={"Idempotency-Key": key},
    )
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "TL-4002"
    assert conflict.json()["detail"]["existing_job_id"] == first.json()["job_id"]

    # 新键 + 不存在配方才做依赖校验，且错误码是 TL-4221（06 §1.2）
    fresh = client.post(
        f"{API}/jobs",
        json={"profile_id": PROFILE["profile_id"], "dataset_id": approved_dataset, "recipe_id": "rc_not_exists"},
        headers={"Idempotency-Key": uuid.uuid4().hex},
    )
    assert fresh.status_code == 422
    assert fresh.json()["code"] == "TL-4221"


def test_r03_stale_worker_writeback_rejected(client, approved_dataset):
    job = create_job(client, approved_dataset).json()
    job_id = job["job_id"]

    first_claim = claim(client, "worker-01", job_id)
    assert first_claim.status_code == 200
    assert first_claim.json()["job_id"] == job_id
    assert first_claim.json()["attempt"] == 1

    conn = connect()
    try:
        conn.execute("UPDATE job SET lease_expires_at = '2000-01-01T00:00:00+00:00' WHERE job_id = ?", (job_id,))
        conn.commit()
        actions = reclaim_expired(conn)
        assert {"job_id": job_id, "action": "REQUEUED"} in actions
    finally:
        conn.close()

    second_claim = claim(client, "worker-02", job_id)
    assert second_claim.json()["job_id"] == job_id
    assert second_claim.json()["attempt"] == 2

    stale = client.post(
        f"/internal/worker/{job_id}/result",
        json={"worker_id": "worker-01", "attempt": 1, "artifact": make_adapter(job_id)},
    )
    assert stale.status_code == 409
    assert stale.json()["code"] == "TL-4091"
    assert stale.json()["detail"]["required_attempt"] == 2

    conn = connect()
    try:
        artifacts = conn.execute("SELECT COUNT(*) AS c FROM artifact WHERE job_id = ?", (job_id,)).fetchone()["c"]
    finally:
        conn.close()
    assert artifacts == 0
    assert list((DATA_DIR / "artifacts" / job_id / "orphan" / "1").glob("result-*.json"))


def test_r04_cancel_after_result_advanced(client, approved_dataset):
    job_id = create_job(client, approved_dataset).json()["job_id"]
    claim(client, "worker-01", job_id)
    ok = client.post(
        f"/internal/worker/{job_id}/result",
        json={"worker_id": "worker-01", "attempt": 1, "artifact": make_adapter(job_id)},
    )
    assert ok.status_code == 200
    assert ok.json()["state"] == "EVALUATING"

    cancelled = client.post(f"{API}/jobs/{job_id}/cancel", json={"reason": "晚了"})
    assert cancelled.status_code == 202
    assert cancelled.json()["state"] == "CANCEL_REQUESTED"
    assert cancelled.json()["cancel_note"] == "TRAINING_COMPLETED"

    conn = connect()
    try:
        kept = conn.execute(
            "SELECT COUNT(*) AS c FROM artifact WHERE job_id = ? AND is_deleted = 0", (job_id,)
        ).fetchone()["c"]
    finally:
        conn.close()
    assert kept == 1


def test_r05_cancel_before_result_wins(client, approved_dataset):
    job_id = create_job(client, approved_dataset).json()["job_id"]
    claim(client, "worker-01", job_id)

    cancel = client.post(f"{API}/jobs/{job_id}/cancel", json={"reason": "客户改主意"})
    assert cancel.status_code == 202
    assert cancel.json()["state"] == "CANCEL_REQUESTED"
    assert cancel.json()["attempt"] == 2

    late = client.post(
        f"/internal/worker/{job_id}/result",
        json={"worker_id": "worker-01", "attempt": 1, "artifact": make_adapter(job_id)},
    )
    assert late.status_code == 409

    confirmed = client.post(
        f"/internal/worker/{job_id}/cancel-confirm",
        json={"worker_id": "worker-01", "attempt": 2, "note": "子进程已退出"},
    )
    assert confirmed.status_code == 200
    assert confirmed.json()["state"] == "CANCELED"


def test_cancel_confirm_requires_matching_worker_and_attempt(client, approved_dataset):
    job_id = create_job(client, approved_dataset).json()["job_id"]
    claim(client, "worker-01", job_id)
    client.post(f"{API}/jobs/{job_id}/cancel", json={"reason": "撤权"})

    wrong_attempt = client.post(
        f"/internal/worker/{job_id}/cancel-confirm",
        json={"worker_id": "worker-01", "attempt": 1},
    )
    assert wrong_attempt.status_code == 409

    wrong_worker = client.post(
        f"/internal/worker/{job_id}/cancel-confirm",
        json={"worker_id": "worker-02", "attempt": 2},
    )
    assert wrong_worker.status_code == 409

    ok = client.post(
        f"/internal/worker/{job_id}/cancel-confirm",
        json={"worker_id": "worker-01", "attempt": 2},
    )
    assert ok.status_code == 200
    assert ok.json()["state"] == "CANCELED"


def test_r06_retry_then_old_attempt_rejected(client, approved_dataset):
    job_id = create_job(client, approved_dataset).json()["job_id"]
    claim(client, "worker-01", job_id)
    failed = client.post(
        f"/internal/worker/{job_id}/fail",
        json={"worker_id": "worker-01", "attempt": 1, "error_code": "TL-5001", "message": "CUDA OOM at step 87"},
    )
    assert failed.status_code == 200
    assert failed.json()["state"] == "FAILED"

    retried = client.post(f"{API}/jobs/{job_id}/retry")
    assert retried.status_code == 200
    assert retried.json()["state"] == "QUEUED"
    assert retried.json()["attempt"] == 1
    assert retried.json()["reuse_adapter"] is False

    second = claim(client, "worker-02", job_id)
    assert second.json()["attempt"] == 2

    stale = client.post(
        f"/internal/worker/{job_id}/result",
        json={"worker_id": "worker-01", "attempt": 1, "artifact": make_adapter(job_id)},
    )
    assert stale.status_code == 409
    assert stale.json()["detail"]["required_attempt"] == 2


def test_r07_heartbeat_after_cancel_not_renewed(client, approved_dataset):
    job_id = create_job(client, approved_dataset).json()["job_id"]
    claim(client, "worker-01", job_id)
    client.post(f"{API}/jobs/{job_id}/cancel", json={})

    beat = client.post(
        f"/internal/worker/{job_id}/heartbeat",
        json={"worker_id": "worker-01", "attempt": 1, "lease_seconds": 300},
    )
    assert beat.status_code == 409
    assert beat.json()["detail"]["current_state"] == "CANCEL_REQUESTED"


def test_create_job_requires_approved_dataset(client):
    rows = [make_payload("未审批数据集不得建任务")]
    resp = client.post(
        f"{API}/datasets",
        files={"file": ("pending.jsonl", to_jsonl(rows), "application/jsonl")},
        data={"name": "待审批", **PROFILE},
    )
    dataset_id = resp.json()["dataset_id"]
    job = create_job(client, dataset_id)
    assert job.status_code == 409
    assert job.json()["code"] == "TL-4092"


def test_job_state_history_is_recorded(client, approved_dataset):
    job_id = create_job(client, approved_dataset).json()["job_id"]
    claim(client, "worker-01", job_id)
    detail = client.get(f"{API}/jobs/{job_id}").json()
    assert [e["to_state"] for e in detail["events"]] == ["QUEUED", "TRAINING"]


def submit_adapter(client, job_id, worker_id="worker-01", attempt=1):
    return client.post(
        f"/internal/worker/{job_id}/result",
        json={"worker_id": worker_id, "attempt": attempt, "artifact": make_adapter(job_id)},
    )


def test_eval_stage_keeps_lease_so_heartbeat_still_works(client, approved_dataset):
    """转 EVALUATING 时不得清空 lease_owner，否则评测阶段心跳/失败上报全被误拒。"""
    job_id = create_job(client, approved_dataset).json()["job_id"]
    claim(client, "worker-01", job_id)
    assert submit_adapter(client, job_id).status_code == 200

    beat = client.post(
        f"/internal/worker/{job_id}/heartbeat",
        json={"worker_id": "worker-01", "attempt": 1},
    )
    assert beat.status_code == 200

    row = job_row(job_id)
    assert row["state"] == "EVALUATING"
    assert row["lease_owner"] == "worker-01"
    assert row["stage_started_at"] is not None


def test_eval_timeout_counts_from_entering_evaluating(client, approved_dataset):
    """评测 15 分钟自进入 EVALUATING 起算，不能用训练的 started_at。"""
    job_id = create_job(client, approved_dataset).json()["job_id"]
    claim(client, "worker-01", job_id)
    assert submit_adapter(client, job_id).status_code == 200

    conn = connect()
    try:
        conn.execute(
            "UPDATE job SET started_at = '2000-01-01T00:00:00+00:00' WHERE job_id = ?", (job_id,)
        )
        conn.commit()
        assert reclaim_expired(conn) == []

        conn.execute(
            "UPDATE job SET stage_started_at = '2000-01-01T00:00:00+00:00' WHERE job_id = ?", (job_id,)
        )
        conn.commit()
        assert {"job_id": job_id, "action": "TIMED_OUT"} in reclaim_expired(conn)
    finally:
        conn.close()

    row = job_row(job_id)
    assert row["state"] == "TIMED_OUT"
    assert row["attempt"] == 2


def test_scheduler_forces_cancel_after_grace(client, approved_dataset):
    """取消超过 5 分钟无 worker 确认 → 系统强制 CANCELED 且 note=forced。"""
    job_id = create_job(client, approved_dataset).json()["job_id"]
    claim(client, "worker-01", job_id)
    assert client.post(f"{API}/jobs/{job_id}/cancel", json={"reason": "关机"}).status_code == 202

    conn = connect()
    try:
        conn.execute(
            "UPDATE job SET cancel_requested_at = '2000-01-01T00:00:00+00:00' WHERE job_id = ?", (job_id,)
        )
        conn.commit()
        assert {"job_id": job_id, "action": "FORCED_CANCELED"} in reclaim_expired(conn)
        notes = [r["note"] for r in conn.execute(
            "SELECT note FROM job_event WHERE job_id = ? AND to_state = 'CANCELED'", (job_id,)
        ).fetchall()]
    finally:
        conn.close()

    assert notes == ["forced"]
    assert job_row(job_id)["state"] == "CANCELED"


def test_retry_clears_finished_at(client, approved_dataset):
    job_id = create_job(client, approved_dataset).json()["job_id"]
    claim(client, "worker-01", job_id)
    client.post(
        f"/internal/worker/{job_id}/fail",
        json={"worker_id": "worker-01", "attempt": 1, "error_code": "TL-5001", "message": "OOM"},
    )
    assert job_row(job_id)["finished_at"] is not None

    retried = client.post(f"{API}/jobs/{job_id}/retry")
    assert retried.status_code == 200
    assert retried.json()["finished_at"] is None
    assert retried.json()["error"] is None
    assert retried.json()["attempt"] == 1


def test_job_list_is_paginated(client, approved_dataset):
    for _ in range(3):
        create_job(client, approved_dataset)
    body = client.get(f"{API}/jobs", params={"page": 1, "page_size": 2}).json()
    assert body["total"] >= 3
    assert len(body["items"]) == 2
    assert client.get(f"{API}/jobs", params={"page_size": 101}).status_code == 400


def test_internal_endpoints_require_worker_token():
    """内部接口必须有 X-Worker-Token（06 §1），缺失即拒。"""
    with TestClient(create_app()) as bare:
        assert bare.post("/internal/worker/claim", json={"worker_id": "w"}).status_code == 400


def test_result_is_snapshotted_immutably(client, approved_dataset):
    """产物入库前落不可变快照：哈希/大小/路径都来自同一份字节。"""
    job_id = create_job(client, approved_dataset).json()["job_id"]
    claim(client, "worker-01", job_id)
    artifact = make_adapter(job_id)
    assert submit_adapter(client, job_id).status_code == 200

    conn = connect()
    try:
        row = conn.execute(
            "SELECT path, sha256, size_bytes FROM artifact WHERE job_id = ?", (job_id,)
        ).fetchone()
    finally:
        conn.close()
    assert "/snapshots/1/" in row["path"]
    snapshot = DATA_DIR / row["path"]
    assert sha256_bytes(snapshot.read_bytes()) == row["sha256"] == artifact["sha256"]
    assert snapshot.stat().st_size == row["size_bytes"]

    # 原始产物被替换不会影响已入库结论
    (DATA_DIR / artifact["path"]).write_bytes(b"tampered")
    conn = connect()
    try:
        again = conn.execute("SELECT sha256 FROM artifact WHERE job_id = ?", (job_id,)).fetchone()
    finally:
        conn.close()
    assert again["sha256"] == artifact["sha256"]


def test_cancel_queued_is_gated_by_attempt(client, approved_dataset):
    job_id = create_job(client, approved_dataset).json()["job_id"]
    first = client.post(f"{API}/jobs/{job_id}/cancel", json={"reason": "不要了"})
    assert first.status_code == 200
    assert first.json()["state"] == "CANCELED"
    second = client.post(f"{API}/jobs/{job_id}/cancel", json={"reason": "再点一次"})
    assert second.status_code == 409
    assert second.json()["detail"]["current_state"] == "CANCELED"
