# Changelog

本项目遵循语义化版本。

## [Unreleased]

### Added

- profile: 方向 YAML 声明 + 版本管理（`backend/profiles.py`）——`(profile_id, version)`、`PROFILE_DRAFT/ACTIVE/DISABLED`、同 id 单 `ACTIVE` 部分唯一索引、`definition_json` 不可变（库触发器兜底）、`definition_sha256 = sha256(canonical_json)`
- profile: 校验器 VR-11 与资源上限（`configs/audit.yaml` 的 `profile_limits`）——YAML 重复键/锚点/多文档、正则加固、prompt 注入与 token 预算、可判分性、字段属性白名单
- profile: 内置示例 `configs/profiles/ticket_extract.yaml`（客服工单 5 字段）+ `init_db` 幂等导入（同 sha 空操作、异 sha 拒覆盖、`DISABLED` 不复活、错误经 `/health` 暴露）
- api: `GET /profiles`、`POST /profiles/draft`、`POST /profiles/{id}/confirm`、`POST /profiles/{id}/disable`（06 §3.14）
- api: `GET /jobs/{id}/artifacts`（软删除过滤）、`GET /jobs/{id}/release`（手工路径只读）、`POST /preview/compare`（按任务冻结的 profile 快照判定，单路失败仍返回另一路）
- web: P1 方向区（ACTIVE 下拉 + 自然语言描述）、P1.5 草案确认页（字段表/校验错误/四态）、P5 合并产物与双路预览卡片
- evals: 两路配对评测（`evals/compare.py`），产出 `eval_run` / `eval_item` 与报告，支持 `replay`（本机链路验证）与 `peft`（云端真实推理）两种后端
- evals: 指标与计分边界（`evals/metrics.py`）——整单 EM、Schema 合规率、字段/宏 F1、配对 bootstrap 95% CI、精确 McNemar、结论判定
- evals: 实验记录校验（`evals/record.py`）——check / verify-report / diff
- data: 切分与冻结（`worker/split.py`）——按组切分、近重复聚类、FZ-01~FZ-06、LK-01/LK-02 泄漏检查
- api/web: `GET /evals`、`GET /evals/{id}`、`GET /evals/{id}/items` 与 P5 评测报告页（only_mismatch + 四类错误分组）
- fixtures: 200 条合成冻结集与两路回放响应（`fixtures/holdout.jsonl`、`fixtures/eval/*.jsonl`）

### Changed

- db: 新增 `profile` 表与 `dataset/job` 的 `profile_id/profile_version/definition_sha256` 列；数据集唯一键改为 `(sha256, profile_id, profile_version)`；旧库迁移不伪造 profile 三元组（不可验证数据置 `REJECTED` 并记 `PROFILE_UNVERIFIABLE`）
- api: `POST /datasets` 必填 `profile_id` + `profile_version`（缺/版本不存在 → `TL-4001`，`DISABLED` → `TL-4093`；`PROFILE_DRAFT` 允许上传取证，依据 FR-14）；`POST /jobs` 必填 `profile_id`，版本由数据集绑定推导并校验一致性
- api: 幂等键指纹改为结构化五元组 `sha256(canonical_json({profile_id, profile_version, definition_sha256, dataset_id, recipe_id}))`
- data: 质检报告用通用的 `field_dist` 取代 `issue_type_dist`；`worker/data.py`、`evals/normalize.py`、`evals/metrics.py` 按 profile 定义工作
- docs: 01 FR-01/FR-11/FR-14、03 页面表与 P1/P1.5、05 §1.8、06 §1.2/§3.1/§3.8/§3.12/§3.13、08 §1.1、09 §8.6、10 TC-46 同步 profile 契约与发布裁减
- db: `eval_run.job_id` 允许 NULL（CLI 回放）；补 `conclusion_reason / error_counts_json / test_frozen_sha256 / baseline_model / candidate_model / exp_id / backend / formal / invalidated`
- db: 新增部分唯一索引 `ux_eval_run_formal_test`——同一 `exp_id` 只留一条未作废的正式 `TEST` 记录
- data: 冻结测试集 `test_frozen.jsonl` sha256=20b14a2008ba9119…（200 条 / 60 组，`--force` 重冻结）
- evals: `TEST` 记录改为数据库层查重（`write_experiment: false` 也生效），重评需 `--force` 且旧记录置 `invalidated=1`

