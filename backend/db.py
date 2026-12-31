"""SQLite 连接与建表（07 §6，8 张表）。"""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

from backend.config import DB_PATH, ensure_dirs


def fingerprint(dataset_id: str, recipe_id: str) -> str:
    """幂等体指纹（05 §1.3）：只由 dataset_id 与 recipe_id 决定。"""
    return hashlib.sha256(f"{dataset_id}|{recipe_id}".encode()).hexdigest()

DDL = """
CREATE TABLE IF NOT EXISTS dataset (
  dataset_id   TEXT PRIMARY KEY,
  name         TEXT NOT NULL,
  path         TEXT NOT NULL,
  sha256       TEXT NOT NULL UNIQUE,
  row_count    INTEGER NOT NULL DEFAULT 0,
  state        TEXT NOT NULL,
  approved_at  TEXT,
  created_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS data_report (
  report_id            TEXT PRIMARY KEY,
  dataset_id           TEXT NOT NULL REFERENCES dataset(dataset_id),
  dup_rate             REAL NOT NULL,
  len_p50              INTEGER NOT NULL,
  len_p95              INTEGER NOT NULL,
  truncate_ratio       REAL NOT NULL,
  schema_error_count   INTEGER NOT NULL,
  leak_count           INTEGER NOT NULL,
  hard_errors_json     TEXT NOT NULL DEFAULT '[]',
  warnings_json        TEXT NOT NULL DEFAULT '[]',
  error_samples_json   TEXT NOT NULL DEFAULT '[]',
  created_at           TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS recipe (
  recipe_id    TEXT PRIMARY KEY,
  name         TEXT NOT NULL,
  base_model   TEXT NOT NULL,
  template     TEXT NOT NULL,
  lora_target  TEXT NOT NULL,
  lora_rank    INTEGER NOT NULL,
  lora_alpha   INTEGER NOT NULL,
  lr           REAL NOT NULL,
  epochs       INTEGER NOT NULL,
  batch_size   INTEGER NOT NULL,
  grad_accum   INTEGER NOT NULL,
  cutoff_len   INTEGER NOT NULL,
  is_active    INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS job (
  job_id           TEXT PRIMARY KEY,
  idempotency_key  TEXT NOT NULL UNIQUE,
  idem_fingerprint TEXT NOT NULL,
  dataset_id       TEXT NOT NULL REFERENCES dataset(dataset_id),
  recipe_id        TEXT NOT NULL REFERENCES recipe(recipe_id),
  state            TEXT NOT NULL,
  attempt          INTEGER NOT NULL DEFAULT 0,
  lease_owner      TEXT,
  lease_expires_at TEXT,
  stage_started_at TEXT,
  cancel_owner     TEXT,
  cancel_requested_at TEXT,
  current_stage    TEXT,
  recipe_snapshot  TEXT NOT NULL,
  dataset_sha256   TEXT NOT NULL,
  error_code       TEXT,
  error_message    TEXT,
  release_state    TEXT NOT NULL DEFAULT 'NOT_REQUESTED',
  created_at       TEXT NOT NULL,
  updated_at       TEXT NOT NULL,
  started_at       TEXT,
  finished_at      TEXT
);
CREATE INDEX IF NOT EXISTS idx_job_state ON job(state);

CREATE TABLE IF NOT EXISTS job_event (
  event_id   INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id     TEXT NOT NULL REFERENCES job(job_id),
  from_state TEXT,
  to_state   TEXT NOT NULL,
  attempt    INTEGER NOT NULL,
  note       TEXT,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS artifact (
  artifact_id TEXT PRIMARY KEY,
  job_id      TEXT NOT NULL REFERENCES job(job_id),
  kind        TEXT NOT NULL,
  path        TEXT NOT NULL,
  sha256      TEXT NOT NULL,
  size_bytes  INTEGER NOT NULL,
  meta_json   TEXT NOT NULL DEFAULT '{}',
  is_deleted  INTEGER NOT NULL DEFAULT 0,
  created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS eval_run (
  eval_run_id        TEXT PRIMARY KEY,
  job_id             TEXT NOT NULL REFERENCES job(job_id),
  split              TEXT NOT NULL,
  n_samples          INTEGER NOT NULL,
  independent_groups INTEGER NOT NULL,
  schema_pass_rate_a REAL NOT NULL,
  schema_pass_rate_b REAL NOT NULL,
  em_a REAL NOT NULL,
  em_b REAL NOT NULL,
  em_delta REAL NOT NULL,
  ci_low REAL NOT NULL,
  ci_high REAL NOT NULL,
  mcnemar_p REAL NOT NULL,
  macro_f1_a REAL NOT NULL,
  macro_f1_b REAL NOT NULL,
  conclusion         TEXT NOT NULL,
  created_at         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS eval_item (
  item_id      INTEGER PRIMARY KEY AUTOINCREMENT,
  eval_run_id  TEXT NOT NULL REFERENCES eval_run(eval_run_id),
  sample_id    TEXT NOT NULL,
  group_id     TEXT NOT NULL,
  input_text   TEXT NOT NULL,
  gold_json    TEXT NOT NULL,
  pred_a_json  TEXT,
  pred_b_json  TEXT,
  correct_a    INTEGER NOT NULL,
  correct_b    INTEGER NOT NULL,
  error_tag_a  TEXT,
  error_tag_b  TEXT,
  latency_a_ms INTEGER,
  latency_b_ms INTEGER
);
"""


JOB_NEW_COLUMNS = {
    "idem_fingerprint": "TEXT NOT NULL DEFAULT ''",
    "stage_started_at": "TEXT",
    "cancel_owner": "TEXT",
    "cancel_requested_at": "TEXT",
}


def _migrate(conn: sqlite3.Connection) -> None:
    """对已存在的库补列（CREATE TABLE IF NOT EXISTS 不会新增列）。"""
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(job)").fetchall()}
    for name, ddl in JOB_NEW_COLUMNS.items():
        if name not in columns:
            conn.execute(f"ALTER TABLE job ADD COLUMN {name} {ddl}")
    conn.commit()
    # 存量行回填：阶段起点缺失时用训练起点兜底，取消起点缺失时用最后更新时间兜底
    conn.execute(
        "UPDATE job SET stage_started_at = started_at"
        " WHERE stage_started_at IS NULL AND started_at IS NOT NULL"
        " AND state IN ('TRAINING','EVALUATING')"
    )
    conn.execute(
        "UPDATE job SET cancel_requested_at = updated_at"
        " WHERE cancel_requested_at IS NULL AND state = 'CANCEL_REQUESTED'"
    )
    pending = conn.execute(
        "SELECT job_id, dataset_id, recipe_id FROM job WHERE idem_fingerprint = ''"
    ).fetchall()
    for row in pending:
        conn.execute(
            "UPDATE job SET idem_fingerprint = ? WHERE job_id = ?",
            (fingerprint(row["dataset_id"], row["recipe_id"]), row["job_id"]),
        )
    if pending:
        conn.commit()


def connect(path: str | Path | None = None) -> sqlite3.Connection:
    target = Path(path) if path else DB_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(target, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db(path: str | Path | None = None) -> sqlite3.Connection:
    ensure_dirs()
    conn = connect(path)
    conn.executescript(DDL)
    conn.commit()
    _migrate(conn)
    sync_recipes(conn)
    return conn


def sync_recipes(conn: sqlite3.Connection) -> list[str]:
    """配方唯一来源是 configs/recipes/*.yaml（07 §7.1），启动时同步进 recipe 表。"""
    from backend.recipes import sync

    return sync(conn)


def get_conn():
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()
