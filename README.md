# TicketLab

**通用自选微调方向 Agent 平台**：用户选择或描述一个微调方向（profile），平台完成数据质检 → 审批 → QLoRA 微调 → 前后配对评测 → 双路预览与手工发布；内置客服工单抽取方向（`ticket_extract`）作为测试实例。

> 状态：W1~W4 已完成（上传质检审批、状态机与训练、配对评测、profile 方向管理与产物预览），当前 `pytest` 182 项通过。

## 它解决什么问题

用大模型 API 做抽取要按量付费、延迟不可控、数据出境；直接上提示词工程又难以固化行为。这个项目把「小模型 + LoRA 微调 + 可验证评测」做成一条可复现的流水线，全程跑在本地（推理用 Ollama），训练在云端按需租卡。

「方向」是一个可声明的对象（profile，YAML 声明 `output schema + mask + prompt + 默认配方`），按版本管理：`PROFILE_DRAFT → ACTIVE → DISABLED`；数据集与训练任务都绑定具体版本，换方向不需要改代码。

## 核心能力

| 能力 | 说明 |
|---|---|
| 方向管理 | 选任一 `ACTIVE` 方向，或用自然语言描述生成草案；草案需人工确认且先有按该版本获批的数据集 |
| 数据质检 | 上传即出报告：重复率、长度分位、Schema 错误、字段分布、跨集泄漏 |
| 训练编排 | 幂等提交、租约与 fencing、取消竞态处理、失败矩阵与配方降级 |
| 配对评测 | 基座 vs 适配器同题同模板同精度，输出置信区间而不只是差值 |
| 产物与预览 | 产物哈希可追溯；同一段文本双路对照，按任务冻结的方向快照判定是否合规 |
| 可复现 | 每次实验写 `run.yaml`，绑定数据哈希、方向三元组、配方快照、代码版本、环境版本 |

## 快速开始

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
uvicorn backend.app:app --port 8021
```

浏览器打开 `http://localhost:8021/ui/`。需要 Python 3.11；本地推理另需 [Ollama](https://ollama.com)。训练需要 GPU（T4 量级即可跑通 1.5B QLoRA）。

## 5 分钟演示

1. **选方向**：P1 页面下拉选择 `ticket_extract v1`（标「示例」）；或输入「把工单按方向分成 退款/物流/质量」→「生成草案并审阅」。
2. **看草案**：P1.5 展示字段表、枚举与校验结果；点「用此草案上传取证数据」回到 P1。
3. **上传质检**：选择 `fixtures/good_dataset.jsonl` 上传，P2 页面看重复率、字段分布与错误样例。
4. **审批**：软风险勾选二次确认后点「批准」，数据集变 `APPROVED`。
5. **确认方向**（自定义方向才需要）：回 P1.5 点「确认启用」，新版本 `ACTIVE`、旧版本自动 `DISABLED`。
6. **训练（云端 GPU）**：`POST /api/v1/jobs` 建任务，worker 领取后 P4 看状态迁移与进度。
7. **评测**：`python -m evals.compare --config configs/eval-test.yaml` 产出配对报告，P5 看指标、置信区间与逐题差异。
8. **产物与预览**：P5 下方按 `job_id` 查产物哈希与发布状态，输入一段文本跑双路对照。

## 目录结构

```
backend/        FastAPI 服务、profile 校验器、状态机、数据库
worker/         质检器与训练装配
evals/          配对评测、指标与实验记录校验
frontend/       单页前端（P1 上传 / P1.5 草案 / P2 质检 / P5 评测+产物）
configs/        方向 YAML（profiles/）、训练配方（recipes/）与 smoke 运行配置
fixtures/       合成样例数据（无真实个人信息）
tests/          182 项测试
docs/           01~12 全套设计文档（需求、设计、接口、测试、实验协议）
```

## 文档

设计与验收口径以 [docs/README.md](docs/README.md) 为索引，包含需求规格、详细设计、API 契约、数据设计、安全设计、测试计划与实验协议；各阶段问题与 Codex 评审整改见 [docs/README.md](docs/README.md#问题记录)。

## 说明

- 项目为学习与演示用途，微调效果以你本地复现的评测报告为准，不做效果承诺。
- `data/`、`artifacts/`、模型权重与日志不入库。
- 内部 worker 接口的 `X-Worker-Token` 默认值仅用于本地开发，部署时请用环境变量 `TICKETLAB_WORKER_TOKEN` 覆盖。
- 维护者：LGT `<LGT913@users.noreply.github.com>`（与仓库提交身份一致，不公开真实邮箱）。

## 许可证

[Apache-2.0](LICENSE) © 2026 LGT
