import json
from pathlib import Path

import pytest

from backend.db import connect, init_db
from backend.errors import ApiError
from backend.recipes import by_id, load_all, normalize_recipe, sync
from worker.train import (
    build_config,
    log_contains_oom,
    parse_trainer_log,
    plan_degradations,
    seconds_per_step,
    train,
)

DEMO = Path(__file__).resolve().parent.parent / "fixtures" / "demo" / "tickets_demo.jsonl"


def fake_successful_run(output_dir: Path, step: int | None = 11) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "adapter_config.json").write_text("{}", encoding="utf-8")
    (output_dir / "adapter_model.safetensors").write_bytes(b"adapter-weights")
    if step is not None:
        (output_dir / "trainer_state.json").write_text(json.dumps({"global_step": step}), encoding="utf-8")
    (output_dir / "trainer_log.jsonl").write_text(
        "\n".join(
            json.dumps({"current_steps": s, "loss": loss, "elapsed_time": t})
            for s, loss, t in [(1, 2.0, 10.0), (5, 1.2, 30.0), (step or 5, 0.8, 60.0)]
        ),
        encoding="utf-8",
    )


def test_recipe_configs_are_externalized_and_match_design():
    recipes = {r["recipe_id"]: r for r in load_all()}
    assert {"rc_base_qv", "rc_all", "rc_low_vram"} <= set(recipes)

    base = recipes["rc_base_qv"]
    assert base["template"] == "qwen"
    assert base["lora_target"] == "q_proj,v_proj"
    assert (base["lora_rank"], base["lora_alpha"]) == (8, 16)
    assert (base["lr"], base["epochs"]) == (5e-5, 3)
    assert (base["batch_size"], base["grad_accum"], base["cutoff_len"]) == (2, 4, 1024)

    assert recipes["rc_all"]["lora_target"] == "all"
    low = recipes["rc_low_vram"]
    assert (low["batch_size"], low["grad_accum"], low["cutoff_len"]) == (1, 8, 512)


def test_recipe_table_is_synced_from_configs():
    init_db().close()
    conn = connect()
    try:
        ids = {row["recipe_id"] for row in conn.execute("SELECT recipe_id FROM recipe").fetchall()}
    finally:
        conn.close()
    assert {"rc_base_qv", "rc_all", "rc_low_vram"} <= ids


def test_sync_does_not_reenable_manually_disabled_recipe():
    init_db().close()
    conn = connect()
    try:
        conn.execute("UPDATE recipe SET is_active = 0 WHERE recipe_id = 'rc_all'")
        conn.commit()
        sync(conn)
        row = conn.execute("SELECT is_active FROM recipe WHERE recipe_id = 'rc_all'").fetchone()
    finally:
        conn.close()
    assert row["is_active"] == 0


def test_template_must_be_qwen():
    raw = dict(by_id("rc_base_qv"))
    raw["template"] = "llama3"
    with pytest.raises(ApiError) as exc:
        normalize_recipe(raw)
    assert exc.value.code == "TL-4001"
    assert exc.value.detail["required"] == "qwen"


def test_recipe_rejects_bad_types_and_out_of_range_values():
    bad_type = dict(by_id("rc_base_qv"), batch_size="two")
    with pytest.raises(ApiError) as exc:
        normalize_recipe(bad_type)
    assert exc.value.code == "TL-4001"
    assert "类型" in exc.value.message

    bad_range = dict(by_id("rc_base_qv"), cutoff_len=32, lr=0)
    with pytest.raises(ApiError) as exc:
        normalize_recipe(bad_range)
    assert set(exc.value.detail["invalid"]) == {"cutoff_len", "lr"}


def test_dry_run_writes_config_dataset_info_and_no_summary(tmp_path):
    recipe = by_id("rc_base_qv")
    out = tmp_path / "adapter"
    result = train(recipe, DEMO, out, max_steps=11, seed=7, dry_run=True)

    assert result["dry_run"] is True
    config = result["config"]
    assert config["quantization_bit"] == 4
    assert config["template"] == "qwen"
    assert config["dataset"] == "ticket_sft"
    assert config["cutoff_len"] == 1024
    assert config["per_device_train_batch_size"] == 2
    assert config["gradient_accumulation_steps"] == 4
    assert config["max_steps"] == 11
    assert config["seed"] == 7

    # 数据集与模型输出目录分开：避免 overwrite_output_dir 清空训练数据
    data_dir = tmp_path / "adapter-data"
    assert result["dataset_dir"] == str(data_dir)
    assert (out / "llamafactory.yaml").exists()
    assert (data_dir / "train.jsonl").exists()
    info = json.loads((data_dir / "dataset_info.json").read_text(encoding="utf-8"))
    assert info["ticket_sft"]["file_name"] == "train.jsonl"
    assert info["ticket_sft"]["columns"] == {"prompt": "instruction", "query": "input", "response": "output"}
    assert not (out / "train_summary.json").exists()


