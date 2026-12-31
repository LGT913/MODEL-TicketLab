# 评测报告 exp_pipeline_replay

> **回放自检（不作结论）**：`type: replay` 仅验证「两路 → 指标 → 落库 → 报告」链路，
> 结论不得引用为实验结果（12 §5.3）。

## 结论：IMPROVED

- 理由：置信区间下界 0.115 > 0，候选优于基线（Δ=+0.180）
- 分母：`n_samples=200`，`independent_groups=60`
- 推理后端：`replay`（正式性：回放自检）
- 基线：Qwen/Qwen2.5-1.5B-Instruct（replay）
- 候选：artifacts/job_replay/adapter（replay）
- `eval_run_id`：ev_44c36b2a7f
- 冻结集 SHA256：`20b14a2008ba911909774a93e1f9782e234651fab78a0d45ef638ddbe1b8ea33`

## 主指标

| 指标 | 基线 A | 候选 B |
|---|---|---|
| Schema 合规率 | 0.715 | 0.850 |
| 整单 EM | 0.620 | 0.800 |
| 宏平均 F1 | 0.880 | 0.940 |

- 差值：`em_delta=+0.1800`
- 95% 置信区间：`[0.1150, 0.2500]`（按题配对 bootstrap 1000 次，seed=42，未校正组内相关）
- McNemar 精确检验：`p=1e-06`（按题，未校正组相关）

## 失败分布（按 error_tag）

| 标签 | 基线 A | 候选 B |
|---|---|---|
| INVALID_JSON | 19 | 10 |
| MISSING_FIELD | 19 | 10 |
| ENUM_OUT | 19 | 10 |
| VALUE_SHIFT | 19 | 10 |
| TIMEOUT | 0 | 0 |

差异题共 56 条，按失败侧标签分组：INVALID_JSON=15、MISSING_FIELD=15、ENUM_OUT=13、VALUE_SHIFT=13、TIMEOUT=0

## Badcase（前 20 条差异样本）

