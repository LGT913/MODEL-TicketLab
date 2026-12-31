"""profile 契约测试（07 §1、08 §1.1、VR-11、FR-13/FR-14）。"""

import json
import sqlite3
import uuid
from pathlib import Path

import pytest

from backend.db import connect, fingerprint, init_db
from backend.errors import ApiError
from backend.profiles import (
    assert_active,
    builtin_definitions,
    canonical_json,
    default_definition,
    definition_sha256,
    load_definition_file,
    normalize_payload,
    register_builtin,
    schema_validate,
    validate_definition,
)
from tests.conftest import API, PROFILE, make_payload, to_jsonl, upload


def _definition(**overrides) -> dict:
    body = json.loads(json.dumps(default_definition(), ensure_ascii=False))
    body.update(overrides)
    return body


def _field(name: str = "memo", **overrides) -> dict:
    spec = {"name": name, "type": "string", "pattern": "^[a-z]+$", "required": True, "nullable": False}
    spec.update(overrides)
    return spec


def _codes(definition: dict) -> set[str]:
    return {item["code"] for item in validate_definition(definition)}


def _fields(definition: dict) -> list[str]:
    return [item["field"] for item in validate_definition(definition)]


# ---------------------------------------------------------------- 定义与哈希


def test_builtin_definitions_are_valid():
    definitions = builtin_definitions()
    assert definitions, "configs/profiles 下至少要有一份内置定义"
    ticket = next(d for d in definitions if d["profile_id"] == "ticket_extract")
    assert ticket["example"] is True
    assert ticket["source"] == "builtin"
    assert [f["name"] for f in ticket["output"]["fields"]] == [
        "issue_type",
        "order_id",
        "sentiment",
        "refund_request",
        "product_category",
    ]
    assert validate_definition(ticket) == []


def test_definition_sha256_is_order_insensitive_and_stable():
    definition = _definition()
    reordered = {key: definition[key] for key in reversed(list(definition))}
    assert definition_sha256(definition) == definition_sha256(reordered)
    assert definition_sha256(definition) != definition_sha256(_definition(version=2))
    assert canonical_json({"b": 1, "a": "中文"}) == '{"a":"中文","b":1}'


def test_job_fingerprint_covers_profile_triplet():
    left = fingerprint("ticket_extract", 1, "a" * 64, "ds_1", "rc_base_qv")
    assert left == fingerprint("ticket_extract", "1", "a" * 64, "ds_1", "rc_base_qv")
    assert left != fingerprint("ticket_extract", 2, "a" * 64, "ds_1", "rc_base_qv")
    assert left != fingerprint("ticket_extract", 1, "b" * 64, "ds_1", "rc_base_qv")
    assert left != fingerprint("ticket_extract", 1, "a" * 64, "ds_2", "rc_base_qv")
    assert left != fingerprint("ticket_extract", 1, "a" * 64, "ds_1", "rc_alt")


# ---------------------------------------------------------------- VR-11


def test_unknown_top_level_key_rejected():
    definition = _definition(extra_top="x")
    assert "UNKNOWN_KEY" in _codes(definition)
    assert "extra_top" in _fields(definition)


def test_missing_top_level_key_rejected():
    definition = _definition()
    definition.pop("output")
    assert "MISSING_KEY" in _codes(definition)


def test_unknown_field_attribute_rejected_with_path():
    definition = _definition()
    definition["output"]["fields"][0]["format"] = "x"
    assert "UNKNOWN_KEY" in _codes(definition)
    assert "output.fields[0].format" in _fields(definition)


def test_unknown_field_type_rejected():
    definition = _definition()
    definition["output"]["fields"][0] = _field(name="memo", type="number")
    assert "output.fields[0].type" in _fields(definition)