def test_degradation_follows_documented_order():
    plan = [
        {"batch_size": item["batch_size"], "grad_accum": item["grad_accum"], "cutoff_len": item["cutoff_len"]}
        for item in plan_degradations(by_id("rc_base_qv"))
    ]
    assert plan == [
        {"batch_size": 2, "grad_accum": 4, "cutoff_len": 1024},
        {"batch_size": 1, "grad_accum": 8, "cutoff_len": 1024},
        {"batch_size": 1, "grad_accum": 8, "cutoff_len": 512},
    ]


def test_low_vram_recipe_skips_meaningless_batch_reduction():
    plan = plan_degradations(by_id("rc_low_vram"))
    assert [(item["batch_size"], item["grad_accum"], item["cutoff_len"]) for item in plan] == [
        (1, 8, 512),
        (1, 8, 256),
    ]


def test_trainer_log_yields_loss_and_seconds_per_step(tmp_path):
    (tmp_path / "trainer_log.jsonl").write_text(
        "\n".join(
            json.dumps({"current_steps": step, "loss": loss, "elapsed_time": elapsed})
            for step, loss, elapsed in [(1, 2.0, 10.0), (5, 1.2, 30.0), (10, 0.8, 60.0)]
        ),
        encoding="utf-8",
    )
    stats = parse_trainer_log(tmp_path)
    assert stats["step"] == 10
    assert stats["loss_last"] == 0.8
    assert seconds_per_step(tmp_path, 10) == 5.56


def test_oom_marker_outside_tail_still_detected(tmp_path):
    log = tmp_path / "train-0.log"
    log.write_text("CUDA out of memory: tried to allocate 2.00 GiB\n" + ("x" * 20_000), encoding="utf-8")
    assert log_contains_oom(log) is True
    assert log_contains_oom(tmp_path / "missing.log") is False


def test_success_without_adapter_is_failure(tmp_path, monkeypatch):
    def fake_run(config, output_dir, log_path):
        output_dir.mkdir(parents=True, exist_ok=True)
        log_path.write_text("training finished\n", encoding="utf-8")
        return 0, "training finished", 9.8

    monkeypatch.setattr("worker.train.run_training", fake_run)
    with pytest.raises(ApiError) as exc:
        train(by_id("rc_base_qv"), DEMO, tmp_path / "out", max_steps=11)
    assert exc.value.code == "TL-5001"
    summary = json.loads((tmp_path / "out" / "train_summary.json").read_text(encoding="utf-8"))
    assert summary["status"] == "FAILED"
    assert summary["step"] is None


def test_step_mismatch_is_failure(tmp_path, monkeypatch):
    def fake_run(config, output_dir, log_path):
        fake_successful_run(output_dir, step=7)
        log_path.write_text("ok\n", encoding="utf-8")
        return 0, "ok", 9.8

    monkeypatch.setattr("worker.train.run_training", fake_run)
    with pytest.raises(ApiError) as exc:
        train(by_id("rc_base_qv"), DEMO, tmp_path / "out", max_steps=11)
    assert exc.value.detail == {"max_steps": 11, "actual_step": 7}


def test_successful_smoke_writes_real_step_and_metrics(tmp_path, monkeypatch):
    def fake_run(config, output_dir, log_path):
        fake_successful_run(output_dir, step=11)
        log_path.write_text("ok\n", encoding="utf-8")
        return 0, "ok", 9.8

    monkeypatch.setattr("worker.train.run_training", fake_run)
    summary = train(by_id("rc_base_qv"), DEMO, tmp_path / "out", max_steps=11)
    assert summary["status"] == "OK"
    assert summary["step"] == 11
    assert summary["peak_mem_gb"] == 9.8
    assert summary["s_per_step"] == 5.0
    assert summary["loss_last"] == 0.8
    assert summary["attempts"][0]["reason"] == "baseline"
    assert (tmp_path / "out" / "train_summary.json").exists()


def test_missing_cli_fails_without_half_baked_summary(tmp_path, monkeypatch):
    def _missing_cli():
        raise ApiError("TL-5001", "未找到 llamafactory-cli", {})

    monkeypatch.setattr("worker.train.llamafactory_cli", _missing_cli)
    recipe = by_id("rc_base_qv")
    with pytest.raises(ApiError) as exc:
        train(recipe, DEMO, tmp_path / "out", max_steps=1)
    assert exc.value.code == "TL-5001"
    assert not (tmp_path / "out" / "train_summary.json").exists()


def test_build_config_keeps_overrides_last():
    recipe = by_id("rc_base_qv")
    config = build_config(
        recipe, Path("data"), Path("out"), batch_size=1, grad_accum=8, cutoff_len=512, max_steps=11, seed=42
    )
    assert config["per_device_train_batch_size"] == 1
    assert config["gradient_accumulation_steps"] == 8
    assert config["cutoff_len"] == 512
    assert config["output_dir"] == str(Path("out"))
