# TicketLab

面向客服工单信息抽取的**低资源微调平台**：上传数据 → 自动质检 → 审批 → QLoRA 微调 → 微调前后配对评测 → 可选导出 GGUF 本地推理。

> 状态：M1/M2 已完成（上传质检审批闭环、任务状态机与训练装配），M3 评测链路开发中。当前 `pytest` 67 项通过。

## 它解决什么问题

用大模型 API 做抽取要按量付费、延迟不可控、数据出境；直接上提示词工程又难以固化行为。这个项目把「小模型 + LoRA 微调 + 可验证评测」做成一条可复现的流水线，全程跑在本地（推理用 Ollama），训练在云端按需租卡。

## 核心能力

| 能力 | 说明 |
|---|---|
| 数据质检 | 上传即出报告：重复率、长度分位、Schema 错误、跨集泄漏、PII 检测 |
| 训练编排 | 幂等提交、租约与 fencing、取消竞态处理、失败矩阵与配方降级 |
| 配对评测 | 基座 vs 适配器同题同模板同精度，输出置信区间而不只是差值 |
| 可复现 | 每次实验写 `run.yaml`，绑定数据哈希、配方快照、代码版本、环境版本 |

## 快速开始

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
uvicorn backend.app:app --port 8000
```

浏览器打开 `http://localhost:8000`。需要 Python 3.11；本地推理另需 [Ollama](https://ollama.com)。训练需要 GPU（T4 量级即可跑通 1.5B QLoRA）。

## 目录结构

```
backend/        FastAPI 服务、状态机、数据库
worker/         质检器与训练装配
frontend/       单页前端（P1 上传 / P2 质检报告）
configs/        训练配方
fixtures/       合成样例数据（无真实个人信息）
tests/          67 项测试
docs/           01~12 全套设计文档（需求、设计、接口、测试、实验协议）
```

## 文档

设计与验收口径以 [docs/README.md](docs/README.md) 为索引，包含需求规格、详细设计、API 契约、数据设计、安全设计、测试计划与实验协议。

## 说明

- 项目为学习与演示用途，微调效果以你本地复现的评测报告为准，不做效果承诺。
- `data/`、`artifacts/`、模型权重与日志不入库。
- 内部 worker 接口的 `X-Worker-Token` 默认值仅用于本地开发，部署时请用环境变量 `TICKETLAB_WORKER_TOKEN` 覆盖。

## 许可证

待定（计划 Apache-2.0）。
