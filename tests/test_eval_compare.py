import json
from pathlib import Path

import pytest
import yaml

from backend.db import init_db
from backend.errors import ApiError
from evals import compare
from worker.split import freeze_split

GOLD_FIELDS = ("issue_type", "order_id", "sentiment", "refund_request", "product_category")


def gold(index: int) -> dict:
    return {
        "issue_type": "物流",
        "order_id": None,
        "sentiment": "negative",
        "refund_request": index % 2 == 0,
        "product_category": "耳机",
    }


def make_frozen(tmp_path: Path, count: int = 8, source: str = "val") -> Path:
    rows = [
        {"sample_id": f"s_{index:03d}", "input": f"客户：第 {index} 条工单，耳机物流停滞三天", "gold": gold(index)}
        for index in range(count)
    ]
    splits = tmp_path / "splits"
    splits.mkdir(exist_ok=True)
    split_file = splits / f"{source}.jsonl"
    split_file.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    frozen = splits / f"{source}_frozen.jsonl"
    freeze_split(split_file, frozen, changelog=tmp_path / "CHANGELOG.md")
    return frozen


def write_responses(path: Path, rows: list[dict]) -> Path:
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    return path


def responses_for(frozen: Path, *, correct: bool) -> list[dict]:
    rows = []
    for line in frozen.read_text(encoding="utf-8").splitlines():
        sample = json.loads(line)
        if correct:
            raw = json.dumps(sample["gold"], ensure_ascii=False)
        else:
            raw = "抱歉，我无法判断"
        rows.append({"sample_id": sample["sample_id"], "raw": raw, "latency_ms": 10})
    return rows


def write_config(
    tmp_path: Path,
    frozen: Path,
    baseline_responses: Path,
    candidate_responses: Path,
    **overrides,
) -> Path:
    config = {
        "exp_id": overrides.pop("exp_id", "exp_test"),
        "split": overrides.pop("split", "DEV"),
        "frozen": str(frozen),
        "write_experiment": False,
        "n_boot": 200,
        "seed": 42,
        "baseline": {"type": "replay", "model": "base", "responses": str(baseline_responses)},
        "candidate": {"type": "replay", "model": "adapter", "responses": str(candidate_responses)},
        "generation": {"template": "qwen", "temperature": 0.0, "max_new_tokens": 64, "batch_size": 4},
        "recipe": {
            "id": "rc_base_qv",
            "base_model": "Qwen/Qwen2.5-1.5B-Instruct",
            "lora_target": "q_proj,v_proj",
            "lora_rank": 8,
            "lora_alpha": 16,
            "lr": 5.0e-5,
            "epochs": 3,
            "batch_size": 2,
            "grad_accum": 4,
            "cutoff_len": 1024,
            "quantization_bit": 4,
            "seed": 42,
        },
    }
    config.update(overrides)
    safe = str(config["exp_id"]).replace("/", "_").replace("\\", "_").replace("..", "_")
    path = tmp_path / f"eval_{safe}.yaml"
    path.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")
    return path


@pytest.fixture
def conn():
    connection = init_db()
    yield connection
    connection.close()


def test_replay_run_persists_eval_run_and_items(tmp_path, conn):
    frozen = make_frozen(tmp_path)
    base = write_responses(tmp_path / "base.jsonl", responses_for(frozen, correct=False))
    cand = write_responses(tmp_path / "cand.jsonl", responses_for(frozen, correct=True))
    config = write_config(tmp_path, frozen, base, cand)

    summary = compare.run(config, conn=conn)
    assert summary["n_samples"] == 8
    assert summary["em_a"] == 0.0 and summary["em_b"] == 1.0
    assert summary["em_delta"] == 1.0
    assert summary["conclusion"] == "IMPROVED"
    assert summary["mcnemar_p"] < 0.01

    row = conn.execute("SELECT * FROM eval_run WHERE eval_run_id = ?", (summary["eval_run_id"],)).fetchone()
    assert row is not None
    assert row["job_id"] is None
    assert row["split"] == "DEV"
    assert row["n_samples"] == 8
    assert row["test_frozen_sha256"] == summary["test_frozen_sha256"]
    items = conn.execute("SELECT COUNT(*) AS c FROM eval_item WHERE eval_run_id = ?", (summary["eval_run_id"],)).fetchone()
    assert items["c"] == 8
    frozen.chmod(0o666)


def test_same_responses_give_zero_delta(tmp_path, conn):
    frozen = make_frozen(tmp_path)
    base = write_responses(tmp_path / "base.jsonl", responses_for(frozen, correct=True))
    config = write_config(tmp_path, frozen, base, base, exp_id="exp_identity")
    summary = compare.run(config, conn=conn)
    assert summary["em_delta"] == 0
    assert summary["mcnemar_p"] == 1.0
    assert summary["conclusion"] == "INCONCLUSIVE"
    frozen.chmod(0o666)


