"""W1 验收 fixture 的固化断言（09 §3.1）：一份全通过、一份必须被硬错误拦住。"""

from pathlib import Path

from backend.config import PROJECT_ROOT
from worker.data import audit_file

FIXTURES = PROJECT_ROOT / "fixtures"


def test_mixed_fixture_is_clean_and_has_five_metrics():
    result = audit_file(FIXTURES / "mixed.jsonl")
    assert result.hard_error_count == 0
    assert result.schema_error_count == 0
    assert result.dup_rate == 0.05
    assert result.truncate_ratio == 0.0
    assert result.len_p50 > 0 and result.len_p95 >= result.len_p50
    assert result.leak_count == 0
    assert [w["code"] for w in result.warnings] == ["VR-08"]


def test_bad_fixture_reports_hard_errors_with_line_numbers():
    result = audit_file(FIXTURES / "bad_dataset.jsonl")
    assert result.schema_error_count == 4
    assert {item["line"] for item in result.hard_errors} == {1, 2, 3, 4}
    assert any(item["code"] == "VR-05" for item in result.hard_errors)
