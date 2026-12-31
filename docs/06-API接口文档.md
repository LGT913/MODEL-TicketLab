# 06 API 接口文档

> 文档版本：v0.4　｜　日期：2026-12-31　｜　实现：FastAPI（自动生成 OpenAPI，`/docs` 可交互调试）
> 契约地位：本文件与代码中的 pydantic 模型**必须一致**；不一致以本文件为准，改代码补齐。
> v0.2 变更：§1 补幂等作用域与乐观并发；§3.4 补幂等语义表（含并发同键）；§3.7 改为取消矩阵与重试规则；§4.1~4.4 补 fencing 校验顺序与拒绝语义。
> v0.3 变更（2026-12-31）：新增 §3.14 profile 管理 4 个接口（列表/草案/确认/停用）与 §1.2 `TL-4093`；`POST /jobs` 入参新增必填 `profile_id`、返回体加 `profile_id`；幂等体指纹改为 `sha256(profile_id + profile_version + dataset_id + recipe_id)`。
> v0.4 变更（2026-12-31，M11 评审整改）：§3.12 发布改为只读手工路径；§3.8/§3.5 产物字段形状统一（`meta`、软删除过滤）并补 `/jobs/{id}/release`；§3.13 补严格入参、peft 白名单与 `local_files_only`、推理前配置校验、定义哈希重算复核、`diff.comparable`、严格 JSON、单路端到端 60 秒截止与 `INTERNAL_ERROR`。

---

## 1. 通用约定

| 项 | 约定 |
|---|---|
| 基础路径 | `http://127.0.0.1:8021/api/v1`（内部接口为 `/internal`，不带 v1） |
| 编码 | 请求/响应 `application/json; charset=utf-8`；上传为 `multipart/form-data` |
| 鉴权 | 前端接口：本地 `X-Local-Token`（与后端 `.env` 一致）；内部接口：`X-Worker-Token` |
| 幂等 | 创建训练任务必须带 `Idempotency-Key`（UUID4）；**作用域全局唯一、永久有效**；体指纹 = `sha256(profile_id + profile_version + dataset_id + recipe_id)`；同键同指纹返回原任务，同键异指纹 `TL-4002`；换数据、换配方或换方向必须换键（详见 3.4 与 [05 §1.3](./05-详细设计.md)） |
| 乐观并发 | 涉及状态变更的写接口可带 `If-Match: <state>`，与服务端当前状态不符时返回 `TL-4091` 并附 `detail.current_state` |
| 时间 | 全部 ISO8601 UTC，如 `2026-12-31T02:00:00Z` |
| 分页 | `page`（从 1 开始）、`page_size`（默认 20，上限 100），响应含 `total` |
| 追踪 | 响应头 `X-Trace-Id`，错误体 `trace_id` 同值，便于对日志 |
| 错误体 | 统一结构见 1.1，HTTP 状态码与业务错误码分离 |

### 1.1 错误响应结构

```json
{
  "code": "TL-4092",
  "message": "数据集未通过审批，无法创建训练任务",
  "detail": {"dataset_id": "ds_01H...", "state": "REJECTED", "hard_errors": 3},
  "trace_id": "b3f1c2"
}
```

### 1.2 错误码表

| 错误码 | HTTP | 含义 | 典型触发 |
|---|---|---|---|
| `TL-4001` | 400 | 参数/文件校验失败 | 非 JSONL、超 50 MB、超 5000 行、字段缺失 |
| `TL-4002` | 409 | 幂等键冲突（同键不同 body） | 重复提交但改了配方 |
| `TL-4041` | 404 | 资源不存在 | `job_id`、`dataset_id`、`eval_run_id` 不存在 |
| `TL-4091` | 409 | 非法状态迁移 | 对 `COMPLETED` 任务点取消、旧 worker 提交；profile 非法迁移（如对 `DISABLED` 执行 `confirm`、在有在途 job 时 `disable`） |
| `TL-4092` | 409 | 数据集未审批 | 未批准就创建任务 |
| `TL-4093` | 409 | profile 状态不允许该操作 | 用未确认草案（`PROFILE_DRAFT`）建任务、用已停用（`DISABLED`）的 profile 上传数据集或建任务、在有在途 job 时停用 profile；`detail.status` 或 `detail.reason` 给出原因（上传允许 `PROFILE_DRAFT`，见 §3.1） |
| `TL-4221` | 422 | 配方不可用 | `is_active=0` 或配方不存在 |
| `TL-5001` | 500 | 训练执行异常 | 子进程非 0 退出、日志缺失 |
| `TL-5002` | 500 | 产物缺失 | 评测时找不到适配器 |
| `TL-5031` | 503 | 训练节点不可达 | 无 worker 在线、内部接口超时 |
| `TL-5041` | 504 | 外部推理超时 | Ollama 响应超过 60 秒 |

