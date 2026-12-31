const API = "/api/v1";
const state = { datasetId: null, report: null };
const profileState = { items: [], draft: null, description: "" };
const evalState = { runId: null, summary: null, onlyMismatch: false, tag: "", page: 1, pageSize: 20, total: 0 };
const ERROR_TAGS = ["INVALID_JSON", "MISSING_FIELD", "ENUM_OUT", "VALUE_SHIFT"];
const ALL_TAGS = [...ERROR_TAGS, "TIMEOUT"];

const $ = (id) => document.getElementById(id);

function setMsg(el, text, kind = "") {
  el.textContent = text;
  el.className = `msg ${kind}`.trim();
}

function switchView(name) {
  document.querySelectorAll(".view").forEach((v) => (v.hidden = true));
  document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t.dataset.view === name));
  $(`view-${name}`).hidden = false;
}

async function parseError(resp) {
  try {
    const body = await resp.json();
    return body.message || body.code || `HTTP ${resp.status}`;
  } catch {
    return `HTTP ${resp.status}`;
  }
}

async function uploadDataset(event) {
  event.preventDefault();
  const fileInput = $("dataset-file");
  const file = fileInput.files[0];
  if (!file) return;

  const btn = $("upload-btn");
  const msg = $("upload-msg");
  btn.disabled = true;
  setMsg(msg, "上传中…");

  const form = new FormData();
  form.append("file", file);
  form.append("name", $("dataset-name").value || file.name);
  form.append("profile_id", $("profile-id").value.trim());
  form.append("profile_version", $("profile-version").value.trim());

  try {
    const resp = await fetch(`${API}/datasets`, { method: "POST", body: form });
    if (!resp.ok) {
      setMsg(msg, await parseError(resp), "error");
      return;
    }
    const body = await resp.json();
    state.datasetId = body.dataset_id;
    state.report = body.report || null;

    $("state-card").hidden = false;
    $("ds-id").textContent = body.dataset_id;
    $("ds-state").textContent = body.state;
    $("ds-rows").textContent = body.row_count;
    $("report-ds-id").value = body.dataset_id;

    const dup = body.duplicate ? "（内容已存在，复用原数据集）" : "";
    setMsg(msg, `上传成功，状态 ${body.state}${dup}`, "ok");

    renderReport();
    switchView("report");
  } catch (err) {
    setMsg(msg, `网络错误：${err.message}`, "error");
  } finally {
    btn.disabled = false;
  }
}

function metric(label, value, kind = "") {
  return `<div class="metric ${kind}"><span>${esc(label)}</span><strong>${esc(value)}</strong></div>`;
}

function renderTable(rows, columns) {
  if (!rows.length) return `<p class="hint">无</p>`;
  // 单元格可能来自用户输入（方向描述、数据集名）或模型输出，必须转义后再拼 HTML
  const head = columns.map((c) => `<th>${esc(c.label)}</th>`).join("");
  const body = rows
    .map((r) => `<tr>${columns.map((c) => `<td>${esc(r[c.key] ?? "-")}</td>`).join("")}</tr>`)
    .join("");
  return `<table><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table>`;
}

