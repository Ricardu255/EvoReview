const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];

const titles = {
  overview: "运行总览",
  review: "发起审查",
  tasks: "任务中心",
  skills: "Skill 注册中心",
  evolution: "演进实验室",
  admin: "租户管理",
};

const stateLabels = {
  PENDING: "等待中",
  PLANNING: "规划中",
  EXECUTING: "执行中",
  REVIEWING: "汇总中",
  SUCCESS: "已完成",
  FAILED: "失败",
  CANCELLED: "已取消",
  PAUSED_BUDGET: "等待追加预算",
};

let selectedTask = null;
let selectedTaskData = null;
let accessToken = localStorage.getItem("evoagent_token") || "";
let toastTimer = null;
let pageTurning = false;
let turnTimer = null;
let turnEndTimer = null;
const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)");

function escapeHtml(value) {
  const node = document.createElement("div");
  node.textContent = value ?? "";
  return node.innerHTML;
}

function escapeAttr(value) {
  // Text-node serialization leaves quotes untouched; attributes need them escaped.
  return escapeHtml(value).replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}

function formatTime(value) {
  if (!value) return "时间未知";
  const date = new Date(value);
  return Number.isNaN(date.getTime())
    ? String(value)
    : new Intl.DateTimeFormat("zh-CN", {
        month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit",
      }).format(date);
}

function formatJson(value) {
  return JSON.stringify(value, null, 2);
}

async function api(path, options = {}) {
  const headers = { ...(options.headers || {}) };
  if (accessToken) headers.Authorization = `Bearer ${accessToken}`;
  const response = await fetch(path, { ...options, headers });
  const contentType = response.headers.get("content-type") || "";
  const data = contentType.includes("json") ? await response.json() : await response.text();

  if (response.status === 401) {
    if (accessToken && !path.startsWith("/v1/auth/login")) {
      // The stored token is no longer accepted: drop it so the page stops
      // replaying a dead credential on every request.
      accessToken = "";
      localStorage.removeItem("evoagent_token");
    }
    $("#login-overlay").classList.remove("hidden");
    $("#logout").classList.add("hidden");
  }
  if (!response.ok) {
    const plainText = typeof data === "string" && !/<[a-z][\s\S]*>/i.test(data) ? data.trim() : "";
    const message = typeof data === "object"
      ? data.error || data.detail
      : plainText || `请求失败 (${response.status})`;
    throw new Error(message || response.statusText || "请求失败");
  }
  return data;
}

function toast(message) {
  const element = $("#toast");
  element.textContent = message;
  element.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => element.classList.remove("show"), 2600);
}

function setButtonBusy(button, busy, busyText) {
  if (!button) return;
  button.setAttribute("aria-busy", String(busy));
  if (busy) {
    button.dataset.label = button.innerHTML;
    button.disabled = true;
    button.textContent = busyText;
  } else {
    button.disabled = false;
    if (button.dataset.label) button.innerHTML = button.dataset.label;
  }
}

function viewFromHash(value) {
  const view = String(value || "").replace(/^\/+/, "");
  return titles[view] ? view : "overview";
}

function activeView() {
  const element = $(".view.active");
  return element ? element.id.replace(/^view-/, "") : "";
}

function applyView(view) {
  $$(".view").forEach((element) => element.classList.remove("active"));
  $$(".nav-item").forEach((element) => {
    const active = element.dataset.view === view;
    element.classList.toggle("active", active);
    element.setAttribute("aria-current", active ? "page" : "false");
  });
  const target = $(`#view-${view}`);
  if (target) target.classList.add("active");
  $("#page-title").textContent = titles[view];
  document.title = `${titles[view]} · EvoReview`;

  if (view === "tasks") loadTasks();
  if (view === "skills") loadSkills();
  if (view === "evolution") loadFailures();
  if (view === "admin") loadAdmin();
  window.scrollTo({ top: 0, behavior: reduceMotion.matches ? "auto" : "smooth" });
  const main = $("#main-content");
  if (main) main.focus({ preventScroll: true });
}

function show(view, updateHash = true, animate = true) {
  view = titles[view] ? view : "overview";
  if (updateHash && location.hash !== `#${view}`) {
    history.pushState(null, "", `#${view}`);
  }
  const target = $(`#view-${view}`);
  const current = $(".view.active");
  if (!target) return;

  if (animate === false || reduceMotion.matches || !current || current === target || pageTurning) {
    applyView(view);
    return;
  }

  pageTurning = true;
  document.body.classList.add("is-turning");
  const sheet = $("#page-turn");
  if (sheet) sheet.classList.add("turning");
  clearTimeout(turnTimer);
  clearTimeout(turnEndTimer);
  turnTimer = setTimeout(() => applyView(view), 280);
  turnEndTimer = setTimeout(() => {
    if (sheet) sheet.classList.remove("turning");
    document.body.classList.remove("is-turning");
    pageTurning = false;
  }, 650);
}

$$(".nav-item").forEach((button) => button.addEventListener("click", () => show(button.dataset.view)));
$$("[data-jump]").forEach((button) => button.addEventListener("click", () => show(button.dataset.jump)));
window.addEventListener("hashchange", () => {
  const view = viewFromHash(location.hash.slice(1));
  if (view !== activeView()) show(view, false);
});
window.addEventListener("popstate", () => {
  const view = viewFromHash(location.hash.slice(1));
  if (view !== activeView()) show(view, false);
});

