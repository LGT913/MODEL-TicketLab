import json
from pathlib import Path

import pytest

from backend.errors import ApiError
from worker.split import assign_groups, freeze_split, read_jsonl, split_file, split_rows, verify_frozen


def make_gold(index: int) -> dict:
    return {
        "issue_type": "物流",
        "order_id": f"SF{1000000000 + index}",
        "sentiment": "negative",
        "refund_request": False,
        "product_category": "耳机",
    }


def make_rows(groups: int = 10, size: int = 4) -> list[dict]:
    rows = []
    for group in range(groups):
        for member in range(size):
            index = group * size + member
            rows.append(
                {
                    "sample_id": f"s_{index:04d}",
                    "input": f"客户：我{index}号下单的耳机物流一直不更新，请帮忙查一下，订单号 SF{1000000000 + index}",
                    "source_id": f"src_{group:03d}",
                    "gold": make_gold(index),
                }
            )
    return rows


def write_input(path: Path, rows: list[dict]) -> Path:
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    return path


def build_split(tmp_path: Path) -> tuple[Path, dict]:
    source = write_input(tmp_path / "clean.jsonl", make_rows())
    meta = split_file(source, tmp_path / "splits", seed=42)
    return tmp_path / "splits", meta


def test_group_not_split_across_sets():
    buckets, meta = split_rows(make_rows(), seed=42)
    placement: dict[str, set[str]] = {}
    for name, items in buckets.items():
        for row in items:
            placement.setdefault(row["group_id"], set()).add(name)
    assert all(len(names) == 1 for names in placement.values())
    assert sum(meta["files"][name]["rows"] for name in buckets) == 40
    assert meta["files"]["test"]["groups"] == len({r["group_id"] for r in buckets["test"]})


def test_split_is_deterministic_and_seed_sensitive():
    first, _ = split_rows(make_rows(), seed=42)
    second, _ = split_rows(make_rows(), seed=42)
    third, _ = split_rows(make_rows(), seed=7)
    ids = lambda buckets: {name: [r["sample_id"] for r in items] for name, items in buckets.items()}
    assert ids(first) == ids(second)
    assert ids(first) != ids(third)


def test_near_duplicate_rows_share_group():
    rows = make_rows(groups=4, size=2)
    rows.append(
        {
            "sample_id": "s_dup",
            "input": "客户：我3号下单的耳机物流一直不更新，请帮忙查一下，订单号 SF1000000003！",
            "gold": make_gold(3),
        }
    )
    groups = assign_groups(rows)
    target = next(i for i, row in enumerate(rows) if row["sample_id"] == "s_0003")
    assert groups[-1] == groups[target]


def test_split_file_writes_meta_hashes(tmp_path):
    splits_dir, meta = build_split(tmp_path)
    for name in ("train", "val", "test"):
        file = splits_dir / f"{name}.jsonl"
        assert file.exists()
        assert meta["files"][name]["sha256"]
        assert len(read_jsonl(file)) == meta["files"][name]["rows"]
    assert meta["seed"] == 42
    assert (splits_dir / "split_meta.json").exists()


def test_freeze_writes_three_fields_and_readonly(tmp_path):
    splits_dir, _ = build_split(tmp_path)
    frozen = splits_dir / "test_frozen.jsonl"
    result = freeze_split(splits_dir / "test.jsonl", frozen, changelog=tmp_path / "CHANGELOG.md")
    lines = read_jsonl(frozen)
    assert result["n_samples"] == len(lines)
    assert all(set(line) == {"sample_id", "input", "gold"} for line in lines)
    assert (splits_dir / "test_frozen.sha256").exists()
    assert verify_frozen(frozen) == []
    with pytest.raises(PermissionError):
        with frozen.open("a", encoding="utf-8"):
            pass
    assert "冻结" in (tmp_path / "CHANGELOG.md").read_text(encoding="utf-8")
    frozen.chmod(0o666)


def test_freeze_twice_requires_force(tmp_path):
    splits_dir, _ = build_split(tmp_path)
    frozen = splits_dir / "test_frozen.jsonl"
    freeze_split(splits_dir / "test.jsonl", frozen, changelog=tmp_path / "CHANGELOG.md")
    with pytest.raises(ApiError) as exc:
        freeze_split(splits_dir / "test.jsonl", frozen, changelog=tmp_path / "CHANGELOG.md")
    assert exc.value.code == "TL-4091"

    again = freeze_split(splits_dir / "test.jsonl", frozen, force=True, changelog=tmp_path / "CHANGELOG.md")
    assert again["forced"] is True
    frozen.chmod(0o666)


def test_freeze_rejects_invalid_gold(tmp_path):
    source = write_input(
        tmp_path / "bad.jsonl",
        [{"sample_id": "s_1", "input": "客户：耳机没到", "gold": {"issue_type": "物流"}}],
    )
    with pytest.raises(ApiError) as exc:
        freeze_split(source, tmp_path / "test_frozen.jsonl", changelog=tmp_path / "CHANGELOG.md")
    assert exc.value.code == "TL-4001"
    assert exc.value.detail["problems"]


def test_small_test_split_warns():
    rows = make_rows(groups=6, size=3)
    _, meta = split_rows(rows, seed=42)
    assert meta["warnings"]