---

## 2. 接口清单

| # | 方法 | 路径 | 说明 | 关联需求 |
|---|---|---|---|---|
| 1 | POST | `/datasets` | 上传 JSONL | FR-01 |
| 2 | GET | `/datasets` | 数据集列表 | FR-01 |
| 3 | GET | `/datasets/{dataset_id}` | 数据集详情 | FR-01 |
| 4 | POST | `/datasets/{dataset_id}/audit` | 重新质检 | FR-02 |
| 5 | GET | `/datasets/{dataset_id}/report` | 质检报告 | FR-02 |
| 6 | POST | `/datasets/{dataset_id}/approve` | 批准/拒绝 | FR-03 |
| 7 | GET | `/recipes` | 可用配方列表 | FR-04 |
| 8 | POST | `/jobs` | 创建训练任务（幂等） | FR-04 |
| 9 | GET | `/jobs` | 任务列表 | FR-05 |
| 10 | GET | `/jobs/{job_id}` | 任务详情 | FR-05 |
| 11 | GET | `/jobs/{job_id}/events` | 状态迁移事件 | FR-05 |
| 12 | POST | `/jobs/{job_id}/cancel` | 取消 | FR-05 |
| 13 | POST | `/jobs/{job_id}/retry` | 重试 | FR-12 |
| 14 | GET | `/jobs/{job_id}/artifacts` | 产物列表 | FR-10 |
| 15 | POST | `/jobs/{job_id}/eval` | 发起评测 | FR-07 |
| 16 | GET | `/evals/{eval_run_id}` | 评测汇总 | FR-08 |
| 17 | GET | `/evals/{eval_run_id}/items` | 逐题结果 | FR-08 |
| 18 | GET | `/jobs/{job_id}/release` | 发布状态（手工路径，只读） | FR-11 |
| 19 | POST | `/preview/compare` | 双路预览 | FR-09 |
| 20 | POST | `/internal/worker/claim` | worker 领取任务 | FR-06 |
| 21 | POST | `/internal/worker/{job_id}/heartbeat` | 心跳续租 | FR-12 |
| 22 | POST | `/internal/worker/{job_id}/result` | 提交产物 | FR-06 |
| 23 | POST | `/internal/worker/{job_id}/fail` | 上报失败 | FR-06 |
| 24 | POST | `/internal/worker/{job_id}/cancel-confirm` | worker 确认子进程已退出 | FR-05 |
| 25 | GET | `/profiles` | profile 列表（含 `example` 标记） | FR-13 |
| 26 | POST | `/profiles/draft` | 由自然语言描述生成 profile 草案 + 校验结果 | FR-13 |
| 27 | POST | `/profiles/{profile_id}/confirm` | 确认草案并启用（`PROFILE_DRAFT → ACTIVE`） | FR-14 |
| 28 | POST | `/profiles/{profile_id}/disable` | 停用 profile（`ACTIVE → DISABLED`） | FR-14 |

---

## 3. 接口详述

### 3.1 上传数据集 `POST /datasets`

- 请求：`multipart/form-data`，字段 `file`（必填，`.jsonl`，≤ 50 MB）、`name`（可选，≤ 64 字符）、`profile_id`（必填）、`profile_version`（必填，十进制整数）。
- 响应 `201`：

```json
{
  "dataset_id": "ds_20261231_01",
  "profile_id": "ticket_extract",
  "profile_version": 1,
  "name": "ticket_batch_01",
  "row_count": 812,
  "sha256": "9f2c...a1",
  "duplicate": false,
  "state": "AWAITING_APPROVAL",
  "report": {"dup_rate": 0.031, "schema_error_count": 0, "field_dist": {"issue_type": {"退款": 210}}},
  "created_at": "2026-12-31T02:10:00Z"
}
```

- 错误：`TL-4001`（格式/大小/行数、缺 `profile_id`/`profile_version`、版本不存在）、`TL-4093`（该版本 `DISABLED`，`detail.status=DISABLED`）。**`PROFILE_DRAFT` 允许上传**：FR-14 要求确认前必须有按该版本质检并获批的数据集；草案版本的数据集只能取证，不能建任务。
- 重复：同哈希 + 同 `(profile_id, profile_version)` 已存在时 HTTP `200`、`duplicate=true` 并返回原 `dataset_id`（附最新质检报告）；同哈希绑定不同 profile 版本则各自成数据集。
- 状态变化：无任务创建；`dataset.state` 落库初始为 `VALIDATING`，同步质检后为 `AWAITING_APPROVAL` 或 `REJECTED`。