function renderReport() {
  const body = $("report-body");
  const report = state.report;
  if (!report) {
    setMsg(body, "尚无可展示的报告");
    $("approve-card").hidden = true;
    return;
  }

  const hard = report.hard_errors || [];
  const warnings = report.warnings || [];
  const html = [
    `<div class="metrics">`,
    metric("完全重复率", `${(report.dup_rate * 100).toFixed(1)}%`, report.dup_rate > 0.1 ? "warn" : ""),
    metric("长度 P50", report.len_p50),
    metric("长度 P95", report.len_p95, report.len_p95 > 1024 ? "warn" : ""),
    metric("截断率", `${(report.truncate_ratio * 100).toFixed(1)}%`, report.truncate_ratio > 0.2 ? "bad" : ""),
    metric("Schema 错误", report.schema_error_count, report.schema_error_count ? "bad" : ""),
    metric("泄漏样本", report.leak_count, report.leak_count ? "bad" : ""),
    `</div>`,
    `<h3>硬错误（${hard.length}）</h3>`,
    renderTable(hard, [
      { key: "line", label: "行号" },
      { key: "code", label: "规则" },
      { key: "reason", label: "原因" },
    ]),
    `<h3>软风险（${warnings.length}）</h3>`,
    renderTable(
      warnings.map((w) => ({ ...w, reason: w.reason })),
      [
        { key: "code", label: "规则" },
        { key: "reason", label: "说明" },
      ],
    ),
    `<h3>字段分布（按 profile 声明）</h3>`,
    renderTable(
      Object.entries(report.field_dist || {}).map(([field, counts]) => ({
        field,
        dist:
          Object.entries(counts || {})
            .sort((a, b) => b[1] - a[1])
            .slice(0, 6)
            .map(([value, count]) => `${value}×${count}`)
            .join("、") || "-",
      })),
      [
        { key: "field", label: "字段" },
        { key: "dist", label: "取值（前 6）" },
      ],
    ),
  ].join("");

  body.className = "msg";
  body.innerHTML = html;

  const canApprove = hard.length === 0 && report.state !== "APPROVED";
  $("approve-card").hidden = !canApprove;
  $("approve-btn").disabled = false;
  $("reject-btn").disabled = false;
  $("confirm-risk").checked = false;
  $("confirm-risk").parentElement.hidden = warnings.length === 0;
}

async function refreshReport() {
  if (!state.datasetId) return;
  const resp = await fetch(`${API}/datasets/${state.datasetId}`);
  if (!resp.ok) {
    setMsg($("report-body"), await parseError(resp), "error");
    return;
  }
  const body = await resp.json();
  state.report = { ...body.report, state: body.state };
  $("ds-id").textContent = body.dataset_id;
  $("ds-state").textContent = body.state;
  $("ds-rows").textContent = body.row_count;
  $("state-card").hidden = false;
  renderReport();
}

async function loadReport() {
  const id = $("report-ds-id").value.trim();
  if (!id) {
    setMsg($("report-body"), "请先填写数据集 ID", "error");
    return;
  }
  state.datasetId = id;
  await refreshReport();
}

async function bootstrapReport() {
  const resp = await fetch(`${API}/datasets`);
  if (!resp.ok) return;
  const body = await resp.json();
  if (!body.items.length) return;
  state.datasetId = body.items[0].dataset_id;
  $("report-ds-id").value = state.datasetId;
  await refreshReport();
}

async function decide(approved) {
  const msg = $("approve-msg");
  const confirmed = $("confirm-risk").checked;
  const resp = await fetch(`${API}/datasets/${state.datasetId}/approve`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ approved, confirmed }),
  });

  if (!resp.ok) {
    const text = await parseError(resp);
    setMsg(msg, approved ? `${text}（软风险需勾选确认）` : text, "error");
    return;
  }
  const body = await resp.json();
  $("ds-state").textContent = body.state;
  setMsg(msg, `已${body.state === "APPROVED" ? "批准" : "拒绝"}，状态 ${body.state}`, "ok");
  $("approve-card").hidden = true;
}

// ---------------------------------------------------------------- P1 方向区 / P1.5 草案

function setWarn(text) {
  const warn = $("profile-warn");
  warn.hidden = !text;
  warn.textContent = text;
}

function optionValue(item) {
  return `${item.profile_id}|${item.version}`;
}

function syncBindingFromSelect() {
  const value = $("profile-select").value;
  if (!value) return;
  const [profileId, version] = value.split("|");
  const item = profileState.items.find((i) => i.profile_id === profileId && String(i.version) === version);
  $("profile-id").value = profileId;
  $("profile-version").value = version;
  $("profile-hint").textContent = item
    ? `${item.profile_id} v${item.version} · ${item.field_count} 个字段${item.example ? " · 内置示例" : ""}`
    : `${profileId} v${version}`;
  setWarn("");
}