def test_missing_response_is_rejected(tmp_path, conn):
    frozen = make_frozen(tmp_path)
    rows = responses_for(frozen, correct=True)
    base = write_responses(tmp_path / "base.jsonl", rows[:-1])
    cand = write_responses(tmp_path / "cand.jsonl", rows)
    config = write_config(tmp_path, frozen, base, cand)
    with pytest.raises(ApiError) as exc:
        compare.run(config, conn=conn)
    assert exc.value.code == "TL-5001"
    frozen.chmod(0o666)


def test_test_split_requires_allow_test(tmp_path, conn):
    frozen = make_frozen(tmp_path)
    base = write_responses(tmp_path / "base.jsonl", responses_for(frozen, correct=True))
    config = write_config(tmp_path, frozen, base, base, split="TEST")
    with pytest.raises(ApiError) as exc:
        compare.run(config, conn=conn)
    assert exc.value.code == "TL-4091"
    frozen.chmod(0o666)


def test_template_and_temperature_guards(tmp_path, conn):
    frozen = make_frozen(tmp_path)
    base = write_responses(tmp_path / "base.jsonl", responses_for(frozen, correct=True))
    bad_template = write_config(
        tmp_path, frozen, base, base, exp_id="tpl", generation={"template": "llama", "temperature": 0.0}
    )
    with pytest.raises(ApiError) as exc:
        compare.run(bad_template, conn=conn)
    assert exc.value.code == "TL-4001"

    bad_temp = write_config(
        tmp_path, frozen, base, base, exp_id="temp", generation={"template": "qwen", "temperature": 0.7}
    )
    with pytest.raises(ApiError) as exc:
        compare.run(bad_temp, conn=conn)
    assert exc.value.code == "TL-4001"
    frozen.chmod(0o666)


def test_tampered_frozen_refuses_to_run(tmp_path, conn):
    frozen = make_frozen(tmp_path)
    base = write_responses(tmp_path / "base.jsonl", responses_for(frozen, correct=True))
    config = write_config(tmp_path, frozen, base, base)
    frozen.chmod(0o666)
    frozen.write_text(frozen.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    with pytest.raises(ApiError) as exc:
        compare.run(config, conn=conn)
    assert exc.value.code == "TL-5002"


def test_dev_cannot_read_test_frozen(tmp_path, conn):
    frozen = make_frozen(tmp_path, source="test")
    base = write_responses(tmp_path / "base.jsonl", responses_for(frozen, correct=True))
    config = write_config(tmp_path, frozen, base, base, exp_id="exp_dev_leak")
    with pytest.raises(ApiError) as exc:
        compare.run(config, conn=conn)
    assert exc.value.code == "TL-4091"
    frozen.chmod(0o666)


def test_test_split_runs_once_per_exp(tmp_path, conn):
    frozen = make_frozen(tmp_path, source="test")
    base = write_responses(tmp_path / "base.jsonl", responses_for(frozen, correct=True))
    config = write_config(tmp_path, frozen, base, base, exp_id="exp_once", split="TEST", allow_test=True)
    first = compare.run(config, conn=conn)
    assert first["formal"] is False  # replay 不入正式结论
    with pytest.raises(ApiError) as exc:
        compare.run(config, conn=conn)
    assert exc.value.code == "TL-4091"

    forced = compare.run(config, conn=conn, force=True)
    assert forced["eval_run_id"] != first["eval_run_id"]
    old = conn.execute("SELECT invalidated FROM eval_run WHERE eval_run_id = ?", (first["eval_run_id"],)).fetchone()
    assert old["invalidated"] == 1
    frozen.chmod(0o666)


def test_duplicate_replay_id_is_rejected(tmp_path, conn):
    frozen = make_frozen(tmp_path)
    rows = responses_for(frozen, correct=True)
    base = write_responses(tmp_path / "base.jsonl", rows + rows[:1])
    config = write_config(tmp_path, frozen, base, base, exp_id="exp_dup")
    with pytest.raises(ApiError) as exc:
        compare.run(config, conn=conn)
    assert exc.value.code == "TL-4001"
    assert exc.value.detail["duplicated"]
    frozen.chmod(0o666)


def test_invalid_exp_id_and_small_bootstrap_are_rejected(tmp_path, conn):
    frozen = make_frozen(tmp_path)
    base = write_responses(tmp_path / "base.jsonl", responses_for(frozen, correct=True))
    traversal = write_config(tmp_path, frozen, base, base, exp_id="../escape")
    with pytest.raises(ApiError) as exc:
        compare.run(config_path=traversal, conn=conn)
    assert exc.value.code == "TL-4001"

    small_boot = write_config(tmp_path, frozen, base, base, exp_id="exp_boot", n_boot=1)
    with pytest.raises(ApiError) as exc:
        compare.run(small_boot, conn=conn)
    assert exc.value.code == "TL-4001"
    frozen.chmod(0o666)