### 3.2 质检报告 `GET /datasets/{dataset_id}/report`

```json
{
  "dataset_id": "ds_20261231_01",
  "row_count": 812,
  "max_rows_reached": false,
  "dup_rate": 0.031,
  "len_p50": 96,
  "len_p95": 240,
  "truncate_ratio": 0.008,
  "schema_error_count": 0,
  "leak_count": 0,
  "issue_type_dist": {"退款": 210, "物流": 180, "质量": 160, "发票": 120, "账号": 82, "其他": 60},
  "hard_errors": [],
  "warnings": [{"code": "W-DUP", "message": "重复率 3.1%，低于阈值 5%"}],
  "error_samples": [{"line": 17, "reason": "output 字段不是合法 JSON"}],
  "created_at": "2026-12-31T02:11:00Z"
}
```

- `hard_errors` 非空 → 数据集状态为 `REJECTED`；`warnings` 非空不影响审批（但需 `confirmed=true`）。
- 错误：`TL-4041`、`TL-4001`（报告未生成时返回 404 + 提示重新审计）。

### 3.3 审批 `POST /datasets/{dataset_id}/approve`

- 请求：`{"decision": "APPROVE" | "REJECT", "confirmed": false, "note": ""}`
- 响应 `200`：`{"dataset_id": "...", "state": "APPROVED", "approved_at": "..."}`
- 规则：存在硬错误 → `TL-4092`；仅软风险且 `confirmed=false` → `TL-4092`（`detail.reason="NEED_CONFIRM"`）。
- 状态变化：`AWAITING_APPROVAL → APPROVED`（数据集维度，非任务维度）。

### 3.4 创建训练任务 `POST /jobs`

- 请求头：`Idempotency-Key: <uuid4>`（必填）
- 请求体：`{"profile_id": "ticket_extract", "dataset_id": "ds_20261231_01", "recipe_id": "rc_base_qv"}`（`profile_id` 必填，且对应 profile 必须为 `ACTIVE`）
- 响应 `201`（首次）/ `200`（幂等命中）：

```json
{
  "job_id": "job_20261231_01",
  "state": "QUEUED",
  "attempt": 0,
  "profile_id": "ticket_extract",
  "profile_version": 1,
  "recipe_id": "rc_base_qv",
  "dataset_id": "ds_20261231_01",
  "release_state": "NOT_REQUESTED",
  "created_at": "2026-12-31T02:20:00Z"
}
```

- 错误：`TL-4002`、`TL-4092`、`TL-4221`、`TL-4093`（profile 非 `ACTIVE`，`detail.status` 给出 `PROFILE_DRAFT`/`DISABLED`）、`TL-5031`（无 worker 在线时也允许创建，仅提示排队）。
- 状态变化：无 → `QUEUED`；`job_event` 记一条 `CREATED`。

幂等语义（服务端必须逐条实现）：

| 请求情况 | HTTP | 响应 | 是否产生训练 |
|---|---|---|---|
| 首次提交 | `201` | 新 `job_id` | 是 |
| 同键 + 同指纹 | `200` | 原任务完整状态（`job_id`/`attempt`/`state` 一致） | 否 |
| 同键 + 异指纹 | `409` | `TL-4002` + `detail.existing_job_id` | 否 |
| 同键并发（两请求同时到达） | 一个 `201`、一个 `200` | 两者 `job_id` 相同 | 仅一次 |
| 原任务已终态（如 `COMPLETED`）后再提交同键 | `200` | 返回已完成任务，**不重训** | 否 |
| 想用新数据重跑 | — | 必须换新键，服务端不提供"改键复用" | — |
| 想换方向重跑（`profile_id`/`profile_version` 变化） | — | 同样必须换新键；指纹含 profile，复用旧键会被判成"同键异指纹"并返回 `TL-4002` | — |

并发实现约束：插入冲突（`IntegrityError`）时不得返回 5xx，必须回读已存在记录并返回 `200`（对应 [05 §1.7](./05-详细设计.md) R-01）。

### 3.5 任务详情 `GET /jobs/{job_id}`

```json
{
  "job_id": "job_20261231_01",
  "state": "TRAINING",
  "attempt": 1,
  "current_stage": "train",
  "progress": {"step": 120, "total_steps": 306, "epoch": 1.2, "loss_last": 0.842},
  "dataset_sha256": "9f2c...a1",
  "recipe_snapshot": {"id": "rc_base_qv", "lora_target": "q_proj,v_proj", "lr": 0.00005, "epochs": 3},
  "peak_mem_gb": 9.8,
  "s_per_step": 4.2,
  "error": null,
  "release_state": "NOT_REQUESTED",
  "created_at": "2026-12-31T02:20:00Z",
  "updated_at": "2026-12-31T02:26:00Z"
}
```