async function loadProfiles() {
  const select = $("profile-select");
  let body;
  try {
    const resp = await fetch(`${API}/profiles?status=ACTIVE`);
    if (!resp.ok) {
      setMsg($("profile-hint"), await parseError(resp), "error");
      return;
    }
    body = await resp.json();
  } catch (err) {
    setMsg($("profile-hint"), `网络错误：${err.message}`, "error");
    return;
  }
  profileState.items = body.items || [];
  if (!profileState.items.length) {
    select.innerHTML = "";
    $("preview-profile").innerHTML = "";
    setMsg($("profile-hint"), "没有 ACTIVE 方向：请先在「描述方向」生成草案并确认", "error");
    return;
  }
  const current = `${$("profile-id").value}|${$("profile-version").value}`;
  select.innerHTML = profileState.items
    .map(
      (item) =>
        `<option value="${optionValue(item)}">${item.profile_id} v${item.version}${item.example ? "（示例）" : ""}</option>`,
    )
    .join("");
  const matched = profileState.items.find((item) => optionValue(item) === current);
  select.value = optionValue(matched || profileState.items[0]);
  syncBindingFromSelect();
  fillPreviewProfiles();
}

function fillPreviewProfiles() {
  const select = $("preview-profile");
  const previous = select.value;
  select.innerHTML = profileState.items
    .map((item) => `<option value="${optionValue(item)}">${optionValue(item)}</option>`)
    .join("");
  if (previous && profileState.items.some((item) => optionValue(item) === previous)) select.value = previous;
}

function setDirMode(mode) {
  $("dir-select").hidden = mode !== "select";
  $("dir-describe").hidden = mode !== "describe";
}

function draftFieldRows(definition) {
  const fields = (definition && definition.output && definition.output.fields) || [];
  return fields.map((f) => ({
    name: f.name,
    type: f.type,
    values: (f.values || []).join(" / ") || "-",
    required: f.required ? "是" : "否",
    nullable: f.nullable ? "是" : "否",
    limit:
      [f.pattern ? `pattern ${f.pattern}` : "", f.max_length ? `max_length ${f.max_length}` : ""]
        .filter(Boolean)
        .join("；") || "-",
  }));
}

function renderDraft(draft) {
  profileState.draft = draft;
  $("tab-draft").hidden = false;
  $("draft-id").textContent = draft.profile_id;
  $("draft-version").textContent = `v${draft.version}`;
  $("draft-source").textContent = draft.source || "agent";
  $("draft-desc").textContent = draft.description || "";
  $("draft-status").textContent = draft.status;

  const errors = draft.errors || [];
  const valid = draft.valid !== false && errors.length === 0;
  setMsg($("draft-valid"), valid ? "校验通过，可确认启用" : "校验未通过，不能确认启用", valid ? "ok" : "error");

  const table = renderTable(draftFieldRows(draft.definition), [
    { key: "name", label: "字段名" },
    { key: "type", label: "类型" },
    { key: "values", label: "枚举值" },
    { key: "required", label: "required" },
    { key: "nullable", label: "nullable" },
    { key: "limit", label: "约束" },
  ]);
  const errorList = errors.length
    ? `<h3>校验错误（${errors.length}）</h3>` +
      renderTable(
        errors.map((e) => ({ field: e.field || "-", code: e.code || "-", reason: e.reason || "-" })),
        [
          { key: "field", label: "字段路径" },
          { key: "code", label: "错误码" },
          { key: "reason", label: "原因" },
        ],
      )
    : "";
  const body = $("draft-fields");
  body.className = "msg";
  body.innerHTML = table + errorList;

  $("draft-extra-body").textContent = JSON.stringify(
    {
      mask: draft.definition && draft.definition.mask,
      prompt: draft.definition && draft.definition.prompt,
      default_recipe_id: draft.definition && draft.definition.default_recipe_id,
    },
    null,
    2,
  );
  $("draft-confirm-btn").disabled = !valid;
  $("draft-upload-btn").disabled = !valid;
  setMsg($("draft-msg"), "");
}

