# 11 版本管理与 CHANGELOG

> 文档版本：v0.2　｜　日期：2026-12-31　｜　对应代码版本：v0.1.0
> 上游：[README 第 6 节变更规则](./README.md)、[09 开发计划](./09-开发计划与排期.md)、[10 测试计划](./10-测试计划与用例.md)
> 本文档的作用：定义单人项目的分支/提交/版本/产物命名规则，并给出首版 CHANGELOG。
> v0.2 变更（2026-12-31）：§6 产物版本命名去工单专名——文件名一律不含方向字样，产物与演示材料只用 `job_id` / `exp_id` 定位，方向由 `MANIFEST.json` / `run.yaml` 的 profile 三元组关联；`MANIFEST.json` 字段补 profile 三元组；新增「演示清单必须含一个非工单方向」的要求。

---

## 1. Git 分支规范

| 分支 | 用途 | 生命周期 | 合入方向 | 保护规则 |
|---|---|---|---|---|
| `main` | 随时可演示、可复跑的稳定态；只接受来自 `dev` 的合并与热修 | 永久 | `dev` → `main`（仅在打 tag 时） | 不直接提交；合并后立刻打 annotated tag |
| `dev` | 日常集成分支，允许短时不可演示 | 永久 | 各 `feat-*` / `fix-*` → `dev` | 每日至少一次全量 `pytest -q` |
| `feat-<fr>-<slug>` | 单个功能，如 `feat-fr07-pairwise-eval` | ≤ 2 天，超期先合并或关闭 | → `dev`（squash） | 一个分支只碰一个 FR |
| `fix-<tc>-<slug>` | 单个缺陷，如 `fix-tc12-illegal-transition` | ≤ 1 天 | → `dev`（squash） | 分支名必须带 TC 编号 |

单人项目的简化约定：
1. **不设 PR 评审**，用「自查清单」替代：提交前跑 `python -m pytest -q` 与 09 第 5 节演示 6 步，任一失败不进 `dev`；
2. **不用长期 feature 分支**，超过 2 天未合并的先拆小或直接落 `dev` 并加 `WIP` 标记；
3. **不再细分 `release/*`**，打 tag 时由 `dev` 直接合并 `main`；
4. 合并一律 `git merge --squash`，保持 `dev` 上一个功能一条提交；
5. 禁止 `git push --force` 到 `main`；`dev` 上的 force 仅在自己独占时允许，且先在本地 `reflog` 确认可回滚。

---

## 2. 提交信息规范

格式：`<type>(<scope>): <subject>`，subject 用中文、不超过 50 字、句末不带句号；正文可选，写「为什么」与「影响哪些文档」。

| type | 用于 | scope 取值 |
|---|---|---|
| `feat` | 新功能 | `api` / `front` / `train` / `eval` / `data` / `export` |
| `fix` | 缺陷修复（必须带 TC 编号） | 同上 |
| `test` | 只改测试与 fixture | `tests` |
| `docs` | 只改文档 | `docs` |
| `refactor` | 不改行为的结构调整 | 同上 |
| `chore` | 依赖、脚本、构建 | `deps` / `ci` |
| `config` | 配方与 `configs/` 变更 | `recipe` |

示例：

```
feat(api): 任务创建支持 Idempotency-Key 幂等（FR-04）
fix(tc12): 拒绝 COMPLETED 直接迁移到 TRAINING（TC-12）
test(tests): 补租约回收与旧 attempt 写回的故障注入用例（TC-18/TC-19）
docs(docs): 03 原型补充 P4 十态映射表与四态说明
config(recipe): 新增 T4 降级配方 rc_lora_qv_t4_lowmem
```

---

## 3. 版本号规则与 Tag

采用语义化版本 `MAJOR.MINOR.PATCH`，本项目在 1.0 之前：`0.MINOR.PATCH`。

| 位 | 何时自增 | 例子 |
|---|---|---|
| `MINOR` | 里程碑达成（M1~M4）或新增/变更 FR | M3 完成 → `v0.3.0` |
| `PATCH` | 缺陷修复、配方微调、文档更正，不改变对外行为 | 修 TC-12 → `v0.1.1` |
| `MAJOR` | 破坏性变更：状态枚举、错误码段、接口路径不兼容 | 保留给 1.0 之后 |