- 详情额外内嵌 `events` 与 `artifacts`；`artifacts` 与 §3.8 同形状（`kind/path/sha256/size_bytes/meta/created_at`），并同样过滤软删除行（`is_deleted=1` 不出现）。

### 3.6 事件流 `GET /jobs/{job_id}/events`

```json
{"items": [
  {"from": "QUEUED", "to": "TRAINING", "attempt": 1, "note": "claimed by worker-01", "at": "2026-12-31T02:21:00Z"},
  {"from": null, "to": "QUEUED", "attempt": 0, "note": "created", "at": "2026-12-31T02:20:00Z"}
], "total": 2}
```

### 3.7 取消 / 重试

`POST /jobs/{job_id}/cancel` 请求体：`{"reason": "可选，≤200 字"}`

| 当前状态 | HTTP | 结果 | 说明 |
|---|---|---|---|
| `QUEUED` | `200` | 直接 `CANCELED` | 未被领取，无需 worker 确认 |
| `TRAINING` / `EVALUATING` | `202` | `CANCEL_REQUESTED` | 服务端同时 `attempt+1` 撤销写回权，再通知 worker 停子进程；`EVALUATING` 时响应多一个 `cancel_note=TRAINING_COMPLETED`，表示训练产物已保留 |
| `CANCEL_REQUESTED` | `200` | 原样返回（幂等） | 重复点击不报错、不重复撤权 |
| `COMPLETED` / `FAILED` / `CANCELED` / `TIMED_OUT` | `409` | `TL-4091` + `detail.current_state` | 前端应提前禁用按钮 |
| 取消与 worker 结果同时到达（任务已达 `COMPLETED`） | `409` | `TL-4091`，`detail.reason="ALREADY_ADVANCED"` | 页面提示"任务已完成，取消未生效"，不得谎称已取消 |

`POST /jobs/{job_id}/retry`

- 允许状态：`FAILED`、`TIMED_OUT`；其它状态 → `TL-4091`（`CANCELED` 不支持续跑，需新建任务）。
- 响应 `200`：`{"state": "QUEUED", "attempt": 2, "reuse_adapter": true|false}`
- 规则：已有 `ADAPTER` 产物时 `reuse_adapter=true`，直接重新排队评测，**不重训**；`attempt` 在下次被领取时才 +1，重试本身不改 `attempt`。
- 被拒的旧写回：旧 worker 携带过期 `attempt` 提交 → `409 TL-4091` + `detail.required_attempt`，产物落 `orphan/` 不入库（见 [05 §1.4](./05-详细设计.md)）。

### 3.8 产物 `GET /jobs/{job_id}/artifacts`

```json
{"items": [
  {"kind": "ADAPTER", "path": "artifacts/job_20261231_01/adapter", "sha256": "ab12...", "size_bytes": 18432000},
  {"kind": "MERGED",  "path": "artifacts/job_20261231_01/merged",  "sha256": "cd34...", "size_bytes": 3080000000},
  {"kind": "GGUF",    "path": "artifacts/job_20261231_01/gguf/qwen-1.5b-q4_k_m.gguf", "sha256": "ef56...", "size_bytes": 1120000000}
]}
```

### 3.9 发起评测 `POST /jobs/{job_id}/eval`

- 请求：`{"split": "DEV" | "TEST"}`；`TEST` 只允许跑一次（重复请求返回已有 `eval_run_id` 并标 `reused=true`）。
- 响应 `202`：`{"eval_run_id": "ev_20261231_01", "state": "EVALUATING"}`
- 错误：`TL-5002`（适配器缺失）、`TL-4091`（任务未到 `TRAINING/COMPLETED`）。

### 3.10 评测汇总 `GET /evals/{eval_run_id}`