async function makeDraft(description) {
  const text = (description || $("direction-desc").value || "").trim();
  if (!text) {
    setWarn("请先描述方向（≤ 500 字）");
    $("direction-desc").focus();
    return;
  }
  if (text.length > 500) {
    setWarn("方向描述不超过 500 字");
    return;
  }
  const btn = $("make-draft-btn");
  btn.disabled = true;
  try {
    const resp = await fetch(`${API}/profiles/draft`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ description: text }),
    });
    if (!resp.ok) {
      setWarn(`${await parseError(resp)}`);
      return;
    }
    const body = await resp.json();
    profileState.description = text;
    $("direction-desc").value = text;
    renderDraft(body);
    switchView("draft");
  } catch (err) {
    setWarn(`网络错误：${err.message}`);
  } finally {
    btn.disabled = false;
  }
}

async function confirmDraft() {
  const draft = profileState.draft;
  if (!draft) return;
  const msg = $("draft-msg");
  const btn = $("draft-confirm-btn");
  btn.disabled = true;
  try {
    const resp = await fetch(`${API}/profiles/${draft.profile_id}/confirm`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ confirmed: true, version: draft.version }),
    });
    const body = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      const reason = (body.detail && body.detail.reason) || "";
      if (reason === "NO_APPROVED_DATASET") {
        setMsg(msg, "该版本还没有按此方向质检并获批的数据集：先点「用此草案上传取证数据」，审批通过后再来确认", "error");
      } else {
        setMsg(msg, body.message || body.code || `HTTP ${resp.status}`, "error");
      }
      btn.disabled = false;
      return;
    }
    $("draft-status").textContent = body.status;
    setMsg(msg, `方向已启用：${body.profile_id} v${body.version}`, "ok");
    await loadProfiles();
    $("profile-select").value = `${body.profile_id}|${body.version}`;
    syncBindingFromSelect();
    switchView("upload");
  } catch (err) {
    setMsg(msg, `网络错误：${err.message}`, "error");
    btn.disabled = false;
  }
}

function uploadFromDraft() {
  const draft = profileState.draft;
  if (!draft) return;
  if (draft.valid === false) {
    setMsg($("draft-msg"), "校验未通过的草案不能用于上传", "error");
    return;
  }
  $("profile-id").value = draft.profile_id;
  $("profile-version").value = draft.version;
  setWarn(
    `当前方向 ${draft.profile_id} v${draft.version} 尚未确认：本次数据仅用于取证，确认前不能创建训练任务。`,
  );
  setMsg($("draft-msg"), "已把上传方向切换为草案版本，请回 P1 选择文件", "ok");
  switchView("upload");
}

// ---------------------------------------------------------------- P5 评测报告

