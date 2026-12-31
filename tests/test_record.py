import json
from pathlib import Path

import pytest

from backend.db import init_db
from evals import compare
from evals.record import check, diff, verify_report

from test_eval_compare import make_frozen, responses_for, write_config, write_responses


@pytest.fixture
def conn():
    connection = init_db()
    yield connection
    connection.close()


def build_experiment(tmp_path: Path, conn) -> tuple[Path, Path]:
    frozen = make_frozen(tmp_path)
    base = write_responses(tmp_path / "base.jsonl", responses_for(frozen, correct=False))
    cand = write_responses(tmp_path / "cand.jsonl", responses_for(frozen, correct=True))
    config = write_config(tmp_path, frozen, base, cand, exp_id="exp_record", write_experiment=True)
    summary = compare.run(config, conn=conn, experiments_dir=tmp_path / "experiments")
    exp_dir = tmp_path / "experiments" / "exp_record"
    assert summary["run_yaml"] == str(exp_dir / "run.yaml")
    return exp_dir, frozen


def test_check_passes_on_generated_record(tmp_path, conn):
    exp_dir, frozen = build_experiment(tmp_path, conn)
    result = check(exp_dir / "run.yaml", frozen)
    assert result["ok"] is True
    assert result["missing"] == [] and result["problems"] == []
    assert result["key_fields"]["n_samples"] == 8
    frozen.chmod(0o666)


def test_check_detects_missing_field(tmp_path, conn):
    exp_dir, frozen = build_experiment(tmp_path, conn)
    run_file = exp_dir / "run.yaml"
    import yaml

    data = yaml.safe_load(run_file.read_text(encoding="utf-8"))
    data["review"].pop("notes")
    run_file.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")

    result = check(run_file, frozen)
    assert result["ok"] is False
    assert "review.notes" in result["missing"]
    frozen.chmod(0o666)


def test_check_detects_result_mismatch_against_db(tmp_path, conn):
    exp_dir, frozen = build_experiment(tmp_path, conn)
    run_file = exp_dir / "run.yaml"
    import yaml

    data = yaml.safe_load(run_file.read_text(encoding="utf-8"))
    data["result"]["em_a"] = round(data["result"]["em_a"] + 0.1, 4)
    run_file.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")

    result = check(run_file, frozen)
    assert result["ok"] is False
    assert any("result.em_a" in item for item in result["problems"])
    frozen.chmod(0o666)


def test_check_detects_frozen_hash_mismatch(tmp_path, conn):
    exp_dir, frozen = build_experiment(tmp_path, conn)
    frozen.chmod(0o666)
    frozen.write_text(frozen.read_text(encoding="utf-8") + "\n", encoding="utf-8")

    result = check(exp_dir / "run.yaml", frozen)
    assert result["ok"] is False
    assert any("FZ-04" in item for item in result["problems"])


def test_verify_report_matches_conclusion(tmp_path, conn):
    exp_dir, frozen = build_experiment(tmp_path, conn)
    assert verify_report(exp_dir)["ok"] is True

    report = exp_dir / "report.md"
    text = report.read_text(encoding="utf-8")
    report.write_text(text.replace("结论：IMPROVED", "结论：INCONCLUSIVE"), encoding="utf-8")
    result = verify_report(exp_dir)
    assert result["ok"] is False
    assert any("结论" in item for item in result["problems"])
    frozen.chmod(0o666)


def test_diff_lists_changes(tmp_path, conn):
    exp_dir, frozen = build_experiment(tmp_path, conn)
    original = exp_dir / "run.yaml"
    copy = tmp_path / "run_b.yaml"
    import yaml

    data = yaml.safe_load(original.read_text(encoding="utf-8"))
    data["inference"]["max_new_tokens"] = 512
    copy.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")

    result = diff(original, copy)
    assert result["ok"] is True
    assert result["n_changes"] >= 1
    assert any(item["key"] == "inference.max_new_tokens" for item in result["changes"])
    frozen.chmod(0o666)
