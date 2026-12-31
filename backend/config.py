"""全局配置与限额（唯一来源，其余模块只引用）。"""

from __future__ import annotations

import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.getenv("TICKETLAB_DATA_DIR", PROJECT_ROOT / "data"))
DB_PATH = Path(os.getenv("TICKETLAB_DB", DATA_DIR / "app.db"))

RAW_DIR = DATA_DIR / "raw"
SPLITS_DIR = DATA_DIR / "splits"
ARTIFACT_DIR = DATA_DIR / "artifacts"
LOG_DIR = DATA_DIR / "logs"

MAX_UPLOAD_BYTES = 50 * 1024 * 1024
MAX_ROWS = 5000
CUTOFF_LEN = 1024
TRUNCATE_HARD_RATIO = 0.2
NEAR_DUP_THRESHOLD = 0.9
DUP_RATE_SOFT_LIMIT = 0.1
LEAK_SAMPLE_LIMIT = 20
ERROR_SAMPLE_LIMIT = 20

# 内部接口鉴权（06 §1）：worker 必须带 X-Worker-Token，缺失即拒
WORKER_TOKEN = os.getenv("TICKETLAB_WORKER_TOKEN", "local-worker-token")

ISSUE_TYPES = ("退款", "物流", "质量", "发票", "账号", "其他")
SENTIMENTS = ("positive", "neutral", "negative")
REQUIRED_OUTPUT_FIELDS = ("issue_type", "order_id", "sentiment", "refund_request", "product_category")


def ensure_dirs() -> None:
    for path in (DATA_DIR, RAW_DIR, SPLITS_DIR, ARTIFACT_DIR, LOG_DIR):
        path.mkdir(parents=True, exist_ok=True)