function taskRows(tasks) {
  if (!tasks?.length) {
    return '<div class="empty-state"><span><b>还没有审查任务</b>提交一个 Diff 开始首次审查</span></div>';
  }
  return tasks.map((task) => {
    const state = String(task.state || "PENDING").toUpperCase();
    const repository = escapeHtml(task.repository || "未命名仓库");
    const pr = task.pull_request ? `PR #${escapeHtml(task.pull_request)}` : "手动审查";
    return `
      <button class="task-row" data-task="${escapeAttr(task.id)}" type="button">
        <span class="task-main">
          <span class="task-glyph">PR</span>
          <span class="task-copy">
            <span class="task-name">${repository}</span>
            <span class="task-meta"><span>${pr}</span><span>${escapeHtml(formatTime(task.created_at))}</span></span>
          </span>
        </span>
        <span class="status state-${state.toLowerCase()}">${stateLabels[state] || escapeHtml(state)}</span>
      </button>`;
  }).join("");
}

function bindTasks(root) {
  $$("[data-task]", root).forEach((row) => row.addEventListener("click", () => openTask(row.dataset.task)));
}

function statCard(label, value, note, style, icon) {
  return `<article class="stat ${escapeAttr(style)}" data-icon="${escapeAttr(icon)}">
    <span class="ledger-label">${escapeHtml(label)}</span>
    <b class="ledger-value">${escapeHtml(String(value))}</b>
    <small class="ledger-note">${escapeHtml(note)}</small>
  </article>`;
}

function renderLlmRuntime(llm = {}, runMode = {}) {
  const enabled = Boolean(llm.enabled);
  const failed = Boolean(llm.error);
  const provider = String(llm.provider || "local");
  const model = String(llm.model || "");
  const detail = failed
    ? "暂时无法读取模型配置"
    : enabled
      ? `${provider} / ${model || "默认模型"}，参与上下文审查与风险判断`
      : "未配置模型；agentic 审查暂不可用";
  const state = failed ? "读取失败" : enabled ? "已启用" : "待配置";
  const runtime = failed
    ? "运行时状态未知"
    : enabled
      ? `${provider} / ${model || "模型已配置"}`
      : "agentic / 需要模型配置";

  const chain = $("#execution-chain");
  if (chain) {
    const scanner = '<div class="agent-step"><b>01</b><span><strong>Tool / Scanner</strong><small>规则、AST 与代码搜索提供事实</small></span><em>事实</em></div>';
    const gate = '<i class="flow-line"></i><div class="agent-step"><b>03</b><span><strong>Gate</strong><small>格式、证据、置信度与发布门禁</small></span><em class="done">门禁</em></div>';
    const llmStep = `<i class="flow-line"></i><div class="agent-step is-active" id="llm-agent-step"><b>02</b><span><strong>4-role LLM Agents</strong><small id="llm-agent-detail">${escapeHtml(detail)}</small></span><em id="llm-agent-state">${escapeHtml(state)}</em></div>`;
    chain.innerHTML = scanner + llmStep + gate;
  }

  const step = $("#llm-agent-step");
  if (step) {
    step.classList.remove("is-pending");
    step.classList.toggle("is-active", enabled);
    step.classList.toggle("is-disabled", !enabled && !failed);
    step.classList.toggle("is-error", failed);
    const detailNode = $("#llm-agent-detail");
    const stateNode = $("#llm-agent-state");
    if (detailNode) detailNode.textContent = detail;
    if (stateNode) stateNode.textContent = state;
  }

  const status = $("#llm-runtime-status");
  status.className = `runtime-status ${failed ? "is-error" : enabled ? "is-active" : "is-disabled"}`;
  status.textContent = state;
  const capability = $("#llm-capability");
  capability.classList.toggle("is-active", enabled);
  capability.classList.toggle("is-disabled", !enabled && !failed);
  capability.classList.toggle("is-error", failed);
  $("#llm-capability-detail").textContent = detail;
  $("#llm-runtime-model").textContent = runtime;
}

async function loadDashboard() {
  try {
    const data = await api("/api/dashboard");
    renderLlmRuntime(data.llm, data.run_mode);
    const modeSelect = $("#review-mode");
    const modelReady = Boolean(data.llm?.enabled);
    if (modeSelect) {
      modeSelect.value = "agentic";
      modeSelect.disabled = !modelReady;
    }
    const reviewSubmit = $('button[type="submit"]', $("#review-form"));
    if (reviewSubmit) reviewSubmit.disabled = !modelReady;
    const reviewHint = $("#review-hint");
    if (reviewHint) reviewHint.classList.toggle("hidden", modelReady);
    $("#system-status").textContent = `${data.queue} · ${data.orchestrator}`;
    const stats = data.stats || {};
    const rate = Math.round(Number(stats.success_rate || 0) * 100);
    const collageTasks = $("#collage-tasks");
    if (collageTasks) collageTasks.textContent = String(stats.tasks_total ?? 0);
    const collageRate = $("#collage-rate");
    if (collageRate) collageRate.textContent = `${rate}%`;
    $("#stats").innerHTML = [
      statCard("总任务", stats.tasks_total ?? 0, "累计审查任务", "", "ALL"),
      statCard("已完成", stats.tasks_success ?? 0, "通过质量门禁", "success", "OK"),
      statCard("失败", stats.tasks_failed ?? 0, "需要进一步处理", "failed", "ERR"),
      statCard("成功率", `${rate}%`, "全部任务成功率", "rate", "RATE"),
      statCard("待处理案例", stats.unresolved_failure_cases ?? 0, "未解决反馈", "feedback", "OPEN"),
      statCard("活跃 Skills", stats.active_skill_versions ?? 0, "当前生效版本", "skills", "SK"),
    ].join("");
    $("#recent-tasks").innerHTML = taskRows((data.tasks || []).slice(0, 5));
    bindTasks($("#recent-tasks"));
  } catch (error) {
    renderLlmRuntime({ error: true }, {});
    $("#system-status").textContent = "服务连接异常";
    const collageTasks = $("#collage-tasks");
    if (collageTasks) collageTasks.textContent = "—";
    const collageRate = $("#collage-rate");
    if (collageRate) collageRate.textContent = "—";
    $("#stats").innerHTML = '<div class="empty-state"><span><b>暂时无法读取数据</b>请检查服务状态后重试</span></div>';
    $("#recent-tasks").innerHTML = '<div class="empty-state"><span>数据加载失败</span></div>';
    toast(error.message);
  }
}