function esc(value) {
  return String(value ?? "-")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function fmtJson(value) {
  return value === null || value === undefined ? "-" : JSON.stringify(value);
}

function pct(value, digits = 1) {
  return `${(Number(value) * 100).toFixed(digits)}%`;
}

function conclusionClass(conclusion) {
  if (conclusion === "IMPROVED") return "improved";
  if (conclusion === "REGRESSED") return "regressed";
  return "";
}

function renderEvalSummary(summary) {
  if (!summary) {
    setMsg($("eval-body"), "尚无评测记录");
    $("eval-filter-card").hidden = true;
    return;
  }
  const m = summary.metrics || {};
  const errors = summary.error_counts || {};
  const sideErrors = (side) => ALL_TAGS.map((tag) => `${tag}=${(errors[side] || {})[tag] || 0}`).join("、");
  const banners = [];
  if (summary.formal === false) {
    banners.push(
      `<p class="hint warn">回放自检（backend=${esc(summary.backend || "replay")}）：仅验证链路，结论不得引用为实验结果（12 §5.3）。</p>`,
    );
  }
  if (summary.invalidated) {
    banners.push(`<p class="hint warn">该评测已作废（invalidated=true），结论不得引用。</p>`);
  }
  const html = [
    ...banners,
    `<div class="conclusion ${conclusionClass(summary.conclusion)}">`,
    `<strong>${esc(summary.conclusion)}</strong>`,
    `<p>${esc(summary.conclusion_reason)}</p>`,
    `</div>`,
    `<div class="metrics">`,
    metric("整单 EM（基线）", pct(m.em_a)),
    metric("整单 EM（候选）", pct(m.em_b)),
    metric("差值 Δ", (m.em_delta >= 0 ? "+" : "") + pct(m.em_delta), m.em_delta > 0 ? "ok" : m.em_delta < 0 ? "bad" : ""),
    metric("95% CI", `[${pct(m.ci_low)}, ${pct(m.ci_high)}]`),
    metric("McNemar p", m.mcnemar_p),
    metric("Schema 合规", `${pct(m.schema_pass_rate_a)} → ${pct(m.schema_pass_rate_b)}`),
    metric("宏 F1", `${m.macro_f1_a} → ${m.macro_f1_b}`),
    metric("样本 / 独立组", `${summary.n_samples} / ${summary.independent_groups}`),
    `</div>`,
    `<dl class="kv">`,
    `<dt>评测 ID</dt><dd>${esc(summary.eval_run_id)}</dd>`,
    `<dt>数据集</dt><dd>${esc(summary.split)} · 冻结集 ${esc((summary.test_frozen_sha256 || "").slice(0, 16))}…</dd>`,
    `<dt>基线 / 候选</dt><dd>${esc(summary.baseline_model)} / ${esc(summary.candidate_model)}</dd>`,
    `<dt>失败分布 A</dt><dd>${esc(sideErrors("a"))}</dd>`,
    `<dt>失败分布 B</dt><dd>${esc(sideErrors("b"))}</dd>`,
    `<dt>生成时间</dt><dd>${esc(summary.created_at)}</dd>`,
    `</dl>`,
    `<p class="hint">差值置信区间跨零即写「未观测到显著差异」，不按点估计上调结论（07 §5.2）。</p>`,
  ].join("");

  const body = $("eval-body");
  body.className = "msg";
  body.innerHTML = html;
  $("eval-filter-card").hidden = false;
}

function renderTagFilters(groupCounts) {
  const counts = groupCounts || {};
  const buttons = [`<button class="tag-btn ${evalState.tag === "" ? "active" : ""}" data-tag="">全部</button>`];
  ALL_TAGS.filter((tag) => ERROR_TAGS.includes(tag) || (counts[tag] || 0) > 0).forEach((tag) => {
    buttons.push(
      `<button class="tag-btn ${evalState.tag === tag ? "active" : ""}" data-tag="${tag}">${tag}（${counts[tag] || 0}）</button>`,
    );
  });
  const container = $("eval-tags");
  container.innerHTML = buttons.join("");
  container.querySelectorAll(".tag-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      evalState.tag = btn.dataset.tag;
      if (evalState.tag) evalState.onlyMismatch = true;
      evalState.page = 1;
      loadEvalItems();
    });
  });
}

function renderEvalItems(payload) {
  const rows = payload.items || [];
  $("only-mismatch").checked = evalState.onlyMismatch;
  renderTagFilters(payload.mismatch_by_tag);

  if (!rows.length) {
    setMsg($("eval-items"), "当前筛选条件下没有样本");
  } else {
    const head = ["sample_id", "gold", "pred_a", "pred_b", "标签 A", "标签 B"]
      .map((label) => `<th>${label}</th>`)
      .join("");
    const body = rows
      .map(
        (r) =>
          `<tr><td>${esc(r.sample_id)}</td>` +
          `<td class="json">${esc(fmtJson(r.gold))}</td>` +
          `<td class="json">${esc(fmtJson(r.pred_a))}</td>` +
          `<td class="json">${esc(fmtJson(r.pred_b))}</td>` +
          `<td>${r.correct_a ? "OK" : esc(r.error_tag_a || "-")}</td>` +
          `<td>${r.correct_b ? "OK" : esc(r.error_tag_b || "-")}</td></tr>`,
      )
      .join("");
    const view = $("eval-items");
    view.className = "msg";
    view.innerHTML = `<table><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table>`;
  }

  evalState.total = payload.total || 0;
  const pages = Math.max(1, Math.ceil(evalState.total / evalState.pageSize));
  $("eval-page").textContent = `第 ${evalState.page} / ${pages} 页，共 ${evalState.total} 条 · 差异样本 ${payload.mismatch_count || 0} 条`;
  $("eval-prev").disabled = evalState.page <= 1;
  $("eval-next").disabled = evalState.page >= pages;
}