def test_resource_limits_are_enforced():
    too_many = _definition()
    too_many["output"]["fields"] = [_field(name=f"f{i}") for i in range(33)]
    assert "LIMIT_EXCEEDED" in _codes(too_many)

    big_enum = _definition()
    big_enum["output"]["fields"][0] = {
        "name": "issue_type",
        "type": "enum",
        "values": [f"v{i}" for i in range(33)],
        "required": True,
    }
    assert "LIMIT_EXCEEDED" in _codes(big_enum)

    long_name = _definition()
    long_name["output"]["fields"][1]["max_length"] = 513
    assert "output.fields[1].max_length" in _fields(long_name)

    huge_prompt = _definition()
    huge_prompt["prompt"]["system"] = "客" * 4001
    assert "LIMIT_EXCEEDED" in _codes(huge_prompt)

    huge = _definition(default_recipe_id="r" * 70000)
    assert "PROFILE_TOO_LARGE" in _codes(huge)


def test_regex_hardening():
    nested = _definition()
    nested["output"]["fields"][1]["pattern"] = "^(a+)+$"
    assert "INVALID_PATTERN" in _codes(nested)

    backref = _definition()
    backref["output"]["fields"][1]["pattern"] = r"^(ab)\1$"
    assert "INVALID_PATTERN" in _codes(backref)

    atomic = _definition()
    atomic["output"]["fields"][1]["pattern"] = "^(?>a+)b$"
    assert "INVALID_PATTERN" in _codes(atomic)

    lookaround = _definition()
    lookaround["output"]["fields"][1]["pattern"] = r"^(?=.*(?=a))b$"
    assert "INVALID_PATTERN" in _codes(lookaround)


def test_prompt_injection_tokens_rejected():
    for token in ("{{ name }}", "{% if %}", "${x}", "<script>", "`cmd`"):
        definition = _definition()
        definition["prompt"]["system"] = f"系统提示 {token}"
        assert "PROMPT_INJECTION" in _codes(definition), token


def test_mask_rules_must_bind_existing_field():
    definition = _definition()
    definition["mask"] = [{"field": "not_exists", "rule": "trim"}]
    assert "mask[0].field" in _fields(definition)

    bad_rule = _definition()
    bad_rule["mask"] = [{"field": "order_id", "rule": "upper_all"}]
    assert "mask[0].rule" in _fields(bad_rule)


def test_scorability_requires_pattern_or_max_length():
    definition = _definition()
    definition["output"]["fields"][1]["required"] = True
    definition["output"]["fields"][1].pop("pattern")
    assert "PROFILE_NOT_SCORABLE" in _codes(definition)


def test_at_least_one_required_field():
    definition = _definition()
    for spec in definition["output"]["fields"]:
        spec["required"] = False
    assert "PROFILE_NOT_SCORABLE" in _codes(definition)


# ---------------------------------------------------------------- YAML 加固


def _write(tmp_path, text: str):
    path = tmp_path / f"{uuid.uuid4().hex}.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_yaml_duplicate_key_rejected(tmp_path):
    path = _write(tmp_path, "profile_id: a\nprofile_id: b\nversion: 1\noutput: {fields: []}\n")
    with pytest.raises(ApiError) as exc:
        load_definition_file(path)
    assert exc.value.detail["reason"] == "DUPLICATE_KEY"


def test_yaml_anchor_alias_and_custom_tag_rejected(tmp_path):
    anchor = _write(tmp_path, "base: &b {a: 1}\nprofile_id: x\n")
    with pytest.raises(ApiError) as exc:
        load_definition_file(anchor)
    assert exc.value.detail["reason"] == "UNSUPPORTED_YAML_TAG"

    alias = _write(tmp_path, "base: &b {a: 1}\nother: *b\n")
    with pytest.raises(ApiError) as exc:
        load_definition_file(alias)
    assert exc.value.detail["reason"] == "UNSUPPORTED_YAML_TAG"

    tag = _write(tmp_path, "profile_id: !include evil.yaml\n")
    with pytest.raises(ApiError) as exc:
        load_definition_file(tag)
    assert exc.value.detail["reason"] == "UNSUPPORTED_YAML_TAG"


