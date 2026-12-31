"""SQLite 连接与建表（07 §6，9 张表，含 profile）。"""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path

from backend.config import DB_PATH, ensure_dirs
from backend.profiles import job_fingerprint


def fingerprint(
    profile_id: str,
    profile_version: int | str,
    definition_sha256: str,
    dataset_id: str,
    recipe_id: str,
) -> str:
    """幂等体指纹（05 §1.3.1）：profile 三元组 + dataset + recipe 的结构化编码。"""
    return job_fingerprint(profile_id, profile_version, definition_sha256, dataset_id, recipe_id)


DDL = """
CREATE TABLE IF NOT EXISTS profile (
  profile_id         TEXT NOT NULL,
  version            INTEGER NOT NULL,
  status             TEXT NOT NULL,
  definition_json    TEXT NOT NULL,
  definition_sha256  TEXT NOT NULL,
  example            INTEGER NOT NULL DEFAULT 0,
  source             TEXT NOT NULL,
  created_at         TEXT NOT NULL,
  activated_at       TEXT,
  disabled_at        TEXT,
  disable_reason     TEXT,
  PRIMARY KEY (profile_id, version)
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_profile_one_active
  ON profile(profile_id) WHERE status = 'ACTIVE';

-- 定义不可变 + 状态枚举：由库兜底，避免任何代码路径（含手工 SQL）改到 definition_json
CREATE TRIGGER IF NOT EXISTS trg_profile_definition_frozen
BEFORE UPDATE OF profile_id, version, definition_json, definition_sha256, example, source ON profile
BEGIN
  SELECT RAISE(ABORT, 'PROFILE_DEFINITION_FROZEN');
END;
CREATE TRIGGER IF NOT EXISTS trg_profile_status_insert
BEFORE INSERT ON profile
WHEN NEW.status NOT IN ('PROFILE_DRAFT', 'ACTIVE', 'DISABLED')
BEGIN
  SELECT RAISE(ABORT, 'PROFILE_STATUS_INVALID');
END;
CREATE TRIGGER IF NOT EXISTS trg_profile_status_update
BEFORE UPDATE OF status ON profile
WHEN NEW.status NOT IN ('PROFILE_DRAFT', 'ACTIVE', 'DISABLED')
BEGIN
  SELECT RAISE(ABORT, 'PROFILE_STATUS_INVALID');
END;

CREATE TABLE IF NOT EXISTS dataset (
  dataset_id       TEXT PRIMARY KEY,
  profile_id       TEXT NOT NULL,
  profile_version  INTEGER NOT NULL,
  name             TEXT NOT NULL,
  path             TEXT NOT NULL,
  sha256           TEXT NOT NULL,
  row_count        INTEGER NOT NULL DEFAULT 0,
  state            TEXT NOT NULL,
  approved_at      TEXT,
  created_at       TEXT NOT NULL,
  FOREIGN KEY (profile_id, profile_version) REFERENCES profile(profile_id, version),
  UNIQUE (sha256, profile_id, profile_version)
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
  field_dist_json      TEXT NOT NULL DEFAULT '{}',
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
  profile_id       TEXT NOT NULL,
  profile_version  INTEGER NOT NULL,
  definition_sha256 TEXT NOT NULL,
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
  finished_at      TEXT,
  FOREIGN KEY (profile_id, profile_version) REFERENCES profile(profile_id, version),
  CHECK (definition_sha256 <> '')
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
  job_id             TEXT REFERENCES job(job_id),   -- CLI 回放验证可为 NULL；API 发起的评测必须带 job_id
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
  conclusion_reason  TEXT NOT NULL DEFAULT '',
  error_counts_json  TEXT NOT NULL DEFAULT '{}',
  test_frozen_sha256 TEXT NOT NULL DEFAULT '',
  baseline_model     TEXT NOT NULL DEFAULT '',
  candidate_model    TEXT NOT NULL DEFAULT '',
  exp_id             TEXT NOT NULL DEFAULT '',
  backend            TEXT NOT NULL DEFAULT 'peft',  -- peft=正式推理；replay=链路回放，不得作结论
  formal             INTEGER NOT NULL DEFAULT 1,    -- 0 表示回放/自检，不进入正式结果列表
  invalidated        INTEGER NOT NULL DEFAULT 0,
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

EVAL_TABLES = DDL[DDL.index("CREATE TABLE IF NOT EXISTS eval_run") :]

EVAL_NEW_COLUMNS = {
    "conclusion_reason": "TEXT NOT NULL DEFAULT ''",
    "error_counts_json": "TEXT NOT NULL DEFAULT '{}'",
    "test_frozen_sha256": "TEXT NOT NULL DEFAULT ''",
    "baseline_model": "TEXT NOT NULL DEFAULT ''",
    "candidate_model": "TEXT NOT NULL DEFAULT ''",
    "exp_id": "TEXT NOT NULL DEFAULT ''",
    "backend": "TEXT NOT NULL DEFAULT 'peft'",
    "formal": "INTEGER NOT NULL DEFAULT 1",
    "invalidated": "INTEGER NOT NULL DEFAULT 0",
}

FORMAL_TEST_INDEX = (
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_eval_run_formal_test"
    " ON eval_run(exp_id) WHERE split = 'TEST' AND formal = 1 AND invalidated = 0"
)

PROFILE_COLUMNS = {
    "dataset": {
        "profile_id": "TEXT NOT NULL DEFAULT ''",
        "profile_version": "INTEGER NOT NULL DEFAULT 0",
    },
    "job": {
        "profile_id": "TEXT NOT NULL DEFAULT ''",
        "profile_version": "INTEGER NOT NULL DEFAULT 0",
        "definition_sha256": "TEXT NOT NULL DEFAULT ''",
    },
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    except sqlite3.DatabaseError:
        return set()


def _migrate_profile_columns(conn: sqlite3.Connection) -> None:
    """旧库（无 profile 列）：空表直接重建；有数据则标记不可验证，严禁伪造三元组（07 §6）。"""
    dataset_columns = _columns(conn, "dataset")
    job_columns = _columns(conn, "job")
    if not dataset_columns and not job_columns:
        return  # 全新库：交给 executescript(DDL) 建表

    missing = {
        table: [name for name in columns if name not in existing]
        for table, columns, existing in (
            ("dataset", PROFILE_COLUMNS["dataset"], dataset_columns),
            ("job", PROFILE_COLUMNS["job"], job_columns),
        )
        if existing
    }
    if not any(missing.values()):
        return

    ds_count = conn.execute("SELECT COUNT(*) AS c FROM dataset").fetchone()["c"] if dataset_columns else 0
    job_count = conn.execute("SELECT COUNT(*) AS c FROM job").fetchone()["c"] if job_columns else 0
    if ds_count == 0 and job_count == 0:
        conn.executescript(
            "DROP TABLE IF EXISTS artifact;"
            "DROP TABLE IF EXISTS job_event;"
            "DROP TABLE IF EXISTS job;"
            "DROP TABLE IF EXISTS data_report;"
            "DROP TABLE IF EXISTS dataset;"
        )
        conn.commit()
        return

    for table, names in missing.items():
        for name in names:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {PROFILE_COLUMNS[table][name]}")
    conn.commit()

    # 无法证明当时用的是哪份定义：数据集置 REJECTED 并写明不可验证，不臆造 (profile_id, version)
    legacy = conn.execute("SELECT dataset_id FROM dataset WHERE profile_id = ''").fetchall()
    for row in legacy:
        conn.execute("UPDATE dataset SET state = 'REJECTED' WHERE dataset_id = ?", (row["dataset_id"],))
        conn.execute(
            "INSERT INTO data_report (report_id, dataset_id, dup_rate, len_p50, len_p95, truncate_ratio,"
            " schema_error_count, leak_count, hard_errors_json, warnings_json, error_samples_json, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "rep_" + uuid.uuid4().hex[:12],
                row["dataset_id"],
                0.0,
                0,
                0,
                0.0,
                0,
                0,
                json.dumps(
                    [{"code": "PROFILE_UNVERIFIABLE", "reason": "no_profile_columns"}], ensure_ascii=False
                ),
                "[]",
                "[]",
                _now(),
            ),
        )
    conn.commit()
    if legacy:
        print(f"[db] 旧库 {len(legacy)} 个数据集缺少 profile 绑定，已置 REJECTED 并标记 PROFILE_UNVERIFIABLE")
    print("[db] 旧库已补 profile 列；旧 job 的 definition_sha256 为空，不会被 worker 领取")


def _migrate_profile_table(conn: sqlite3.Connection) -> None:
    """profile 停用时间/原因列（M14 新增，06 §3.14.4 响应需要 disabled_at）。"""
    columns = _columns(conn, "profile")
    for name in ("disabled_at", "disable_reason"):
        if columns and name not in columns:
            conn.execute(f"ALTER TABLE profile ADD COLUMN {name} TEXT")
    conn.commit()


def _migrate_data_report(conn: sqlite3.Connection) -> None:
    columns = _columns(conn, "data_report")
    if columns and "field_dist_json" not in columns:
        conn.execute("ALTER TABLE data_report ADD COLUMN field_dist_json TEXT NOT NULL DEFAULT '{}'")
        conn.commit()


def _migrate_eval(conn: sqlite3.Connection) -> None:
    """eval 表是 M3 新增：旧库的 `job_id NOT NULL` 无法 ALTER，空表直接重建。"""
    info = conn.execute("PRAGMA table_info(eval_run)").fetchall()
    if not info:
        return
    job_column = next((row for row in info if row["name"] == "job_id"), None)
    if job_column is not None and job_column["notnull"]:
        used = conn.execute("SELECT COUNT(*) AS c FROM eval_item").fetchone()["c"]
        used += conn.execute("SELECT COUNT(*) AS c FROM eval_run").fetchone()["c"]
        if used == 0:
            conn.executescript("DROP TABLE eval_item; DROP TABLE eval_run;")
            conn.executescript(EVAL_TABLES)
            conn.commit()
            return
        print("[db] eval_run.job_id 仍为 NOT NULL 且已有评测数据，跳过重建迁移")
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(eval_run)").fetchall()}
    for name, ddl in EVAL_NEW_COLUMNS.items():
        if name not in columns:
            conn.execute(f"ALTER TABLE eval_run ADD COLUMN {name} {ddl}")
    try:
        conn.execute(FORMAL_TEST_INDEX)
    except sqlite3.IntegrityError:
        print("[db] 存量 TEST 记录存在重复 exp_id，正式 TEST 唯一索引未建立；请清理后重启")
    conn.commit()


JOB_NEW_COLUMNS = {
    "idem_fingerprint": "TEXT NOT NULL DEFAULT ''",
    "stage_started_at": "TEXT",
    "cancel_owner": "TEXT",
    "cancel_requested_at": "TEXT",
}


def _migrate(conn: sqlite3.Connection) -> None:
    """对已存在的库补列（CREATE TABLE IF NOT EXISTS 不会新增列）。"""
    columns = _columns(conn, "job")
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
        "SELECT job_id, profile_id, profile_version, definition_sha256, dataset_id, recipe_id"
        " FROM job WHERE idem_fingerprint = '' AND definition_sha256 <> ''"
    ).fetchall()
    for row in pending:
        conn.execute(
            "UPDATE job SET idem_fingerprint = ? WHERE job_id = ?",
            (
                fingerprint(
                    row["profile_id"],
                    row["profile_version"],
                    row["definition_sha256"],
                    row["dataset_id"],
                    row["recipe_id"],
                ),
                row["job_id"],
            ),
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
    _migrate_profile_columns(conn)
    conn.executescript(DDL)
    conn.commit()
    _migrate_profile_table(conn)
    _migrate_data_report(conn)
    _migrate(conn)
    _migrate_eval(conn)
    sync_profiles(conn)
    sync_recipes(conn)
    return conn


def sync_profiles(conn: sqlite3.Connection) -> list[dict]:
    """内置 profile 启动导入（07 §6，幂等）；导入错误在日志与 /healthz 可见。"""
    from backend.profiles import register_builtin

    return register_builtin(conn)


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
