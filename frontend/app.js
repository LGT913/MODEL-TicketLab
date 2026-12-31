const API = "/api/v1";
const state = { datasetId: null, report: null };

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
  return `<div class="metric ${kind}"><span>${label}</span><strong>${value}</strong></div>`;
}

function renderTable(rows, columns) {
  if (!rows.length) return `<p class="hint">无</p>`;
  const head = columns.map((c) => `<th>${c.label}</th>`).join("");
  const body = rows
    .map((r) => `<tr>${columns.map((c) => `<td>${r[c.key] ?? "-"}</td>`).join("")}</tr>`)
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

$("upload-form").addEventListener("submit", uploadDataset);
$("refresh-btn").addEventListener("click", refreshReport);
$("load-report-btn").addEventListener("click", loadReport);
$("approve-btn").addEventListener("click", () => decide(true));
$("reject-btn").addEventListener("click", () => decide(false));
document.querySelectorAll(".tab").forEach((tab) => tab.addEventListener("click", () => switchView(tab.dataset.view)));
bootstrapReport();