def test_yaml_multi_document_rejected(tmp_path):
    path = _write(tmp_path, "profile_id: a\n---\nprofile_id: b\n")
    with pytest.raises(ApiError) as exc:
        load_definition_file(path)
    assert exc.value.detail["reason"] == "UNSUPPORTED_YAML_TAG"


def test_yaml_oversize_file_rejected_before_parse(tmp_path):
    text = "profile_id: big\n" + "padding: " + "x" * 70000 + "\n"
    with pytest.raises(ApiError) as exc:
        load_definition_file(_write(tmp_path, text))
    assert exc.value.detail["reason"] == "PROFILE_TOO_LARGE"


def test_yaml_non_string_key_reports_unknown_key(tmp_path):
    path = _write(tmp_path, "1: x\nprofile_id: a\nversion: 1\noutput:\n  fields:\n    - {name: m, type: string, pattern: '^a$', required: true}\n")
    definition = load_definition_file(path)
    assert "UNKNOWN_KEY" in _codes(definition)
    assert "1" in _fields(definition)


def test_prompt_budget_uses_recipe_cutoff():
    definition = _definition()
    definition["prompt"]["system"] = "客" * 100
    definition["prompt"]["max_new_tokens"] = 1000
    assert "PROMPT_BUDGET_EXCEEDED" in _codes(definition)


# ---------------------------------------------------------------- 校验与归一化


def test_schema_validate_reports_vr_codes():
    definition = default_definition()
    problems = schema_validate(
        {"issue_type": "退货", "sentiment": "angry", "refund_request": "yes", "extra": 1}, definition
    )
    assert any(item.startswith("VR-04") for item in problems)
    assert any(item.startswith("VR-05") for item in problems)
    assert any(item.startswith("VR-03") for item in problems)


def test_mask_upper_and_trim_applied_before_validation():
    definition = default_definition()
    payload = {
        "issue_type": "退款",
        "order_id": " sf1234567890 ",
        "sentiment": "neutral",
        "refund_request": False,
        "product_category": "  耳机  ",
    }
    assert schema_validate(payload, definition) == []
    normalized = normalize_payload(payload, definition)
    assert normalized["order_id"] == "SF1234567890"
    assert normalized["product_category"] == "耳机"


def test_max_length_truncates_instead_of_failing():
    definition = default_definition()
    payload = {
        "issue_type": "退款",
        "sentiment": "neutral",
        "refund_request": True,
        "product_category": "耳" * 40,
    }
    assert schema_validate(payload, definition) == []
    assert len(normalize_payload(payload, definition)["product_category"]) == 16


# ---------------------------------------------------------------- 内置导入


def test_builtin_import_is_idempotent_and_rejects_overwrite(tmp_path):
    db_path = tmp_path / "profiles.db"
    conn = init_db(db_path)
    try:
        rows = conn.execute("SELECT * FROM profile WHERE profile_id = 'ticket_extract'").fetchall()
        assert len(rows) == 1
        assert rows[0]["status"] == "ACTIVE"
        assert rows[0]["source"] == "builtin"
        sha = rows[0]["definition_sha256"]

        assert register_builtin(conn) == []
        again = conn.execute("SELECT COUNT(*) AS c FROM profile WHERE profile_id = 'ticket_extract'").fetchone()
        assert again["c"] == 1

        # 定义不可变由库触发器兜底：直接改 definition_sha256 会被拒
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE profile SET definition_sha256 = 'deadbeef' WHERE profile_id = 'ticket_extract' AND version = 1"
            )
        conn.rollback()

        # 同一 (profile_id, version) 内容变了：启动导入拒绝覆盖（用改了 prompt 的同名 YAML 模拟）
        source = (Path(__file__).resolve().parent.parent / "configs/profiles/ticket_extract.yaml").read_text(
            encoding="utf-8"
        )
        alt_dir = tmp_path / "profiles"
        alt_dir.mkdir()
        (alt_dir / "ticket_extract.yaml").write_text(
            source.replace("max_new_tokens: 256", "max_new_tokens: 300"), encoding="utf-8"
        )
        errors = register_builtin(conn, alt_dir)
        assert errors and errors[0]["reason"] == "DEFINITION_CHANGED"
        stayed = conn.execute(
            "SELECT definition_sha256 FROM profile WHERE profile_id = 'ticket_extract' AND version = 1"
        ).fetchone()
        assert stayed["definition_sha256"] == sha

        # 停用不复活
        conn.execute("UPDATE profile SET status = 'DISABLED' WHERE profile_id = 'ticket_extract'")
        conn.commit()
        register_builtin(conn)
        status = conn.execute(
            "SELECT status FROM profile WHERE profile_id = 'ticket_extract' AND version = 1"
        ).fetchone()
        assert status["status"] == "DISABLED"
        assert sha != "deadbeef"
    finally:
        conn.close()