async function loadTasks() {
  const root = $("#all-tasks");
  root.innerHTML = '<div class="list-loading"></div><div class="list-loading"></div>';
  try {
    const params = new URLSearchParams({ limit: "50" });
    const state = $("#task-state-filter")?.value || "";
    const repository = $("#task-repository-filter")?.value.trim() || "";
    if (state) params.set("state", state);
    if (repository) params.set("repository", repository);
    const data = await api(`/api/tasks?${params.toString()}`);
    root.innerHTML = taskRows(data.tasks || []);
    bindTasks(root);
  } catch (error) {
    root.innerHTML = '<div class="empty-state"><span>任务加载失败</span></div>';
    toast(error.message);
  }
}

function renderTaskReport(task) {
  const report = task.report && typeof task.report === "object" ? task.report : null;
  const state = String(task.state || "PENDING").toUpperCase();
  const pr = task.pull_request ? `PR #${task.pull_request}` : "手动审查";
  const meta = `${pr} · ${formatTime(task.created_at)} · ${stateLabels[state] || state}`;
  const nameNode = $("#report-task-name");
  if (nameNode) nameNode.textContent = task.repository || "未命名仓库";
  const metaNode = $("#report-task-meta");
  if (metaNode) metaNode.textContent = meta;

  if (!report) {
    const summary = state === "PAUSED_BUDGET"
      ? "本次审查预算不足，已保留进度。追加 Token 后可继续处理未完成的批次。"
      : "任务尚未生成报告。";
    return `<p class="report-summary">${summary}</p>
      <details class="report-details"><summary>查看原始任务数据</summary><pre>${escapeHtml(formatJson(task))}</pre></details>`;
  }

  const findings = Array.isArray(report.findings) ? report.findings : [];
  const execution = report.execution || {};
  const facts = [
    `<span>风险 <b>${escapeHtml(report.risk || "unknown")}</b></span>`,
    `<span>审查器 <b>${escapeHtml(report.reviewer || "unknown")}</b></span>`,
    `<span>结论 <b>${findings.length}</b></span>`,
  ];
  if (execution.llm_calls !== undefined || execution.tool_calls !== undefined) {
    facts.push(
      `<span>LLM <b>${escapeHtml(String(execution.llm_calls ?? 0))}</b>` +
      ` · 工具 <b>${escapeHtml(String(execution.tool_calls ?? 0))}</b>` +
      ` · Tokens <b>${escapeHtml(String(execution.total_tokens ?? 0))}</b></span>`
    );
  }

  const findingHtml = findings.length ? findings.map((item) => {
    const rawSeverity = String(item.severity || "medium").toLowerCase();
    const severity = ["critical", "high", "medium", "low"].includes(rawSeverity)
      ? rawSeverity : "medium";
    const refs = Array.isArray(item.evidence_refs)
      ? item.evidence_refs.filter((ref) => ref && ref.evidence_id)
      : [];
    return `<article class="report-finding">
      <div class="finding-head">
        <strong>${escapeHtml(item.title || "未命名结论")}</strong>
        <span class="sev ${severity}">${escapeHtml(severity.toUpperCase())}</span>
        <span class="finding-loc">${escapeHtml(item.path || "?")}:${escapeHtml(String(item.line ?? "?"))} · ${escapeHtml(item.rule_id || "")}${item.confidence !== undefined ? ` · 置信度 ${escapeHtml(Number(item.confidence).toFixed(2))}` : ""}</span>
      </div>
      <p>${escapeHtml(item.explanation || "")}</p>
      <dl>
        <dt>证据</dt><dd><code>${escapeHtml(item.evidence || "—")}</code></dd>
        <dt>修复</dt><dd>${escapeHtml(item.fix || "—")}</dd>
        <dt>测试</dt><dd>${escapeHtml(item.test || "—")}</dd>
        ${refs.length ? `<dt>引用</dt><dd>${refs.map((ref) => escapeHtml(ref.evidence_id)).join(" · ")}</dd>` : ""}
      </dl>
    </article>`;
  }).join("") : '<p class="report-empty">没有通过门禁的结论。</p>';

  return `<p class="report-summary">${escapeHtml(report.summary || "没有摘要。")}</p>
    <div class="report-facts">${facts.join("")}</div>
    <div class="report-findings">${findingHtml}</div>
    <details class="report-details"><summary>查看原始任务数据</summary><pre>${escapeHtml(formatJson(task))}</pre></details>`;
}

