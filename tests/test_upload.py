from tests.conftest import API, PROFILE, make_payload, to_jsonl, upload


def test_upload_valid_dataset(client):
    rows = [make_payload(f"客户：我 {i} 号下单的耳机到现在还没到，能退款吗") for i in range(1, 6)]
    resp = client.post(
        f"{API}/datasets",
        files={"file": ("tickets.jsonl", to_jsonl(rows), "application/jsonl")},
        data={"name": "物流工单", **PROFILE},
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["state"] == "AWAITING_APPROVAL"
    assert body["row_count"] == 5
    assert body["duplicate"] is False
    assert body["report"]["schema_error_count"] == 0
    assert len(body["sha256"]) == 64


def test_upload_same_content_is_deduplicated(client):
    rows = [make_payload("完全不同的内容：发票抬头开错了需要重开")]
    first = upload(client, rows, name="a").json()
    second = upload(client, rows, name="b")
    assert second.status_code == 200
    assert second.json()["duplicate"] is True
    assert second.json()["dataset_id"] == first["dataset_id"]


def test_upload_rejects_too_many_rows(client):
    rows = [make_payload(f"第 {i} 条工单内容") for i in range(5001)]
    resp = upload(client, rows)
    assert resp.status_code == 400
    assert resp.json()["code"] == "TL-4001"


def test_upload_rejects_bom(client):
    rows = [make_payload("带 BOM 的文件")]
    resp = client.post(
        f"{API}/datasets",
        files={"file": ("bom.jsonl", b"\xef\xbb\xbf" + to_jsonl(rows), "application/jsonl")},
        data={"name": "bom", **PROFILE},
    )
    assert resp.status_code == 400
    assert "BOM" in resp.json()["message"]


def test_upload_rejects_non_jsonl_filename(client):
    rows = [make_payload("扩展名不对的文件")]
    resp = client.post(
        f"{API}/datasets",
        files={"file": ("tickets.csv", to_jsonl(rows), "text/csv")},
        data={"name": "csv", **PROFILE},
    )
    assert resp.status_code == 400
    assert resp.json()["code"] == "TL-4001"


def test_upload_bad_json_line_is_rejected_state(client):
    good = to_jsonl([make_payload("正常一条工单")])
    broken = good + b'{"instruction":"x","input":"y","output":\n'
    resp = client.post(
        f"{API}/datasets",
        files={"file": ("broken.jsonl", broken, "application/jsonl")},
        data={"name": "坏行", **PROFILE},
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["state"] == "REJECTED"
    assert body["report"]["schema_error_count"] >= 1