def test_assert_active_rejects_draft_and_missing():
    definition = _definition(profile_id="draft_extract", version=1)
    conn = connect()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO profile (profile_id, version, status, definition_json, definition_sha256,"
            " example, source, created_at, activated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (
                "draft_extract",
                1,
                "PROFILE_DRAFT",
                canonical_json(definition),
                definition_sha256(definition),
                0,
                "agent",
                "2026-01-01T00:00:00+00:00",
                None,
            ),
        )
        conn.commit()
        with pytest.raises(ApiError) as exc:
            assert_active(conn, "draft_extract", 1)
        assert exc.value.code == "TL-4093"
        assert exc.value.detail["status"] == "PROFILE_DRAFT"
        with pytest.raises(ApiError) as missing:
            assert_active(conn, "draft_extract", 9)
        assert missing.value.code == "TL-4001"
    finally:
        conn.execute("DELETE FROM profile WHERE profile_id = 'draft_extract'")
        conn.commit()
        conn.close()


# ---------------------------------------------------------------- API 绑定


def _profile_body(profile_id: str, version: int = 1) -> dict:
    body = json.loads(json.dumps(default_definition(), ensure_ascii=False))
    body["profile_id"] = profile_id
    body["version"] = version
    body["source"] = "agent"
    body["example"] = False
    return body


def _insert_profile(conn, profile_id: str, status: str = "ACTIVE", version: int = 1) -> str:
    body = _profile_body(profile_id, version)
    conn.execute(
        "INSERT OR REPLACE INTO profile (profile_id, version, status, definition_json, definition_sha256,"
        " example, source, created_at, activated_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (
            profile_id,
            version,
            status,
            json.dumps(body, ensure_ascii=False),
            definition_sha256(body),
            0,
            "agent",
            "2026-01-01T00:00:00+00:00",
            "2026-01-01T00:00:00+00:00",
        ),
    )
    conn.commit()
    return definition_sha256(body)


def test_upload_requires_profile_and_rejects_disabled(client):
    rows = [make_payload("上传必须显式带上 profile 版本")]

    missing = client.post(
        f"{API}/datasets",
        files={"file": ("nop.jsonl", to_jsonl(rows), "application/jsonl")},
        data={"name": "缺 profile"},
    )
    assert missing.status_code == 400
    assert missing.json()["code"] == "TL-4001"

    absent = upload(client, rows, filename="absent.jsonl", profile_id="no_such_profile")
    assert absent.status_code == 400
    assert absent.json()["code"] == "TL-4001"

    conn = connect()
    try:
        _insert_profile(conn, "draft_extract", status="PROFILE_DRAFT")
        _insert_profile(conn, "disabled_extract", status="DISABLED")
    finally:
        conn.close()

    # FR-14 前置要求「确认前已有按该版本质检并获批的数据集」，故 DRAFT 可上传
    draft = upload(client, rows, filename="draft.jsonl", profile_id="draft_extract")
    assert draft.status_code == 201, draft.text
    assert draft.json()["profile_id"] == "draft_extract"

    disabled = upload(client, rows, filename="disabled.jsonl", profile_id="disabled_extract")
    assert disabled.status_code == 409
    assert disabled.json()["code"] == "TL-4093"
    assert disabled.json()["detail"]["status"] == "DISABLED"