async function loadEvalItems() {
  if (!evalState.runId) return;
  const params = new URLSearchParams({
    only_mismatch: String(evalState.onlyMismatch),
    page: String(evalState.page),
    page_size: String(evalState.pageSize),
  });
  if (evalState.tag) params.set("error_tag", evalState.tag);
  const resp = await fetch(`${API}/evals/${evalState.runId}/items?${params.toString()}`);
  if (!resp.ok) {
    setMsg($("eval-items"), await parseError(resp), "error");
    return;
  }
  renderEvalItems(await resp.json());
}

async function loadEval(runId) {
  const id = (runId || $("eval-id").value).trim();
  if (!id) {
    setMsg($("eval-body"), "请先填写评测 ID", "error");
    return;
  }
  const resp = await fetch(`${API}/evals/${id}`);
  if (!resp.ok) {
    setMsg($("eval-body"), await parseError(resp), "error");
    return;
  }
  evalState.runId = id;
  evalState.summary = await resp.json();
  evalState.page = 1;
  $("eval-id").value = id;
  renderEvalSummary(evalState.summary);
  await loadEvalItems();
}

// ---------------------------------------------------------------- P6 产物与预览

function renderSide(title, side) {
  const status = side.error
    ? `<span class="tag tag-bad">${esc(side.error)}</span>`
    : side.schema_ok
      ? '<span class="tag tag-ok">合规</span>'
      : '<span class="tag tag-warn">不合规</span>';
  const parsed = side.parsed ? `<pre class="json-block">${esc(JSON.stringify(side.parsed, null, 2))}</pre>` : "";
  const raw = side.raw && !side.parsed ? `<pre class="json-block">${esc(side.raw)}</pre>` : "";
  return `<div class="eval-summary"><h3>${title} ${status}</h3>
    <p class="hint">耗时 ${side.latency_ms} ms</p>${parsed}${raw}</div>`;
}

async function runPreview(event) {
  event.preventDefault();
  const body = $("preview-body");
  const text = $("preview-text").value.trim();
  if (!text) {
    setMsg(body, "请先输入待预览文本", "error");
    return;
  }
  const payload = {
    input_text: text,
    baseline: { type: $("preview-base-type").value, model: $("preview-base-model").value.trim() },
    candidate: { type: $("preview-cand-type").value, model: $("preview-cand-model").value.trim() },
  };
  if (payload.candidate.type === "peft") {
    const adapter = $("preview-adapter").value.trim();
    if (adapter) payload.candidate.adapter = adapter;
  }
  const jobId = $("artifact-job-id").value.trim();
  if (jobId) payload.job_id = jobId;
  else {
    const picked = $("preview-profile").value;
    if (!picked) {
      setMsg(body, "请先选择判定方向（或填写任务 ID）", "error");
      return;
    }
    const [profileId, version] = picked.split("|");
    payload.profile_id = profileId;
    payload.profile_version = version;
  }

  const btn = $("preview-btn");
  btn.disabled = true;
  setMsg(body, "两路推理中…（单路超时 60 秒）");
  try {
    const resp = await fetch(`${API}/preview/compare`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      setMsg(body, data.message || data.code || `HTTP ${resp.status}`, "error");
      return;
    }
    const diff = data.diff || {};
    const changed = diff.changed_fields;
    const diffText =
      !diff.comparable || changed === null
        ? "无法比较（有一侧未产出可解析的 JSON 对象）"
        : changed.length
          ? changed.map((f) => esc(f)).join("、")
          : "无";
    body.className = "msg";
    body.innerHTML =
      renderSide("基座", data.baseline) +
      renderSide("候选", data.candidate) +
      `<p class="hint">差异字段：${diffText}　｜　方向 v${esc(String(data.profile.version))}（${esc(
        data.profile.definition_sha256.slice(0, 12),
      )}…）</p>`;
  } catch (err) {
    setMsg(body, `网络错误：${err.message}`, "error");
  } finally {
    btn.disabled = false;
  }
}