```json
{
  "eval_run_id": "ev_20261231_01",
  "job_id": "job_20261231_01",
  "split": "TEST",
  "n_samples": 120,
  "independent_groups": 104,
  "metrics": {
    "schema_pass_rate_a": 0.958, "schema_pass_rate_b": 1.0,
    "em_a": 0.442, "em_b": 0.508,
    "em_delta": 0.066, "ci_low": -0.008, "ci_high": 0.141,
    "mcnemar_p": 0.21,
    "macro_f1_a": 0.63, "macro_f1_b": 0.69
  },
  "conclusion": "INCONCLUSIVE",
  "conclusion_reason": "置信区间跨零（[-0.008, 0.141]），未观测到显著差异",
  "error_counts": {"a": {"INVALID_JSON": 5, "MISSING_FIELD": 2, "ENUM_OUT": 1, "VALUE_SHIFT": 3, "TIMEOUT": 0},
                   "b": {"INVALID_JSON": 1, "MISSING_FIELD": 1, "ENUM_OUT": 1, "VALUE_SHIFT": 2, "TIMEOUT": 0}},
  "test_frozen_sha256": "9a0c…",
  "invalidated": false,
  "baseline_model": "Qwen/Qwen2.5-1.5B-Instruct",
  "candidate_model": "job_20261231_01/adapter",
  "exp_id": "exp_pipeline_01",
  "backend": "peft",
  "formal": true,
  "created_at": "2026-12-31T02:40:00Z"
}
```

- `conclusion` 取值：`IMPROVED`（区间下界 > 0）/ `REGRESSED`（上界 < 0）/ `INCONCLUSIVE`（跨零）。判定用**入库精度**（4 位小数）后的 `ci_low/ci_high`，避免页面显示 `0.0000` 却判 `IMPROVED`。**页面必须展示 `conclusion`，不允许只显示差值。**
- `job_id` 可为 `null`：CLI 回放验证（`type: replay`）不绑定训练任务。
- `backend`：`peft`（真实推理）或 `replay`（链路回放）。`formal=false` 表示回放/自检，**不得作为实验结论引用**（12 §5.3），页面必须显式标注。
- `invalidated=true` 表示该记录已作废（泄漏处置或 `--force` 重评），结论不得引用。
- 列表：`GET /evals?limit=20` 只返回 `formal=1 且 invalidated=0` 的正式评测（`eval_run_id/exp_id/split/n_samples/em_delta/conclusion/backend/created_at`）；本机只有回放时用 `GET /evals?limit=20&include_replay=true` 查看。

### 3.11 逐题结果 `GET /evals/{eval_run_id}/items`

- 参数：`only_mismatch`（bool）、`error_tag`（`INVALID_JSON|MISSING_FIELD|ENUM_OUT|VALUE_SHIFT|TIMEOUT`）、`page`、`page_size`。
- 响应：`{"items":[{"sample_id":"s_017","input":"...","gold":{...},"pred_a":null,"pred_b":{...},"correct_a":false,"correct_b":true,"error_tag_a":"INVALID_JSON","error_tag_b":null,"latency_a_ms":812,"latency_b_ms":845}],"total":120,"page":1,"page_size":20,"mismatch_count":56,"mismatch_by_tag":{"INVALID_JSON":15,"MISSING_FIELD":15,"ENUM_OUT":13,"VALUE_SHIFT":13,"TIMEOUT":0}}`
- `mismatch_by_tag` 按**失败侧**标签分组，四类 + `TIMEOUT` 的计数之和恒等于 `mismatch_count`（TC-23）；`error_tag` 与 `only_mismatch` 同时使用时只保留失败侧命中该标签的样本。P5 默认展示四类按钮，`TIMEOUT` 仅在计数 > 0 时出现。

### 3.12 发布状态 `GET /jobs/{job_id}/release`（手工路径）

> 排期裁减（[09 §6](../09-开发计划与排期.md) 第 1 条）：合并 / GGUF / 量化 / `ollama create` 由人工搬运完成，**不提供一键部署接口**，因此没有 `POST /jobs/{job_id}/release`。

- 响应 `200`：

```json
{"job_id": "job_20261231_01", "release_state": "NOT_REQUESTED", "manual": true,
 "artifacts": [{"kind": "GGUF", "path": "artifacts/job_20261231_01/gguf/qwen-q4_k_m.gguf", "sha256": "ef56...", "size_bytes": 1120000000}]}
```

- `release_state` 取值 `NOT_REQUESTED`（默认）/ `EXPORTING` / `PUBLISHED` / `PUBLISH_FAILED`，由人工搬运后登记；失败不影响任务主体 `COMPLETED`（FR-11 第 1 条）。
- 关联风险：RISK-01（见 05 附录 A）。

### 3.13 双路预览 `POST /preview/compare`