async function openTask(id, retries = 0) {
  selectedTask = id;
  selectedTaskData = null;
  $("#resume-budget").reset();
  $("#resume-budget").classList.add("hidden");
  $$(".report-title-actions button").forEach(button => button.classList.add("hidden"));
  show("tasks");
  $("#task-report").innerHTML = '<div class="report-empty">正在加载任务报告…</div>';
  $("#report-task-name").textContent = "任务报告";
  $("#report-task-meta").textContent = "";
  $("#feedback-panel").classList.add("hidden");
  try {
    const task = await api(`/v1/tasks/${encodeURIComponent(id)}`);
    if (id !== selectedTask) return;
    selectedTaskData = task;
    const state = String(task.state || "").toUpperCase();
    $("#task-report").innerHTML = renderTaskReport(task);
    $("#create-fix").classList.toggle("hidden", !(task.report && task.pull_request));
    const running = ["PENDING", "PLANNING", "EXECUTING", "REVIEWING"].includes(state);
    // The resume endpoint acknowledges enqueueing before a worker runs.
    if (running && retries > 0) {
      setTimeout(() => {
        if (activeView() === "tasks" && selectedTaskData === task) openTask(id, retries - 1);
      }, 1000);
    }
    const paused = state === "PAUSED_BUDGET";
    const canResume = task.actions?.resume ?? ["FAILED", "CANCELLED", "PAUSED_BUDGET"].includes(state);
    const canCancel = task.actions?.cancel ?? (running || paused);
    $("#cancel-task").classList.toggle("hidden", !canCancel);
    $("#resume-budget").classList.toggle("hidden", !paused || !canResume);
    $("#resume-task").classList.toggle("hidden", paused || !canResume);
    $("#redeliver-comment").classList.toggle(
      "hidden", !(state === "SUCCESS" && task.report && task.input?.github_issue_url),
    );
    const feedbackReady = task.state === "SUCCESS" && task.report;
    $("#feedback-panel").classList.toggle("hidden", !feedbackReady);
    if (feedbackReady) {
      populateFeedbackFindings(task.report.findings || []);
      await loadTaskFeedback(id);
    }
  } catch (error) {
    if (id !== selectedTask) return;
    $("#task-report").textContent = error.message;
    selectedTaskData = null;
  }
}

const feedbackLabels = {
  false_positive: "误报",
  missed_issue: "漏报",
  bad_fix: "坏修复",
  accepted: "已接受",
};

function populateFeedbackFindings(findings) {
  const select = $("#feedback-finding");
  select.innerHTML = '<option value="">不关联已有结论</option>' + findings.map((finding, index) => {
    const identity = `${finding.rule_id || "未命名规则"} · ${finding.path || "未知文件"}:${finding.line || "?"}`;
    return `<option value="${index}">${escapeHtml(identity)}</option>`;
  }).join("");
  $("#feedback-result").textContent = "";
}

function renderTaskFeedback(cases) {
  const root = $("#task-feedback-history");
  if (!cases.length) {
    root.innerHTML = '<p class="feedback-empty">尚无反馈。提交后，它会在这里保留并进入后续评测。</p>';
    return;
  }
  root.innerHTML = `<p class="list-section-label">本任务反馈</p>${cases.map((item) => {
    const payload = item.payload || {};
    const finding = payload.finding || {};
    const reference = finding.rule_id
      ? `${finding.rule_id}${finding.path ? ` · ${finding.path}:${finding.line || "?"}` : ""}`
      : "未关联审查结论";
    return `<div class="feedback-case">
      <span class="feedback-case-type">${escapeHtml(feedbackLabels[item.category] || item.category)}</span>
      <span class="feedback-case-copy"><b>${escapeHtml(reference)}</b><small>${escapeHtml(payload.note || "未填写说明")}</small></span>
      <span class="status ${item.resolved ? "state-success" : "state-pending"}">${item.resolved ? "已解决" : "待评测"}</span>
    </div>`;
  }).join("")}`;
}

async function loadTaskFeedback(taskId) {
  const root = $("#task-feedback-history");
  root.innerHTML = '<p class="feedback-empty">正在读取本任务反馈…</p>';
  try {
    const data = await api(`/v1/tasks/${encodeURIComponent(taskId)}/feedback`);
    if (selectedTask === taskId) renderTaskFeedback(data.cases || []);
  } catch (error) {
    root.innerHTML = `<p class="feedback-empty">无法读取反馈历史：${escapeHtml(error.message)}</p>`;
  }
}

async function loadSkills() {
  const root = $("#skill-list");
  root.innerHTML = '<div class="skill-card loading"></div><div class="skill-card loading"></div>';
  try {
    const data = await api("/api/skills");
    renderLlmRuntime(data.llm);
    const skills = (data.skills || []).filter((skill) => skill.name !== "llm-review");
    root.innerHTML = skills.length ? skills.map((skill) => `
      <article class="skill-card">
        <div class="skill-top">
          <span class="skill-kind">${skill.sandboxed ? "SANDBOXED SKILL" : "ACTIVE SKILL"}</span>
          <span class="skill-version">v${escapeHtml(skill.version)}</span>
        </div>
        <h3>${escapeHtml(skill.name)}</h3>
        <p>${escapeHtml(skill.description || "暂无能力描述")}</p>
        <div class="skill-foot">
          <span>${escapeHtml(skill.source)}</span>
          <span>${skill.sandboxed ? "隔离运行" : "可用"}</span>
        </div>
      </article>`).join("") : '<div class="empty-state"><span><b>尚未加载 Skill</b>扫描目录以加载可用能力</span></div>';
  } catch (error) {
    renderLlmRuntime({ error: true });
    root.innerHTML = '<div class="empty-state"><span>Skills 加载失败</span></div>';
    toast(error.message);
  }
}

function replayScore(value) {
  return Number.isFinite(value) ? value.toFixed(3) : "N/A";
}

