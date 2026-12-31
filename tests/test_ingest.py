import io

import pytest

from backend.errors import ApiError
from backend.ingest import read_limited


def test_read_limited_reads_all_under_limit():
    assert read_limited(io.BytesIO(b"abc" * 10), limit=100) == b"abc" * 10


def test_read_limited_rejects_oversize_without_full_buffering():
    payload = io.BytesIO(b"x" * (5 * 1024 * 1024))
    with pytest.raises(ApiError) as exc:
        read_limited(payload, limit=1024 * 1024)
    assert exc.value.code == "TL-4001"