- 请求：`{"input_text": "客户说订单还没收到，要求退款", "job_id": "job_20261231_01", "baseline": {"type":"ollama","model":"qwen2.5-1.5b-base"}, "candidate": {"type":"peft","model":"Qwen/Qwen2.5-1.5B-Instruct","adapter":"artifacts/job_20261231_01/adapter"}}`
- 方向快照：优先用 `job_id` 对应任务**冻结的 profile**（05 §1.2 第 172 行）；无 `job_id` 时必须给 `profile_id` + `profile_version`，否则 `TL-4001`。旧库任务无 `definition_sha256` → `TL-4093`（`reason=PROFILE_UNVERIFIABLE`）。
- 定义校验：服务端把库内 `definition_json` 重新算 `sha256(canonical_json)`，与登记值、任务快照逐一对齐；任何一环不一致即 `TL-4093`（`PROFILE_UNVERIFIABLE` / `PROFILE_SNAPSHOT_MISMATCH`）。回显的三元组来自**校验通过**的那份定义。
- `candidate.adapter` 仅 `type=peft` 需要，路径必须在 `data/` 下且越界即 `TL-4001`；`type=peft` 的 `model` 只能是 `data/` 下**已存在**的本地模型目录，或服务端登记的基座 id（`TICKETLAB_PEFT_MODELS`，默认 `Qwen/Qwen2.5-1.5B-Instruct`），加载一律 `local_files_only=True`，不做隐式联网。其余取值 `TL-4001`。
- 两路配置（`type`/`model`/`adapter`）在**推理前一次性校验**，避免先跑完一路才发现另一路非法。
- 响应 `200`：

```json
{"baseline": {"raw": "{...}", "parsed": {...}, "schema_ok": true, "latency_ms": 640, "error": null},
 "candidate": {"raw": "{...}", "parsed": {...}, "schema_ok": true, "latency_ms": 655, "error": null},
 "diff": {"changed_fields": ["refund_request"], "comparable": true},
 "profile": {"profile_id": "ticket_extract", "version": 1, "definition_sha256": "ab12..."}}
```

- `schema_ok` 由该方向字段声明判定（VR-03/04/05）；`error` 取值：`TIMEOUT` / `INVALID_JSON` / `NOT_OBJECT` / `EMPTY_OUTPUT` / `OLLAMA_HTTP_<code>` / `OLLAMA_UNAVAILABLE: ...` / `PEFT_UNAVAILABLE: ...` / `PEFT_FAILED: ...` / `INTERNAL_ERROR: ...`（单侧实现异常的兜底，异常不外溢为 500）。
- 解析一律**严格 JSON**（拒 `NaN`/`Infinity`）；`parsed` 只放 JSON 对象。
- `diff` 比对按「键是否存在 + JSON 类型 + 值」：缺字段与显式 `null` 不同，`true` 与 `1` 不同；任一侧不可解析时 `changed_fields=null`、`comparable=false`，页面显示"无法比较"而不是"无差异"。
- 单路失败时该侧 `error` 非空、`parsed=null`，另一侧照常返回（HTTP 仍为 200）。
- 超时口径：**每路一个端到端 60 秒截止时间**（含模型加载与生成，不只是 socket 读写）；单侧超时只影响该侧，两路都超时才 `TL-5041`。
- 错误：`TL-5041`（两路都超时）、`TL-4001`（`input_text` 非字符串/为空/原始长度超 2000 字符、`type` 非 `ollama|peft`、peft 模型或适配器路径非法、缺方向快照）、`TL-4041`（`job_id` 不存在）、`TL-4093`（任务无 profile 快照或定义与登记哈希不一致）。

### 3.14 profile 管理（方向）

#### 3.14.1 列表 `GET /profiles`

- 参数：`status`（可选，`PROFILE_DRAFT|ACTIVE|DISABLED`，默认 `ACTIVE`）、`include_example`（bool，默认 `true`）。
- 响应 `200`：

```json
{"items": [
  {"profile_id": "ticket_extract", "version": 1, "status": "ACTIVE", "example": true,
   "source": "builtin", "field_count": 5, "definition_sha256": "7c1a...", "created_at": "2026-12-31T01:00:00Z",
   "activated_at": "2026-12-31T01:00:00Z",
   "fields": [{"name": "issue_type", "type": "enum", "values": ["退款","物流"], "required": true, "nullable": false}]}
], "total": 1}
```

- `example=true` 表示内置示例方向（当前仅 `ticket_extract`），前端必须显示「示例」标记，避免把示例当唯一方向。

#### 3.14.2 生成草案 `POST /profiles/draft`

- 请求：`{"description": "把商品评论分成好评/差评，并抽出提到的品类", "base_profile_id": null}`
  - `description`：必填，1~500 字符；
  - `base_profile_id`：可选，基于已有 profile 修改时填写（草案 `source=agent`，原 profile 不变）。
- 响应 `201`：