async function loadFailures() {
  const [failuresResult, statusResult, runsResult, versionsResult] = await Promise.allSettled([
    api("/api/failures"),
    api("/v1/evolution/status"),
    api("/v1/evolution/runs?limit=5"),
    api("/v1/skills/llm-review/versions"),
  ]);
  const failuresData = failuresResult.status === "fulfilled" ? failuresResult.value : {};
  const runsData = runsResult.status === "fulfilled" ? runsResult.value : {};
  if (statusResult.status === "fulfilled") {
    $("#evolution-status").textContent = formatJson(statusResult.value);
  } else {
    $("#evolution-status").textContent = "暂时无法读取评测状态。";
  }
  if (versionsResult.status === "fulfilled") {
    const versions = versionsResult.value.versions || [];
    // Legacy numeric columns use zero when a replay had no score.
    const recentScores = new Map((runsData.runs || [])
      .filter(run => run.skill_name === "llm-review" && run.metrics?.candidate)
      .map(run => [run.candidate_version, run.metrics.candidate.score]));
    $("#prompt-versions").textContent = versions.length
      ? versions.map((item) => (
        `v${item.version} · score ${replayScore(recentScores.has(item.version) ? recentScores.get(item.version) : item.score)}` +
        `${item.active ? " · ACTIVE" : ""} · ${item.prompt_sha256.slice(0, 12)}`
      )).join("\n")
      : "尚无 Prompt 版本。";
  } else {
    $("#prompt-versions").textContent = "暂时无法读取版本链。";
  }
  const rejected = [failuresResult, statusResult, runsResult, versionsResult]
    .find((result) => result.status === "rejected");
  if (rejected) toast(rejected.reason?.message || "部分反馈数据读取失败");
  const cases = failuresData.cases || [];
  const runs = runsData.runs || [];
  const failureHtml = cases.length
    ? cases.slice(0, 8).map((item) => `
        <div class="task-row">
          <span class="task-main"><span class="task-glyph">FC</span><span class="task-copy">
            <span class="task-name">${escapeHtml(feedbackLabels[item.category] || item.category)}</span>
            <span class="task-meta"><span>${escapeHtml(item.task_id)}</span><span>${escapeHtml((item.payload || {}).note || "无说明")}</span></span>
          </span></span>
          <span class="status ${item.resolved ? "state-success" : "state-pending"}">${item.resolved ? "已解决" : "待处理"}</span>
        </div>`).join("")
    : '<div class="empty-state"><span><b>暂无失败反馈</b>系统当前没有未处理案例</span></div>';
  const historyHtml = runs.length
    ? `<p class="list-section-label">最近评测</p>${runs.map((run) => `
        <div class="task-row">
          <span class="task-main"><span class="task-glyph">V${escapeHtml(run.candidate_version)}</span><span class="task-copy">
            <span class="task-name">${escapeHtml(run.decision)}</span>
            <span class="task-meta">${replayScore(run.metrics?.candidate ? run.metrics.candidate.score : run.candidate_score)} vs ${replayScore(run.metrics?.baseline ? run.metrics.baseline.score : run.baseline_score)}</span>
          </span></span>
        </div>`).join("")}`
    : "";
  $("#failure-list").innerHTML = failureHtml + historyHtml;
}

