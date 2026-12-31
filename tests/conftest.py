import json
import os
import tempfile
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="ticketlab_"))
os.environ["TICKETLAB_DATA_DIR"] = str(_TMP)
os.environ["TICKETLAB_DB"] = str(_TMP / "app.db")
os.environ["TICKETLAB_SCHEDULER"] = "0"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from backend.app import create_app  # noqa: E402
from backend.profiles import validate_payload  # noqa: E402

API = "/api/v1"
PROFILE = {"profile_id": "ticket_extract", "profile_version": "1"}


def make_payload(text: str, output: dict | None = None) -> dict:
    payload = output if output is not None else {
        "issue_type": "物流",
        "order_id": None,
        "sentiment": "negative",
        "refund_request": True,
        "product_category": "耳机",
    }
    return {"instruction": "你是客服工单信息抽取助手", "input": text, "output": json.dumps(payload, ensure_ascii=False)}


def to_jsonl(rows: list[dict]) -> bytes:
    return ("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n").encode("utf-8")


def upload(
    client: TestClient,
    rows: list[dict],
    filename: str = "tickets.jsonl",
    name: str = "测试集",
    profile_id: str = PROFILE["profile_id"],
    profile_version: str = PROFILE["profile_version"],
):
    return client.post(
        f"{API}/datasets",
        files={"file": (filename, to_jsonl(rows), "application/jsonl")},
        data={"name": name, "profile_id": profile_id, "profile_version": profile_version},
    )


@pytest.fixture(scope="session")
def client():
    from backend.config import WORKER_TOKEN

    headers = {"X-Worker-Token": WORKER_TOKEN}
    with TestClient(create_app(), headers=headers) as c:
        yield c


@pytest.fixture(scope="session")
def data_dir() -> Path:
    return _TMP