```json
{
  "profile_id": "review_sentiment",
  "version": 1,
  "status": "PROFILE_DRAFT",
  "source": "agent",
  "valid": false,
  "definition": {
    "output": {"extra_fields": "reject", "fields": [
      {"name": "sentiment", "type": "enum", "values": ["positive", "negative"], "required": true, "nullable": false},
      {"name": "category", "type": "string", "max_length": 16, "required": false, "nullable": true}
    ]},
    "mask": [{"field": "category", "rule": "trim"}],
    "prompt": {"system": "你是商品评论信息抽取助手", "max_new_tokens": 256},
    "default_recipe_id": "rc_base_qv"
  },
  "errors": [
    {"field": "output.fields[0].values", "reason": "枚举为空或存在重复值"},
    {"field": "output.fields", "reason": "至少需要一个 required=true 的字段"}
  ]
}
```

- **校验失败时 `valid=false`，返回体必须含逐字段错误列表 `errors`（字段路径 + 原因），草案仍以 `PROFILE_DRAFT` 落库**，但不可 `confirm`、不可被 job 引用。
- 错误：`TL-4001`（描述为空/超长）、`TL-5031`（Agent 不可用，此时前端只允许选内置 profile）。

#### 3.14.3 确认启用 `POST /profiles/{profile_id}/confirm`

- 请求：`{"confirmed": true, "note": ""}`（`confirmed` 必须为 `true`，否则 `TL-4001`）
- 响应 `200`：`{"profile_id": "review_sentiment", "version": 1, "status": "ACTIVE", "activated_at": "2026-12-31T02:00:00Z"}`
- 规则：仅 `PROFILE_DRAFT` 且 `valid=true` 的草案可确认；已 `ACTIVE` 时幂等返回 `200`；`DISABLED` → `TL-4093`；校验未通过 → `TL-4001` + 逐字段错误。
- 状态变化：`PROFILE_DRAFT → ACTIVE`（见 [05 §1.8](./05-详细设计.md)）。

#### 3.14.4 停用 `POST /profiles/{profile_id}/disable`

- 请求：`{"reason": "方向被更好的 profile 取代"}`（`reason` 必填，≤ 200 字符）
- 响应 `200`：`{"profile_id": "...", "status": "DISABLED", "disabled_at": "..."}`
- 规则：存在未终态 job（`QUEUED/TRAINING/EVALUATING/CANCEL_REQUESTED`）引用该 profile 时 `TL-4091`（`detail.reason="IN_FLIGHT_JOBS"`，`detail.job_ids` 给出列表）；停用后**不可新建 job**，历史 job 与评测结论保持只读可查。
- 状态变化：`ACTIVE → DISABLED`。

---

## 4. 内部接口（worker 专用）

### 4.1 领取任务 `POST /internal/worker/claim`
- 请求：`{"worker_id":"worker-01","gpu":"T4","capabilities":["train","eval"]}`
- 响应 `200`（无任务时 `204`）：

```json
{"job_id":"job_20261231_01","attempt":1,"lease_seconds":300,
 "recipe":{"id":"rc_base_qv","base_model":"Qwen/Qwen2.5-1.5B-Instruct","template":"qwen","lora_target":"q_proj,v_proj","cutoff_len":1024},
 "dataset_path":"data/raw/9f2c...a1.jsonl","output_dir":"artifacts/job_20261231_01/adapter/1"}
```

- 领取为原子操作，返回的 `attempt` 即本次 fencing token，worker 后续心跳与提交必须原样携带。
- `output_dir` 按代次隔离（`.../adapter/{attempt}`），重试不会覆盖上一代产物。
- `CANCEL_REQUESTED` 状态的任务不会被领取；`worker_id` 重复领取同一任务时，第二次起返回 `204`。

### 4.2 心跳 `POST /internal/worker/{job_id}/heartbeat`
- 请求：`{"attempt":1,"lease_seconds":300}` → `200 {"lease_expires_at":"..."}`
- 校验：`attempt == job.attempt` 且 `lease_owner == worker_id`；任一不符 → `409 TL-4091`，`detail.required_attempt` 给出正确值。
- 特殊情形：任务处于 `CANCEL_REQUESTED` 时心跳同样被拒（不续租），worker 应停止子进程并调用 4.4 上报 `CANCELED_CONFIRMED`。

### 4.3 提交产物 `POST /internal/worker/{job_id}/result`
- 请求：

```json
{"attempt":1,"artifact":{"kind":"ADAPTER","path":"artifacts/job_20261231_01/adapter","sha256":"ab12..."},
 "summary":{"step":306,"loss_last":0.61,"peak_mem_gb":9.8,"s_per_step":4.2}}
```

- 服务端校验顺序（任一失败即拒，`artifact` 表不落库）：