def test_same_file_can_bind_two_profiles(client):
    rows = [make_payload("同一份文件绑定两个 profile 版本，各建数据集")]
    conn = connect()
    try:
        _insert_profile(conn, "alt_extract")
    finally:
        conn.close()

    first = upload(client, rows, filename="same.jsonl")
    assert first.status_code == 201, first.text
    second = upload(client, rows, filename="same.jsonl", profile_id="alt_extract")
    assert second.status_code == 201, second.text
    assert second.json()["dataset_id"] != first.json()["dataset_id"]
    assert second.json()["profile_id"] == "alt_extract"

    dup = upload(client, rows, filename="same.jsonl")
    assert dup.status_code == 200
    assert dup.json()["duplicate"] is True
    assert dup.json()["dataset_id"] == first.json()["dataset_id"]


def test_job_rejects_profile_binding_mismatch(client):
    rows = [make_payload("数据集绑定 alt_extract，却请求 ticket_extract")]
    conn = connect()
    try:
        _insert_profile(conn, "alt_extract")
    finally:
        conn.close()

    dataset = upload(client, rows, filename="bind.jsonl", profile_id="alt_extract").json()
    client.post(f"{API}/datasets/{dataset['dataset_id']}/approve", json={"approved": True})

    mismatch = client.post(
        f"{API}/jobs",
        json={"profile_id": "ticket_extract", "dataset_id": dataset["dataset_id"], "recipe_id": "rc_base_qv"},
        headers={"Idempotency-Key": uuid.uuid4().hex},
    )
    assert mismatch.status_code == 409
    assert mismatch.json()["code"] == "TL-4093"
    assert mismatch.json()["detail"]["reason"] == "PROFILE_BINDING_MISMATCH"

    missing = client.post(
        f"{API}/jobs",
        json={"dataset_id": dataset["dataset_id"], "recipe_id": "rc_base_qv"},
        headers={"Idempotency-Key": uuid.uuid4().hex},
    )
    assert missing.status_code == 400
    assert missing.json()["code"] == "TL-4001"

    ok = client.post(
        f"{API}/jobs",
        json={"profile_id": "alt_extract", "dataset_id": dataset["dataset_id"], "recipe_id": "rc_base_qv"},
        headers={"Idempotency-Key": uuid.uuid4().hex},
    )
    assert ok.status_code == 201, ok.text
    assert ok.json()["profile_id"] == "alt_extract"
    assert ok.json()["profile_version"] == 1
    assert ok.json()["definition_sha256"]


def test_claim_returns_profile_definition(client):
    rows = [make_payload("领取任务时必须拿到 profile 定义，不再硬编码字段")]
    dataset = upload(client, rows, filename="claim.jsonl").json()
    client.post(f"{API}/datasets/{dataset['dataset_id']}/approve", json={"approved": True})
    job = client.post(
        f"{API}/jobs",
        json={"profile_id": PROFILE["profile_id"], "dataset_id": dataset["dataset_id"], "recipe_id": "rc_base_qv"},
        headers={"Idempotency-Key": uuid.uuid4().hex},
    ).json()

    for _ in range(20):
        resp = client.post("/internal/worker/claim", json={"worker_id": "profile-worker"})
        if resp.status_code == 204:
            break
        body = resp.json()
        if body["job_id"] == job["job_id"]:
            assert body["profile"]["profile_id"] == PROFILE["profile_id"]
            assert body["profile"]["definition_sha256"] == job["definition_sha256"]
            assert body["profile"]["definition"]["output"]["fields"]
            return
        client.post(
            f"/internal/worker/{body['job_id']}/fail",
            json={"worker_id": "profile-worker", "attempt": body["attempt"], "error_code": "TL-5001", "message": "cleanup"},
        )
    raise AssertionError("未能领取目标任务")