$("#review-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const button = $('button[type="submit"]', form);
  const values = new FormData(form);
  // A disabled <select> is omitted from FormData, so fall back to the sole
  // supported mode instead of sending null (which the API rejects).
  const body = {
    repository: values.get("repository"),
    diff: values.get("diff"),
    mode: values.get("mode") || "agentic",
  };
  if (values.get("pull_request")) body.pull_request = Number(values.get("pull_request"));
  const asyncQuery = values.get("async") ? "?async=true" : "";
  const output = $("#review-result");
  output.classList.remove("empty");
  output.textContent = "正在提交审查任务…";
  setButtonBusy(button, true, "正在提交…");
  try {
    const data = await api(`/v1/reviews${asyncQuery}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    output.textContent = formatJson(data);
    toast("审查任务已成功提交");
    loadDashboard();
  } catch (error) {
    output.textContent = error.message;
  } finally {
    setButtonBusy(button, false);
  }
});

$("#create-fix").addEventListener("click", async () => {
  if (!selectedTask) return;
  const button = $("#create-fix");
  setButtonBusy(button, true, "正在创建…");
  try {
    const data = await api(`/v1/tasks/${encodeURIComponent(selectedTask)}/fix`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: "{}",
    });
    $("#task-report").textContent = formatJson(data);
    toast("修复分支已创建");
  } catch (error) {
    toast(error.message);
  } finally {
    setButtonBusy(button, false);
  }
});

$("#cancel-task").addEventListener("click", async () => {
  if (!selectedTask) return;
  const id = selectedTask;
  const button = $("#cancel-task");
  setButtonBusy(button, true, "正在取消…");
  try {
    const data = await api(`/v1/tasks/${encodeURIComponent(selectedTask)}/cancel`, {
      method: "POST",
    });
    toast(data.cancel_requested ? "取消请求已提交" : "任务当前无法取消");
    if (id === selectedTask && activeView() === "tasks") await openTask(id, 2);
    loadDashboard();
  } catch (error) {
    toast(error.message);
  } finally {
    setButtonBusy(button, false);
  }
});

async function resumeTask(button, payload) {
  const id = selectedTask;
  if (!id || !selectedTaskData || button.disabled) return;
  setButtonBusy(button, true, "正在恢复…");
  try {
    const data = await api(`/v1/tasks/${encodeURIComponent(id)}/resume`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    toast(data.resumed ? "任务已重新入队" : "任务已恢复");
    if (id === selectedTask && activeView() === "tasks") await openTask(id, 2);
    loadDashboard();
  } catch (error) {
    toast(error.message);
  } finally {
    setButtonBusy(button, false);
  }
}

$("#resume-task").addEventListener("click", event => resumeTask(event.currentTarget, {}));

$("#resume-budget").addEventListener("submit", event => {
  event.preventDefault();
  const input = $("#additional-tokens");
  if (!input.reportValidity()) return;
  resumeTask($("button", event.currentTarget), { additional_tokens: input.valueAsNumber });
});

$("#redeliver-comment").addEventListener("click", async () => {
  if (!selectedTask) return;
  const button = $("#redeliver-comment");
  setButtonBusy(button, true, "正在发布…");
  try {
    const data = await api(`/v1/tasks/${encodeURIComponent(selectedTask)}/comment`, {
      method: "POST",
    });
    toast(data.delivered ? "评论已重新发布" : "评论发布失败");
  } catch (error) {
    toast(error.message);
  } finally {
    setButtonBusy(button, false);
  }
});

$("#feedback-category").addEventListener("change", (event) => {
  const missed = event.target.value === "missed_issue";
  $("#feedback-missed-fields").classList.toggle("hidden", !missed);
  $("#feedback-hint").textContent = missed
    ? "补充规则和位置可让候选评测学习更精确的检查点。"
    : "提交后可在本任务和演进实验室查看状态。";
});

$("#feedback-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!selectedTask || !selectedTaskData?.report) return;
  const form = event.currentTarget;
  const button = $('button[type="submit"]', form);
  const values = new FormData(form);
  const category = String(values.get("category"));
  const selectedIndex = values.get("finding_index");
  const findings = selectedTaskData.report.findings || [];
  const finding = selectedIndex === "" ? {} : { ...(findings[Number(selectedIndex)] || {}) };
  if (category === "missed_issue") {
    const ruleId = String(values.get("rule_id") || "").trim();
    const path = String(values.get("path") || "").trim();
    const line = Number(values.get("line"));
    if (ruleId) finding.rule_id = ruleId;
    if (path) finding.path = path;
    if (Number.isInteger(line) && line > 0) finding.line = line;
  }
  const output = $("#feedback-result");
  output.textContent = "正在保存反馈…";
  setButtonBusy(button, true, "正在提交…");
  try {
    const data = await api(`/v1/tasks/${encodeURIComponent(selectedTask)}/feedback`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        category,
        finding: Object.keys(finding).length ? finding : null,
        note: String(values.get("note") || "").trim(),
      }),
    });
    output.textContent = `${feedbackLabels[data.category] || data.category}已记录；可在演进实验室等待候选评测。`;
    form.reset();
    $("#feedback-missed-fields").classList.add("hidden");
    $("#feedback-hint").textContent = "提交后可在本任务和演进实验室查看状态。";
    await Promise.all([loadTaskFeedback(selectedTask), loadDashboard()]);
    toast("反馈已记录");
  } catch (error) {
    output.textContent = `提交失败：${error.message}`;
  } finally {
    setButtonBusy(button, false);
  }
});

$("#reload-skills").addEventListener("click", async () => {
  const button = $("#reload-skills");
  setButtonBusy(button, true, "正在扫描…");
  try {
    await api("/v1/skills/reload", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: "{}",
    });
    await loadSkills();
    toast("Skills 已重新加载");
  } catch (error) {
    toast(error.message);
  } finally {
    setButtonBusy(button, false);
  }
});

$("#evolution-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const button = $('button[type="submit"]', form);
  const values = new FormData(form);
  setButtonBusy(button, true, "正在评测…");
  try {
    const data = await api("/v1/evolution/propose", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ skill_name: values.get("skill_name"), prompt: values.get("prompt") }),
    });
    $("#evolution-result").classList.remove("empty");
    $("#evolution-result").textContent = formatJson(data);
    toast("新旧版本回放评测已完成");
    loadFailures();
  } catch (error) {
    toast(error.message);
  } finally {
    setButtonBusy(button, false);
  }
});

$("#auto-evolve").addEventListener("click", async () => {
  const button = $("#auto-evolve");
  setButtonBusy(button, true, "正在生成…");
  try {
    const data = await api("/v1/evolution/auto", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ skill_name: "llm-review" }),
    });
    $("#evolution-result").classList.remove("empty");
    $("#evolution-result").textContent = formatJson(data);
    toast("反馈候选评测已完成");
    loadFailures();
  } catch (error) {
    toast(error.message);
  } finally {
    setButtonBusy(button, false);
  }
});

let taskFilterTimer = null;
$("#task-state-filter").addEventListener("change", loadTasks);
$("#task-repository-filter").addEventListener("input", () => {
  clearTimeout(taskFilterTimer);
  taskFilterTimer = setTimeout(loadTasks, 250);
});

async function loadAdmin() {
  const [tenants, quota, users, grants, alerts, audit, deadLetters] = await Promise.allSettled([
    api("/v1/tenants"),
    api("/v1/tenant-quota"),
    api("/v1/users"),
    api("/v1/repository-grants"),
    api("/api/alerts"),
    api("/api/audit?limit=20"),
    api("/api/queue/dead-letters?limit=20"),
  ]);
  if (quota.status === "fulfilled") {
    const value = quota.value;
    const limits = value.limits || {};
    const usage = value.usage || {};
    $("#admin-quota").textContent = [
      `审查：${usage.reviews ?? 0} / ${limits.daily_reviews || "不限制"}`,
      `Token：${usage.tokens ?? 0} / ${limits.daily_tokens || "不限制"}`,
      `成本：$${Number(usage.cost_usd || 0).toFixed(4)} / ${limits.daily_cost_usd ? "$" + Number(limits.daily_cost_usd).toFixed(4) : "不限制"}`,
      `日期：${value.day || "-"}`,
    ].join("\n");
  } else {
    $("#admin-quota").textContent = "配额读取失败";
  }
  const tenantsRoot = $("#admin-tenants");
  if (tenants.status === "fulfilled") {
    const values = tenants.value.tenants || [];
    tenantsRoot.innerHTML = values.length ? values.map((item) => `
      <div class="task-row">
        <span class="task-main"><span class="task-glyph">T</span><span class="task-copy">
          <span class="task-name">${escapeHtml(item.tenant_id)}</span>
          <span class="task-meta"><span>${escapeHtml(item.created_at || "隐式租户")}</span></span>
        </span></span>
      </div>`).join("") : '<div class="empty-state"><span>尚无独立租户</span></div>';
  } else {
    tenantsRoot.innerHTML = '<div class="empty-state"><span>需要平台权限才能查看租户</span></div>';
  }
  const usersRoot = $("#admin-users");
  if (users.status === "fulfilled") {
    const values = users.value.users || [];
    usersRoot.innerHTML = values.length ? values.map((item) => `
      <div class="task-row">
        <span class="task-main"><span class="task-glyph">U</span><span class="task-copy">
          <span class="task-name">${escapeHtml(item.username)}</span>
          <span class="task-meta"><span>${escapeHtml(item.role)}</span><span>${item.active ? "启用" : "停用"}</span>${item.platform_admin ? "<span>平台权限</span>" : ""}</span>
        </span></span>
        <button class="btn-text" data-platform-action="toggle" data-username="${escapeAttr(item.username)}" data-platform="${item.platform_admin ? "true" : "false"}">${item.platform_admin ? "撤销平台" : "授予平台"}</button>
        <button class="btn-text" data-user-action="toggle" data-username="${escapeAttr(item.username)}" data-active="${item.active ? "true" : "false"}">${item.active ? "停用" : "启用"}</button>
      </div>`).join("") : '<div class="empty-state"><span>尚无租户用户</span></div>';
  } else {
    usersRoot.innerHTML = '<div class="empty-state"><span>用户列表读取失败</span></div>';
  }

  const grantsRoot = $("#admin-grants");
  if (grants.status === "fulfilled") {
    const values = grants.value.grants || [];
    grantsRoot.innerHTML = values.length ? values.map((item) => `
      <div class="task-row">
        <span class="task-main"><span class="task-glyph">R</span><span class="task-copy">
          <span class="task-name">${escapeHtml(item.repository)}</span>
          <span class="task-meta"><span>${item.auto_fix ? "允许自动修复" : "仅审查"}</span></span>
        </span></span>
        <button class="btn-text" data-grant-revoke="${escapeAttr(item.repository)}">撤销</button>
      </div>`).join("") : '<div class="empty-state"><span>尚未配置仓库授权；当前为单租户开放模式</span></div>';
  } else {
    grantsRoot.innerHTML = '<div class="empty-state"><span>仓库授权读取失败</span></div>';
  }

  const alertsRoot = $("#admin-alerts");
  if (alerts.status === "fulfilled") {
    const values = alerts.value.alerts || [];
    alertsRoot.innerHTML = values.length ? values.map((item) => `
      <div class="task-row">
        <span class="task-main"><span class="task-glyph">!</span><span class="task-copy">
          <span class="task-name">${escapeHtml(item.severity)} · ${escapeHtml(item.alert_key)}</span>
          <span class="task-meta"><span>${escapeHtml(item.message)}</span><span>${escapeHtml(item.status)}</span></span>
        </span></span>
        ${item.status === "open" ? `<button class="btn-text" data-alert-resolve="${escapeAttr(item.id)}">解决</button>` : ""}
      </div>`).join("") : '<div class="empty-state"><span>暂无告警</span></div>';
  } else {
    alertsRoot.innerHTML = '<div class="empty-state"><span>告警读取失败</span></div>';
  }

  $("#admin-audit").textContent = audit.status === "fulfilled"
    ? (audit.value.events || []).map((item) => (
      `${item.created_at || ""} · ${item.actor || ""} · ${item.action || ""} · ${item.resource || ""}`
    )).join("\n") || "暂无审计记录"
    : "审计记录读取失败";

  const dlqRoot = $("#admin-dlq");
  if (deadLetters.status === "fulfilled") {
    const values = deadLetters.value.messages || [];
    dlqRoot.innerHTML = values.length ? values.map((item) => `
      <div class="task-row">
        <span class="task-main"><span class="task-glyph">DLQ</span><span class="task-copy">
          <span class="task-name">${escapeHtml(item.payload?.task_id || item.message_id)}</span>
          <span class="task-meta"><span>${escapeHtml(item.error || "unknown error")}</span></span>
        </span></span>
        <button class="btn-text" data-dlq-replay="${escapeAttr(item.message_id)}">重放</button>
      </div>`).join("") : '<div class="empty-state"><span>死信队列为空</span></div>';
  } else {
    dlqRoot.innerHTML = '<div class="empty-state"><span>死信队列读取失败</span></div>';
  }

  $$("[data-user-action]").forEach((button) => {
    button.addEventListener("click", () => toggleAdminUser(button));
  });
  $$("[data-platform-action]").forEach((button) => {
    button.addEventListener("click", () => togglePlatformAdmin(button));
  });
  $$("[data-grant-revoke]").forEach((button) => {
    button.addEventListener("click", () => revokeAdminGrant(button));
  });
  $$("[data-alert-resolve]").forEach((button) => {
    button.addEventListener("click", () => resolveAdminAlert(button));
  });
  $$("[data-dlq-replay]").forEach((button) => {
    button.addEventListener("click", () => replayAdminDeadLetter(button));
  });
}

async function toggleAdminUser(button) {
  const username = button.dataset.username;
  const active = button.dataset.active !== "true";
  setButtonBusy(button, true, "保存中…");
  try {
    await api(`/v1/users/${encodeURIComponent(username)}/active`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ active }),
    });
    toast(active ? "用户已启用" : "用户已停用");
    loadAdmin();
  } catch (error) {
    toast(error.message);
  } finally {
    setButtonBusy(button, false);
  }
}

async function revokeAdminGrant(button) {
  const repository = button.dataset.grantRevoke;
  setButtonBusy(button, true, "撤销中…");
  try {
    await api(`/v1/repository-grants?repository=${encodeURIComponent(repository)}`, {
      method: "DELETE",
    });
    toast("仓库授权已撤销");
    loadAdmin();
  } catch (error) {
    toast(error.message);
  } finally {
    setButtonBusy(button, false);
  }
}

async function resolveAdminAlert(button) {
  setButtonBusy(button, true, "处理中…");
  try {
    await api(`/api/alerts/${encodeURIComponent(button.dataset.alertResolve)}/resolve`, {
      method: "POST",
    });
    toast("告警已解决");
    loadAdmin();
  } catch (error) {
    toast(error.message);
  } finally {
    setButtonBusy(button, false);
  }
}

async function replayAdminDeadLetter(button) {
  setButtonBusy(button, true, "重放中…");
  try {
    await api("/v1/queue/dead-letters/replay", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ message_id: button.dataset.dlqReplay }),
    });
    toast("死信已重新入队");
    loadAdmin();
  } catch (error) {
    toast(error.message);
  } finally {
    setButtonBusy(button, false);
  }
}

async function togglePlatformAdmin(button) {
  const username = button.dataset.username;
  const active = button.dataset.platform !== "true";
  setButtonBusy(button, true, "保存中…");
  try {
    await api(`/v1/platform/users/${encodeURIComponent(username)}/platform-admin`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ active }),
    });
    toast(active ? "已授予平台权限" : "已撤销平台权限");
    loadAdmin();
  } catch (error) {
    toast(error.message);
  } finally {
    setButtonBusy(button, false);
  }
}

$("#quota-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const button = $('button[type="submit"]', form);
  const values = new FormData(form);
  setButtonBusy(button, true, "保存中…");
  try {
    await api("/v1/tenant-quota", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        daily_reviews: Number(values.get("daily_reviews") || 0),
        daily_tokens: Number(values.get("daily_tokens") || 0),
        daily_cost_usd: Number(values.get("daily_cost_usd") || 0),
      }),
    });
    toast("租户配额已保存");
    loadAdmin();
  } catch (error) {
    toast(error.message);
  } finally {
    setButtonBusy(button, false);
  }
});

$("#tenant-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const button = $('button[type="submit"]', form);
  const values = new FormData(form);
  setButtonBusy(button, true, "创建中…");
  try {
    await api("/v1/tenants", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ tenant_id: values.get("tenant_id") }),
    });
    toast("租户已创建");
    form.reset();
    loadAdmin();
  } catch (error) {
    toast(error.message);
  } finally {
    setButtonBusy(button, false);
  }
});

$("#user-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const button = $('button[type="submit"]', form);
  const values = new FormData(form);
  setButtonBusy(button, true, "创建中…");
  try {
    const data = await api("/v1/users", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        username: values.get("username"),
        password: values.get("password"),
        role: values.get("role"),
      }),
    });
    toast(data.created ? "用户已创建" : "成员关系已更新");
    form.reset();
    loadAdmin();
  } catch (error) {
    toast(error.message);
  } finally {
    setButtonBusy(button, false);
  }
});

$("#grant-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const button = $('button[type="submit"]', form);
  const values = new FormData(form);
  setButtonBusy(button, true, "授权中…");
  try {
    await api("/v1/repository-grants", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        repository: values.get("repository"),
        auto_fix: values.get("auto_fix") === "on",
      }),
    });
    toast("仓库授权已保存");
    form.reset();
    loadAdmin();
  } catch (error) {
    toast(error.message);
  } finally {
    setButtonBusy(button, false);
  }
});

$("#reload-admin").addEventListener("click", loadAdmin);

$("#refresh").addEventListener("click", async () => {  const view = viewFromHash(location.hash.slice(1));
  if (view === "overview") await loadDashboard();
  else if (view === "tasks") {
    if (selectedTask && !selectedTaskData?.report) await openTask(selectedTask);
    else await loadTasks();
  }
  else if (view === "skills") await loadSkills();
  else if (view === "evolution") await loadFailures();
  else if (view === "admin") await loadAdmin();
  else await loadDashboard();
  toast("数据已刷新");
});

$("#login-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const button = $('button[type="submit"]', form);
  const values = new FormData(form);
  setButtonBusy(button, true, "正在登录…");
  try {
    const data = await api("/v1/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        username: values.get("username"),
        password: values.get("password"),
        tenant_id: values.get("tenant_id"),
      }),
    });
    accessToken = data.access_token;
    localStorage.setItem("evoagent_token", accessToken);
    $("#login-overlay").classList.add("hidden");
    $("#logout").classList.remove("hidden");
    $("#login-error").textContent = "";
    await loadDashboard();
  } catch (error) {
    $("#login-error").textContent = error.message;
  } finally {
    setButtonBusy(button, false);
  }
});

$("#logout").addEventListener("click", () => {
  accessToken = "";
  localStorage.removeItem("evoagent_token");
  $("#login-overlay").classList.remove("hidden");
  $("#logout").classList.add("hidden");
});

const diffInput = $('textarea[name="diff"]', $("#review-form"));
const diffStats = $("#diff-stats");
function updateDiffStats() {
  const value = diffInput.value;
  const lines = value ? value.split(/\r?\n/).length : 0;
  diffStats.textContent = `${lines} 行，${value.length} 字符`;
}
diffInput.addEventListener("input", updateDiffStats);
updateDiffStats();

if (accessToken) $("#logout").classList.remove("hidden");
show(viewFromHash(location.hash.slice(1)), false, false);
loadDashboard();