| 序 | 校验 | 失败返回 |
|---|---|---|
| 1 | `job` 存在 | `TL-4041` |
| 2 | `attempt == job.attempt` | `409 TL-4091` + `detail.required_attempt` |
| 3 | `lease_owner == worker_id` | `409 TL-4091` + `detail.reason="LEASE_MISMATCH"` |
| 4 | 当前状态为 `TRAINING` | `409 TL-4091` + `detail.current_state` |
| 5 | `artifact.sha256` 与落盘文件一致 | `TL-5002` + `detail.expected/actual` |

- `worker_id` 必须在请求中显式提供（用于 fencing 比对），不接受从连接推断；内部接口还须带 `X-Worker-Token`（§1）。
- 通过后服务端按代次落**不可变快照** `artifacts/{job_id}/snapshots/{attempt}/{filename}`，`artifact` 表的 `path/sha256/size_bytes` 全部取自同一份字节；worker 侧原始目录事后被改动不影响已入库结论与评测输入。
- 被拒时产物写入 `artifacts/{job_id}/orphan/{attempt}/`（独占创建、不覆盖），供人工判断能否复用；**不得覆盖已有 `artifact` 记录**。
- 通过后任务转 `EVALUATING` 并入队评测；`lease_owner` 保留并续租一个租期，评测阶段仍需心跳。

### 4.4 上报失败 `POST /internal/worker/{job_id}/fail`
- 请求：`{"worker_id":"worker-01","attempt":1,"error_code":"TL-5001","message":"CUDA OOM at step 87","log_path":"logs/job_..._train.log"}`
- 规则：同样校验 `attempt` 与 `lease_owner`；通过后任务转 `FAILED`，返回建议配方（`suggest_recipe`），不自动重跑。
- 任务已被取消时上报失败 → `409 TL-4091`（`detail.reason="ALREADY_CANCELED"`），worker 无需重试。

### 4.5 确认取消 `POST /internal/worker/{job_id}/cancel-confirm`

- 请求：`{"worker_id":"worker-01","attempt":2,"note":"子进程已退出"}`；`worker_id` 与 `attempt`（取消代次）**必填**。
- 通过条件（全部满足才置 `CANCELED`，条件 UPDATE 命中一行）：
  `state = 'CANCEL_REQUESTED'` 且 `attempt == job.attempt` 且 `worker_id == job.cancel_owner`。
- 失败：`TL-4001`（缺字段）、`409 TL-4091` + `detail.current_state / required_attempt / received_attempt`。
- 拒绝语义：任何人不得仅凭一句 `note` 把任务置为 `CANCELED`；超过 5 分钟未确认由后台置 `CANCELED` 并记 `note=forced`（05 §1.5）。

---

## 5. 调用示例（PowerShell）

```powershell
$H = @{ "X-Local-Token" = $env:LOCAL_TOKEN }
# 方向（profile）：列 ACTIVE 方向 / 描述方向出草案 / 确认启用
Invoke-RestMethod -Uri "http://127.0.0.1:8000/api/v1/profiles?status=ACTIVE" -Headers $H
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/api/v1/profiles/draft" -Headers $H -ContentType "application/json" -Body '{"description":"把商品评论分成好评/差评并抽出品类"}'
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/api/v1/profiles/review_sentiment/confirm" -Headers $H -ContentType "application/json" -Body '{"confirmed":true}'
# 上传
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/api/v1/datasets" -Headers $H -Form @{ file = Get-Item ".\fixtures\mixed.jsonl" }
# 创建任务（幂等）
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/api/v1/jobs" -Headers (@{ "X-Local-Token"=$env:LOCAL_TOKEN; "Idempotency-Key"=[guid]::NewGuid() }) -ContentType "application/json" -Body '{"profile_id":"ticket_extract","dataset_id":"ds_20261231_01","recipe_id":"rc_base_qv"}'
# 查状态
Invoke-RestMethod -Uri "http://127.0.0.1:8000/api/v1/jobs/job_20261231_01" -Headers $H
# 双路预览
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/api/v1/preview/compare" -Headers $H -ContentType "application/json" -Body '{"input_text":"订单未收到，要求退款","baseline":{"type":"ollama","model":"qwen2.5-1.5b-base"},"candidate":{"type":"peft","model":"job_20261231_01/adapter"}}'
```

---

## 6. 契约维护规则

1. 改接口 → 先改本文档 → 再改 pydantic 模型 → 再改前端调用；
2. CI 中用 `pytest tests/test_openapi_contract.py` 校验实现导出的 OpenAPI 与本文档的路径/字段一致；
3. 废弃字段先标 `deprecated`，保留一个小版本再删；
4. 本文档与 [07 数据设计](./07-数据设计.md) 中的字段名必须完全一致，不一致视为缺陷。
