import pytest

from backend.config import RAW_DIR
from backend.errors import ApiError
from backend.storage import safe_resolve


def test_safe_resolve_inside_base():
    path = safe_resolve(RAW_DIR, "abc.jsonl")
    assert path.parent == RAW_DIR.resolve()


@pytest.mark.parametrize("candidate", ["../app.db", "../../etc/passwd", "sub/../../app.db"])
def test_safe_resolve_rejects_escape(candidate):
    with pytest.raises(ApiError) as exc:
        safe_resolve(RAW_DIR, candidate)
    assert exc.value.code == "TL-4001"
