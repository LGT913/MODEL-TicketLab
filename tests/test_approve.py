from tests.conftest import API, PROFILE, make_payload, to_jsonl, upload


def _upload(client, rows, name):
    resp = client.post(
        f"{API}/datasets",
        files={"file": (f"{name}.jsonl", to_jsonl(rows), "application/jsonl")},
        data={"name": name, **PROFILE},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_approve_clean_dataset(client):
    body = _upload(client, [make_payload("客户说包装破损想换货")], "clean")
    assert body["state"] == "AWAITING_APPROVAL"

    resp = client.post(f"{API}/datasets/{body['dataset_id']}/approve", json={"approved": True})
    assert resp.status_code == 200, resp.text
    assert resp.json()["state"] == "APPROVED"

    detail = client.get(f"{API}/datasets/{body['dataset_id']}").json()
    assert detail["state"] == "APPROVED"
    assert detail["approved_at"]


def test_approve_rejected_when_hard_errors(client):
    rows = [make_payload("硬错误样本")]
    rows[0]["output"] = "{broken}"
    body = _upload(client, rows, "hard")
    assert body["state"] == "REJECTED"

    resp = client.post(f"{API}/datasets/{body['dataset_id']}/approve", json={"approved": True})
    assert resp.status_code == 409
    assert resp.json()["code"] == "TL-4091"


def test_approve_soft_risk_requires_confirmation(client):
    rows = [make_payload("同一句话重复出现") for _ in range(5)]
    body = _upload(client, rows, "soft")
    assert body["state"] == "AWAITING_APPROVAL"
    soft_codes = {w["code"] for w in body["report"]["warnings"]}
    assert "VR-07" in soft_codes

    denied = client.post(f"{API}/datasets/{body['dataset_id']}/approve", json={"approved": True})
    assert denied.status_code == 400
    assert denied.json()["code"] == "TL-4001"
    assert "VR-07" in denied.json()["detail"]["soft_risks"]

    ok = client.post(f"{API}/datasets/{body['dataset_id']}/approve", json={"approved": True, "confirmed": True})
    assert ok.status_code == 200
    assert ok.json()["state"] == "APPROVED"


def test_reject_dataset(client):
    body = _upload(client, [make_payload("客户投诉发票开错")], "reject")
    resp = client.post(f"{API}/datasets/{body['dataset_id']}/approve", json={"approved": False})
    assert resp.status_code == 200
    assert resp.json()["state"] == "REJECTED"


def test_approve_requires_real_boolean(client):
    """审批开关必须是 JSON 布尔：字符串 "false" 不能因 bool("false") 而被当成通过。"""
    body = _upload(client, [make_payload("布尔参数校验样本")], "bool")
    bad = client.post(f"{API}/datasets/{body['dataset_id']}/approve", json={"approved": "false"})
    assert bad.status_code == 400
    assert bad.json()["code"] == "TL-4001"

    ok = client.post(f"{API}/datasets/{body['dataset_id']}/approve", json={"approved": False})
    assert ok.status_code == 200
    assert ok.json()["state"] == "REJECTED"


def test_reject_is_terminal_and_cannot_be_approved(client):
    body = _upload(client, [make_payload("客户投诉包装破损")], "terminal")
    client.post(f"{API}/datasets/{body['dataset_id']}/approve", json={"approved": False})
    again = client.post(f"{API}/datasets/{body['dataset_id']}/approve", json={"approved": True})
    assert again.status_code == 409
    assert again.json()["code"] == "TL-4091"


def test_reaudit_blocked_after_approval(client):
    body = _upload(client, [make_payload("账号无法登录需要找回")], "reaudit")
    client.post(f"{API}/datasets/{body['dataset_id']}/approve", json={"approved": True})
    resp = client.post(f"{API}/datasets/{body['dataset_id']}/audit")
    assert resp.status_code == 409
    assert resp.json()["code"] == "TL-4091"