### Fixed

- profile: 草案枚举候选带前导空格（` 退款` 会被判枚举越界）、草案版本并发分配撞主键、`null` 被 `str()` 转成 `"None"` 当作合法描述
- profile: 停用与建任务/重试/上传之间的竞态（写锁内复核精确版本状态）；`confirm` 现在绑定用户审阅的 `version`，并按预期版本条件更新旧 `ACTIVE` + 校验 `rowcount`
- web: `renderTable` 将草案枚举、数据集字段分布原样拼进 `innerHTML` 的 DOM 注入
- data: 冻结清单改为单次读取完成哈希 + 解析 + 结构校验（重复 `sample_id`、空 `input`、非法 `gold` 全部拒绝，`TL-5002`）
- data: 冻结清单登记 `source_split`，`TEST` 只认 test 切分、`DEV` 拒绝 test 清单，堵住"用 TEST 清单冒充 DEV 反复评测"
- evals: `TIMEOUT` 纳入差异分组，四类 + `TIMEOUT` 之和恒等于 `mismatch_count`；Schema 合规率独立判定（顺带枚举越界的 `VALUE_SHIFT` 不算合规）
- evals: 字段 F1 对缺失/类型非法字段记 `<invalid>`，不再因为 gold 为 `null` 而送分；严格 JSON 解析拒绝 `NaN/Infinity`
- evals: 区间结论按入库精度（4 位小数）判定，`n_boot < 200` 直接拒绝；零差异改用 `mismatch_count` 判词
- evals: 回放响应校验 `sample_id` 集合与唯一性；`exp_id` 限制为单目录名，相对路径禁止越出项目根
- evals: 报告表格转义竖线/换行，`replay` 报告首屏标注「回放自检（不作结论）」，并写明 bootstrap 次数与 seed
- api/web: `GET /evals` 默认只返回正式结果（`include_replay=true` 才含回放），汇总新增 `exp_id/backend/formal`；P5 增加回放/作废提示条，`TIMEOUT` 仅在计数 > 0 时出现
- preview: peft 加载入口只认 `data/` 下已存在的本地模型目录或 `PEFT_MODEL_ALLOW` 登记的基座 id，统一 `local_files_only=True`；`adapter` 也要求 `data/` 下已存在目录，越界/不存在均 `TL-4001`（原先只校验 `adapter`，`model` 可指向任意路径或隐式联网；`_model_ref` 缺少 `import re` 必然报错）
- preview: 每路加端到端 60 秒截止时间（daemon 线程 + `join`），单侧超时只判该侧 `TIMEOUT`、两路都超时才 `TL-5041`（原先只有 socket 超时，PEFT 卡住会挂死请求）
- preview: `diff` 改为按键存在性与 JSON 类型比较，新增 `comparable`；任一侧不可解析时 `changed_fields=null` 并显示"无法比较"，不再伪装成"无差异"；解析拒绝 `NaN/Infinity`
- preview: `input_text` 先判字符串类型、再按原始长度判 2000、最后判空；数字/超长补空白不再蒙混过关
- preview: 方向定义用 `sha256(canonical_json(definition_json))` 重算复核后才回显，定义与登记哈希不一致即 `TL-4093`
- jobs: `GET /jobs/{id}` 内嵌 `artifacts` 复用 `/artifacts` 查询（软删除过滤 + `meta` 对象），与 06 §3.8 同形状
- web: P5 `metric()` 统一转义；预览新增显式方向选择（`GET /profiles?status=ACTIVE`），不再借用 P1 隐藏字段；任务 ID 变化时清空产物区、发布状态与绑定提示