| sample_id | gold | pred_a | pred_b | 标签 A | 标签 B |
|---|---|---|---|---|---|
| s_0010 | {"issue_type": "发票", "order_id": "SF1000001370", "sentiment": "neutral", "refund_request": false, "product_category": "路由器"} | {"issue_type": "发票", "order_id": "SF1000001370", "sentiment": "neutral", "refund_request": false, "product_category": "路由器"} | {"issue_type": "售后", "order_id": "SF1000001370", "sentiment": "neutral", "refund_request": false, "product_category": "路由器"} | OK | ENUM_OUT |
| s_0018 | {"issue_type": "其他", "order_id": "SF1000002466", "sentiment": "negative", "refund_request": false, "product_category": "相框"} | {"issue_type": "其他", "order_id": "SF1000002466", "sentiment": "negative", "product_category": "相框"} | {"issue_type": "其他", "order_id": "SF1000002466", "sentiment": "negative", "refund_request": false, "product_category": "相框"} | MISSING_FIELD | OK |
| s_0019 | {"issue_type": "物流", "order_id": "SF1000002603", "sentiment": "neutral", "refund_request": false, "product_category": "显示器支架"} | {"issue_type": "物流", "order_id": "SF1000002603", "sentiment": "neutral", "product_category": "显示器支架"} | {"issue_type": "物流", "order_id": "SF1000002603", "sentiment": "neutral", "refund_request": false, "product_category": "显示器支架"} | MISSING_FIELD | OK |
| s_0021 | {"issue_type": "物流", "order_id": "SF1000002877", "sentiment": "negative", "refund_request": false, "product_category": "显示器支架"} | null | {"issue_type": "物流", "order_id": "SF1000002877", "sentiment": "negative", "refund_request": false, "product_category": "显示器支架"} | INVALID_JSON | OK |
| s_0029 | {"issue_type": "发票", "order_id": "SF1000003973", "sentiment": "positive", "refund_request": false, "product_category": "打印机"} | {"issue_type": "发票", "order_id": "SF1000003973", "sentiment": "positive", "refund_request": false, "product_category": "打印机"} | null | OK | INVALID_JSON |
| s_0033 | {"issue_type": "账号", "order_id": "SF1000004521", "sentiment": "negative", "refund_request": false, "product_category": "课程"} | null | {"issue_type": "账号", "order_id": "SF1000004521", "sentiment": "negative", "refund_request": false, "product_category": "课程"} | INVALID_JSON | OK |
| s_0036 | {"issue_type": "其他", "order_id": "SF1000004932", "sentiment": "negative", "refund_request": true, "product_category": "贴纸"} | {"issue_type": "售后", "order_id": "SF1000004932", "sentiment": "negative", "refund_request": true, "product_category": "贴纸"} | {"issue_type": "其他", "order_id": "SF1000004932", "sentiment": "negative", "refund_request": true, "product_category": "贴纸"} | ENUM_OUT | OK |
| s_0044 | {"issue_type": "质量", "order_id": "SF1000006028", "sentiment": "positive", "refund_request": true, "product_category": "其他"} | {"issue_type": "质量", "order_id": "SF1000006028", "sentiment": "positive", "refund_request": true, "product_category": "其他"} | {"issue_type": "其他", "order_id": "SF1000006028", "sentiment": "positive", "refund_request": true, "product_category": "质量"} | OK | VALUE_SHIFT |
| s_0054 | {"issue_type": "其他", "order_id": "SF1000007398", "sentiment": "negative", "refund_request": false, "product_category": "物流"} | {"issue_type": "物流", "order_id": "SF1000007398", "sentiment": "negative", "refund_request": false, "product_category": "其他"} | {"issue_type": "其他", "order_id": "SF1000007398", "sentiment": "negative", "refund_request": false, "product_category": "物流"} | VALUE_SHIFT | OK |
| s_0057 | {"issue_type": "物流", "order_id": "SF1000007809", "sentiment": "negative", "refund_request": false, "product_category": "数据线"} | null | {"issue_type": "物流", "order_id": "SF1000007809", "sentiment": "negative", "refund_request": false, "product_category": "数据线"} | INVALID_JSON | OK |
| s_0061 | {"issue_type": "质量", "order_id": "SF1000008357", "sentiment": "neutral", "refund_request": false, "product_category": "榨汁机"} | {"issue_type": "质量", "order_id": "SF1000008357", "sentiment": "neutral", "product_category": "榨汁机"} | {"issue_type": "质量", "order_id": "SF1000008357", "sentiment": "neutral", "refund_request": false, "product_category": "榨汁机"} | MISSING_FIELD | OK |
| s_0065 | {"issue_type": "发票", "order_id": "SF1000008905", "sentiment": "positive", "refund_request": false, "product_category": "其他"} | {"issue_type": "其他", "order_id": "SF1000008905", "sentiment": "positive", "refund_request": false, "product_category": "发票"} | {"issue_type": "发票", "order_id": "SF1000008905", "sentiment": "positive", "refund_request": false, "product_category": "其他"} | VALUE_SHIFT | OK |
| s_0080 | {"issue_type": "质量", "order_id": "SF1000010960", "sentiment": "positive", "refund_request": true, "product_category": "其他"} | {"issue_type": "其他", "order_id": "SF1000010960", "sentiment": "positive", "refund_request": true, "product_category": "质量"} | {"issue_type": "质量", "order_id": "SF1000010960", "sentiment": "positive", "refund_request": true, "product_category": "其他"} | VALUE_SHIFT | OK |
| s_0085 | {"issue_type": "账号", "order_id": "SF1000011645", "sentiment": "neutral", "refund_request": false, "product_category": "游戏点卡"} | null | {"issue_type": "账号", "order_id": "SF1000011645", "sentiment": "neutral", "refund_request": false, "product_category": "游戏点卡"} | INVALID_JSON | OK |
| s_0086 | {"issue_type": "账号", "order_id": "SF1000011782", "sentiment": "positive", "refund_request": false, "product_category": "其他"} | {"issue_type": "账号", "order_id": "SF1000011782", "sentiment": "positive", "refund_request": false, "product_category": "其他"} | {"issue_type": "其他", "order_id": "SF1000011782", "sentiment": "positive", "refund_request": false, "product_category": "账号"} | OK | VALUE_SHIFT |
| s_0087 | {"issue_type": "账号", "order_id": "SF1000011919", "sentiment": "negative", "refund_request": false, "product_category": "游戏点卡"} | {"issue_type": "账号", "order_id": "SF1000011919", "sentiment": "negative", "product_category": "游戏点卡"} | {"issue_type": "账号", "order_id": "SF1000011919", "sentiment": "negative", "refund_request": false, "product_category": "游戏点卡"} | MISSING_FIELD | OK |
| s_0088 | {"issue_type": "其他", "order_id": "SF1000012056", "sentiment": "neutral", "refund_request": true, "product_category": "相框"} | {"issue_type": "售后", "order_id": "SF1000012056", "sentiment": "neutral", "refund_request": true, "product_category": "相框"} | {"issue_type": "其他", "order_id": "SF1000012056", "sentiment": "neutral", "refund_request": true, "product_category": "相框"} | ENUM_OUT | OK |
| s_0090 | {"issue_type": "其他", "order_id": "SF1000012330", "sentiment": "negative", "refund_request": false, "product_category": "物流"} | {"issue_type": "物流", "order_id": "SF1000012330", "sentiment": "negative", "refund_request": false, "product_category": "其他"} | {"issue_type": "其他", "order_id": "SF1000012330", "sentiment": "negative", "refund_request": false, "product_category": "物流"} | VALUE_SHIFT | OK |
| s_0095 | {"issue_type": "退款", "order_id": "SF1000013015", "sentiment": "positive", "refund_request": true, "product_category": "电饭煲"} | null | {"issue_type": "退款", "order_id": "SF1000013015", "sentiment": "positive", "refund_request": true, "product_category": "电饭煲"} | INVALID_JSON | OK |
| s_0101 | {"issue_type": "发票", "order_id": "SF1000013837", "sentiment": "positive", "refund_request": false, "product_category": "打印机"} | {"issue_type": "发票", "order_id": "SF1000013837", "sentiment": "positive", "product_category": "打印机"} | {"issue_type": "发票", "order_id": "SF1000013837", "sentiment": "positive", "refund_request": false, "product_category": "打印机"} | MISSING_FIELD | OK |