async function loadArtifacts() {
  const body = $("artifact-body");
  const jobId = $("artifact-job-id").value.trim();
  if (!jobId) {
    setMsg(body, "请先填写任务 ID", "error");
    return;
  }
  try {
    const [artifactResp, releaseResp] = await Promise.all([
      fetch(`${API}/jobs/${jobId}/artifacts`),
      fetch(`${API}/jobs/${jobId}/release`),
    ]);
    if (!artifactResp.ok) {
      setMsg(body, await parseError(artifactResp), "error");
      return;
    }
    const data = await artifactResp.json();
    if (releaseResp.ok) {
      const release = await releaseResp.json();
      $("release-state").textContent = release.release_state;
    }
    $("preview-profile-hint").textContent = `已绑定任务 ${jobId}：按该任务的 profile 快照判定。`;
    body.className = "msg";
    body.innerHTML = data.total
      ? renderTable(
          data.items.map((item) => ({
            kind: item.kind,
            path: item.path,
            sha256: item.sha256,
            size: `${item.size_bytes} B`,
            at: item.created_at,
          })),
          [
            { key: "kind", label: "类型" },
            { key: "path", label: "路径" },
            { key: "sha256", label: "sha256" },
            { key: "size", label: "大小" },
            { key: "at", label: "生成时间" },
          ],
        )
      : '<p class="hint">该任务还没有产物（训练完成且 worker 回传后才有 ADAPTER）</p>';
  } catch (err) {
    setMsg(body, `网络错误：${err.message}`, "error");
  }
}

async function bootstrapEval() {
  // 默认只看正式结果；本机只有回放自检时退化为展示最近一条回放（页面上会显式标注不作结论）
  let resp = await fetch(`${API}/evals?limit=1`);
  if (!resp.ok) return;
  let body = await resp.json();
  if (!body.items.length) {
    resp = await fetch(`${API}/evals?limit=1&include_replay=true`);
    if (!resp.ok) return;
    body = await resp.json();
  }
  if (!body.items.length) return;
  evalState.runId = body.items[0].eval_run_id;
  $("eval-id").value = evalState.runId;
  await loadEval(evalState.runId);
}

$("upload-form").addEventListener("submit", uploadDataset);

$("refresh-btn").addEventListener("click", refreshReport);
$("load-report-btn").addEventListener("click", loadReport);
$("approve-btn").addEventListener("click", () => decide(true));
$("reject-btn").addEventListener("click", () => decide(false));
$("load-eval-btn").addEventListener("click", () => loadEval());
$("eval-refresh-btn").addEventListener("click", () => loadEval(evalState.runId || undefined));
$("only-mismatch").addEventListener("change", (event) => {
  evalState.onlyMismatch = event.target.checked;
  evalState.page = 1;
  loadEvalItems();
});
$("eval-prev").addEventListener("click", () => {
  if (evalState.page > 1) {
    evalState.page -= 1;
    loadEvalItems();
  }
});
$("eval-next").addEventListener("click", () => {
  evalState.page += 1;
  loadEvalItems();
});
document.querySelectorAll(".tab").forEach((tab) => tab.addEventListener("click", () => switchView(tab.dataset.view)));
document.querySelectorAll('input[name="dir-mode"]').forEach((radio) =>
  radio.addEventListener("change", () => setDirMode(radio.value)),
);
$("profile-select").addEventListener("change", syncBindingFromSelect);
$("make-draft-btn").addEventListener("click", () => makeDraft());
$("draft-confirm-btn").addEventListener("click", confirmDraft);
$("draft-upload-btn").addEventListener("click", uploadFromDraft);
$("draft-back-btn").addEventListener("click", () => makeDraft(profileState.description));
$("load-artifacts-btn").addEventListener("click", loadArtifacts);
$("artifact-job-id").addEventListener("input", () => {
  // 任务 ID 一变，上一轮的产物、发布状态与预览绑定都必须清掉，避免张冠李戴
  $("release-state").textContent = "-";
  setMsg($("artifact-body"), "尚未加载");
  $("preview-profile-hint").textContent = "未绑定任务：按上方选择的 ACTIVE 方向判定。";
});
$("preview-form").addEventListener("submit", runPreview);
loadProfiles();
bootstrapReport();
bootstrapEval();

