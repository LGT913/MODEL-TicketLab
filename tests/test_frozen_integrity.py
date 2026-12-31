import json
from pathlib import Path

from worker.split import freeze_split, split_file, verify_frozen


def write_input(path: Path, rows: list[dict]) -> Path:
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    return path


def make_rows(groups: int = 12, size: int = 3) -> list[dict]:
    rows = []
    for group in range(groups):
        for member in range(size):
            index = group * size + member
            rows.append(
                {
                    "sample_id": f"s_{index:04d}",
                    "input": f"客户：订单 SF{1000000000 + index} 的耳机有杂音，希望换货处理",
                    "source_id": f"src_{group:03d}",
                    "gold": {
                        "issue_type": "质量",
                        "order_id": f"SF{1000000000 + index}",
                        "sentiment": "negative",
                        "refund_request": False,
                        "product_category": "耳机",
                    },
                }
            )
    return rows


def build_frozen(tmp_path: Path) -> Path:
    splits = tmp_path / "splits"
    splits.mkdir(exist_ok=True)
    source = write_input(tmp_path / "clean.jsonl", make_rows())
    split_file(source, splits, seed=42)
    frozen = splits / "test_frozen.jsonl"
    freeze_split(splits / "test.jsonl", frozen, changelog=tmp_path / "CHANGELOG.md")
    return frozen


def test_generated_frozen_passes_fz_checks(tmp_path):
    frozen = build_frozen(tmp_path)
    assert verify_frozen(frozen) == []
    frozen.chmod(0o666)


def test_tampered_frozen_breaks_hash(tmp_path):
    frozen = build_frozen(tmp_path)
    frozen.chmod(0o666)
    lines = frozen.read_text(encoding="utf-8").splitlines()
    payload = json.loads(lines[0])
    payload["input"] = "被篡改的一句话"
    lines[0] = json.dumps(payload, ensure_ascii=False)
    frozen.write_text("\n".join(lines) + "\n", encoding="utf-8")

    problems = verify_frozen(frozen)
    assert any("FZ-02" in item for item in problems)


def test_extra_field_breaks_fz01(tmp_path):
    frozen = build_frozen(tmp_path)
    frozen.chmod(0o666)
    lines = frozen.read_text(encoding="utf-8").splitlines()
    payload = json.loads(lines[0])
    payload["source_id"] = "src_999"
    lines[0] = json.dumps(payload, ensure_ascii=False)
    frozen.write_text("\n".join(lines) + "\n", encoding="utf-8")
    frozen.with_suffix(".sha256").chmod(0o666)
    import hashlib

    frozen.with_suffix(".sha256").write_text(hashlib.sha256(frozen.read_bytes()).hexdigest() + "\n", encoding="utf-8")

    problems = verify_frozen(frozen)
    assert any("FZ-01" in item for item in problems)


def test_missing_manifest_breaks_fz03(tmp_path):
    frozen = build_frozen(tmp_path)
    meta = frozen.parent / "split_meta.json"
    data = json.loads(meta.read_text(encoding="utf-8"))
    data["frozen_manifest"] = None
    meta.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    problems = verify_frozen(frozen)
    assert any("FZ-03" in item for item in problems)
    frozen.chmod(0o666)


def test_writable_frozen_breaks_fz06(tmp_path):
    frozen = build_frozen(tmp_path)
    frozen.chmod(0o666)
    problems = verify_frozen(frozen)
    assert any("FZ-06" in item for item in problems)