Tag 规则：
1. 格式 `v0.MINOR.PATCH`，annotated tag：`git tag -a v0.1.0 -m "M4 达成：全链路闭环 + 断网演示可用"`；
2. 预发布用 `-rc.N` 后缀，如 `v0.2.0-rc1`，只打在 `dev` 上，不合并 `main`；
3. **文档版本与代码 Tag 一一对应**：文档 `v0.1` ↔ Tag `v0.1.0`；文档 `v0.2` ↔ `v0.2.0`；文档改一个错别字也要升 PATCH 并同步 Tag；
4. 每个 Tag 必须能回答三件事：跑了哪条验收命令（10 第 7 节）、产物哈希清单在哪（`artifacts/{job_id}/MANIFEST.json`）、对应哪版文档。

| 文档版本 | 代码 Tag | 里程碑 | 说明 |
|---|---|---|---|
| v0.1 | `v0.1.0` | M1~M4 | 当前基线，全链路闭环 |
| v0.2 | `v0.2.0` | M5（预留） | 仅承载 P1 扩展（X-01~X-04）时启用 |

---

## 4. CHANGELOG 格式说明

遵循 Keep a Changelog 1.1.0 结构，文件位置项目根 `CHANGELOG.md`：

1. 顶部固定 `# Changelog` + 一行说明「本项目遵循语义化版本」；
2. 每版一节：`## [0.1.0] - YYYY-MM-DD`，未发布内容放 `## [Unreleased]`；
3. 分节固定顺序：`Added` / `Changed` / `Deprecated` / `Removed` / `Fixed` / `Security`，本项目**额外增加 `Docs`** 分节（文档是本项目的一等交付物），放在 `Security` 之后；
4. 每条以动词开头、带需求编号（FR/NFR/TC），一条一行，不写实现细节；
5. 同一版本内条目按 `FR-01 → FR-12` 排序；
6. 版本间用 `---` 分隔；发布日期用 `YYYY-MM-DD`，未发布写 `未发布`。

---

## 5. v0.1.0 条目

```markdown
## [Unreleased]
### Added
- 暂无

## [0.1.0] - 2026-12-31

### Added
- 数据集上传与版本化：JSONL 落盘 + SHA256 + 行数入库，同哈希重复上传识别（FR-01）
- 数据质量质检报告：重复率、长度 p50/p95、Schema 错误行号、跨集泄漏检测（FR-02）
- 数据审批门禁：硬错误阻断、软风险二次确认，未审批数据集禁止建任务（FR-03）
- 训练任务创建幂等：同 Idempotency-Key 同 body 返回同一任务，异 body 报 TL-4002（FR-04）
- 任务状态机：11 态与事件流，非法迁移返回 TL-4091 且不落库（FR-05）
- QLoRA 4bit 训练：LLaMA-Factory + PEFT + bitsandbytes，基座 Qwen/Qwen2.5-1.5B-Instruct，template=qwen（FR-06）
- 配对评测：同题同模板同解码，输出逐题 eval_item 与 Schema 合规率、整单 EM（FR-07）
- 评测报告：主指标、95% 置信区间、McNemar 检验、四类错误分组 badcase（FR-08）
- 双路预览：基座与候选并排输出，单路不可用时显式提示（FR-09）
- 产物管理与追溯：ADAPTER/MERGED/GGUF 三类产物的路径、哈希、大小可查（FR-10）
- 发布（可选阶段）：合并 → F16 GGUF → Q4_K_M → ollama create → 冒烟，失败记 PUBLISH_FAILED（FR-11）
- 中断恢复：租约 5 分钟回收、attempt 校验拒绝旧 worker 写回（FR-12）

### Changed
- 训练入口统一走 llamafactory-cli，删除自研训练循环的早期草稿（对齐 D-03）
- 训练超参从代码迁移到 configs/recipe-*.yaml，代码只读不写死（NFR-10）
- 评测分母口径固定为「不合法的输出也计入分母」，避免合规率虚高（FR-07）

### Fixed
- 开发期修复：状态机曾允许 COMPLETED 直接迁移到 TRAINING，现返回 TL-4091（TC-12）
- 开发期修复：重复提交曾产生两条 job 记录，现按幂等键收敛为一条（TC-08）

### Security
- 上传即脱敏：手机号/身份证/地址/订单号按正则替换为 HMAC 编号占位符（NFR-08）
- 路径白名单校验：落盘名只用 dataset_id，禁止 .. 与白名单外目录（T-03/T-07）
- 本地 token 鉴权 + CORS 白名单，内部接口未带 token 返回 401

### Docs
- 建立 12 份文档基线 v0.1：README、01 SRS、02 用例、03 原型、08 安全、09 计划、10 测试、11 版本
- 03 补齐 6 个页面元素清单与四态说明，P4 补 11 态映射表
- 10 补齐 TC-01~TC-30 与 FR/NFR 追溯矩阵
```

---

## 6. 产物版本命名规范

