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

# 本地推理端（06 §3.13 预览）：Ollama 只在本机监听，两路都超时才判 TL-5041
OLLAMA_HOST = os.getenv("OLLAMA_HOST", "http://127.0.0.1:11434")
PREVIEW_MAX_CHARS = 2000
PREVIEW_TIMEOUT_SECONDS = 60.0

# peft 预览只加载 data/ 下的本地模型目录，或下面已登记的基础模型（离线加载，不隐式联网）
PEFT_MODEL_ALLOW = frozenset(
    item.strip() for item in os.getenv("TICKETLAB_PEFT_MODELS", "Qwen/Qwen2.5-1.5B-Instruct").split(",") if item.strip()
)

# 字段定义唯一来源是 profile（07 §1）：代码内不保留任何字段/枚举常量。


def ensure_dirs() -> None:
    for path in (DATA_DIR, RAW_DIR, SPLITS_DIR, ARTIFACT_DIR, LOG_DIR):
        path.mkdir(parents=True, exist_ok=True)