| 产物 | 落盘位置 | 命名规则 | 示例 |
|---|---|---|---|
| 适配器（ADAPTER） | `artifacts/{job_id}/adapter/` | 目录固定名 `adapter`；导出包 `ticket-lora-lora-{recipe_id}-{job_id8}.tar.gz` | `ticket-lora-lora-rc_lora_qv_t4-a1b2c3d4.tar.gz` |
| 合并权重（MERGED） | `artifacts/{job_id}/merged/` | 导出包 `ticket-lora-1.5b-merged-{job_id8}.tar.gz` | `ticket-lora-1.5b-merged-a1b2c3d4.tar.gz` |
| GGUF | `artifacts/{job_id}/` | `ticket-lora-1.5b-{quant}-{job_id8}.gguf`，`quant ∈ {Q4_K_M, Q8_0}` | `ticket-lora-1.5b-Q4_K_M-a1b2c3d4.gguf` |
| Ollama 模型名 | 本机 Ollama | `ticket-lora-1.5b-{quant 小写}` | `ticket-lora-1.5b-q4_k_m` |

`job_id8` 取 `job_id` 末 8 位；文件名**不含日期**（日期只进清单），避免同一 job 重导出时文件名漂移。

**去方向专名**：`ticket-lora` 只是仓库代号（见 README 抬头），不代表方向；文件名与 Ollama 模型名**一律不含方向字样**（`ticket_extract` / `review_sentiment` 等都不出现在文件名里）。产物与演示材料一律用 `job_id`（产物）与 `exp_id`（实验记录）定位，方向由 `MANIFEST.json` / `run.yaml` 里的 profile 三元组（`profile_id`、`profile_version`、`definition_sha256`）反查——同一个 job 换方向不会改文件名，也不会让"文件名暗示的方向"与实际 profile 冲突。

演示材料同一口径：讲稿、截图、报告页标题只写「`exp_id` + 方向名的一次实验」，不把工单当成默认方向。**演示清单（09 第 5 节 / 10 TC-30）必须至少包含一个非工单方向**（该 job 的 `profile_id ≠ ticket_extract`），用于证明方向可替换（对应 01 §2 场景 S2）。

哈希与元数据记录方式：
1. 每次落盘立即算 SHA256，写入 `artifact` 表（`kind` / `path` / `sha256` / `size_bytes`）与同目录 `MANIFEST.json`；
2. `MANIFEST.json` 字段固定：`job_id`、`kind`、`file`、`sha256`、`size_bytes`、`base_model`、`recipe_id`、`dataset_sha256`、`profile_id`、`profile_version`、`definition_sha256`、`git_commit`、`tool_versions`（LLaMA-Factory commit、llama.cpp 版本、Ollama 版本）、`created_at`；
3. 发布与评测前都要比对哈希，不一致返回 `TL-5002` 并拒绝继续（T-10）；
4. 校验命令：`certutil -hashfile artifacts/{job_id}/ticket-lora-1.5b-Q4_K_M-{job_id8}.gguf SHA256`，结果与 `MANIFEST.json` 逐字符比对（忽略大小写与空格）。

---

## 7. 文档与代码同步规则

| 代码改了什么 | 必须同步的文档 | 不同步的后果 |
|---|---|---|
| 新增/删除/改写 FR | 01 SRS、02 用例、10 追溯矩阵 | 验收「需求覆盖」失败（01 第 9 节第 1 条） |
| 状态枚举、错误码、幂等语义 | 01 FR-05、03 第 4 节、10 TC-12/TC-13、11 CHANGELOG | 前端与测试按旧码对齐，缺陷频发 |
| 接口路径或字段 | 06 API 文档、10 用例、03（若页面元素随之变化） | 前端联调失败且无据可查 |
| 数据库表或字段 | 07 数据设计、05 详细设计 | 追溯链断裂（BR-02） |
| 配方默认值或新增配方 | 05 装配、09 第 3 节命令、10 TC-15 | 复跑结论不可比（NFR-07） |
| 页面元素或四态 | 03 对应小节、10 功能用例 | 交互验收清单失效 |
| 脱敏/鉴权/路径策略 | 08 安全设计、10 TC-29 | 安全验收无据 |
| 版本发布 | 11 CHANGELOG、README 第 6 节文档清单表 | Tag 与文档版本错位 |

执行规则：
1. 提交信息正文里写 `Docs: 01,03,10` 说明同步了哪几份；漏写视为未完成；
2. 每次都先改文档再改代码（README 第 6 节变更规则第 1 条）；
3. 打 Tag 前逐条核对本表，任一文档版本与 Tag 不一致则不打 Tag；
4. 「只改实现不改文档」按缺陷处理，测试阶段直接判不通过。
