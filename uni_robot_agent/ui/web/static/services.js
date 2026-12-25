import { $, esc, seconds } from "./common.js";

let services = [];
let systemHealth = null;
let selectedId = "";
let activeTab = "config";
let draftConfig = null;
let dirty = false;
let fieldErrors = {};
let infraState = null;
let infraDraft = null;
let infraDirty = false;
let infraErrors = {};
let servicesStream = null;
let logStream = null;
let logLines = [];
let onToast = () => {};
let onSystemUpdate = () => {};

function serviceStatusLabel(s) {
  return (
    {
      running: "运行中 Running",
      starting: "启动中 Starting",
      stopping: "停止中 Stopping",
      stopped: "已停止 Stopped",
      failed: "异常退出 Failed",
    }[s] || s || "unknown"
  );
}

async function apiJson(url, options = {}) {
  const res = await fetch(url, {
    cache: "no-store",
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  const text = await res.text();
  let data = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    data = { detail: text };
  }
  if (!res.ok) {
    const err = new Error(
      typeof data?.detail === "string"
        ? data.detail
        : data?.detail?.message || `HTTP ${res.status}`,
    );
    err.status = res.status;
    err.errors = Array.isArray(data?.detail?.errors) ? data.detail.errors : [];
    throw err;
  }
  return data;
}

function getSelected() {
  return services.find((s) => s.id === selectedId) || services[0] || null;
}

function syncDraft(svc, force = false) {
  if (!svc) {
    draftConfig = null;
    dirty = false;
    fieldErrors = {};
    return;
  }
  if (force || !dirty || selectedId !== svc.id) {
    draftConfig = structuredClone(svc.config);
    dirty = false;
    fieldErrors = {};
  }
}

export function initServicesController(callbacks = {}) {
  onToast = callbacks.onToast || (() => {});
  onSystemUpdate = callbacks.onSystemUpdate || (() => {});

  $("svc-refresh")?.addEventListener("click", () => refreshServices(true));
  $("svc-cards")?.addEventListener("click", async (event) => {
    const actionBtn = event.target.closest("[data-svc-action]");
    if (actionBtn) {
      event.stopPropagation();
      await runAction(actionBtn.dataset.svcId, actionBtn.dataset.svcAction);
      return;
    }
    const card = event.target.closest("[data-svc-id]");
    if (card) {
      selectService(card.dataset.svcId);
    }
  });
  $("svc-tabs")?.addEventListener("click", (event) => {
    const btn = event.target.closest("[data-svc-tab]");
    if (!btn) return;
    activeTab = btn.dataset.svcTab;
    renderInspector();
    if (activeTab === "logs") openLogStream();
    else closeLogStream();
  });
  $("svc-log-filter")?.addEventListener("input", renderServiceLogs);
  $("svc-log-clear")?.addEventListener("click", () => {
    logLines = [];
    renderServiceLogs();
  });
  $("svc-log-copy")?.addEventListener("click", () => {
    navigator.clipboard?.writeText(logLines.join("\n"));
    onToast("已复制服务日志", "success");
  });
}

export function startServicesWatch() {
  refreshServices(true);
  if (servicesStream) servicesStream.close();
  servicesStream = new EventSource("/api/services/events");
  servicesStream.addEventListener("services", (event) => {
    try {
      const payload = JSON.parse(event.data);
      services = payload.services || [];
      systemHealth = payload.system || systemHealth;
      if (!selectedId && services.length) {
        selectedId = services[0].id;
        syncDraft(services[0], true);
      } else if (!dirty) {
        syncDraft(getSelected(), true);
      }
      onSystemUpdate(systemHealth, services);
      renderServicesView();
    } catch {
      /* ignore malformed SSE frame */
    }
  });
}

export function stopServicesWatch() {
  if (servicesStream) {
    servicesStream.close();
    servicesStream = null;
  }
  closeLogStream();
}

export function onServicesTabActivated() {
  refreshServices(true);
  refreshInfra();
  if (activeTab === "logs") openLogStream();
}

export async function refreshInfra() {
  const panel = $("infra-config-panel");
  if (!panel) return;
  try {
    const data = await apiJson("/api/infra");
    infraState = data;
    if (!infraDirty) {
      infraDraft = structuredClone(data.config);
      infraErrors = {};
    }
    panel.hidden = false;
    renderInfraPanel();
  } catch (err) {
    if (err.status === 404) {
      panel.hidden = true;
    }
  }
}

function renderInfraPanel() {
  const body = $("infra-config-body");
  const badges = $("infra-key-badges");
  if (!body || !infraState) return;
  if (badges) {
    const ks = infraState.env_key_status || {};
    badges.innerHTML = Object.values(ks)
      .map(
        (item) =>
          `<span class="tele-badge ${item.configured ? "ok" : "warn"}">${esc(item.name || "未设")}: ${item.configured ? "已就绪" : "未设置"}</span>`,
      )
      .join("");
  }
  if (!infraDraft) infraDraft = structuredClone(infraState.config);
  const groups = new Map();
  for (const field of infraState.schema || []) {
    if (!groups.has(field.group)) groups.set(field.group, []);
    groups.get(field.group).push(field);
  }
  const formHtml = [...groups.entries()]
    .map(([groupName, fields]) => {
      const items = fields
        .map((field) => {
          const val = infraDraft[field.name];
          const err = infraErrors[field.name];
          let inputHtml = "";
          if (field.type === "boolean") {
            inputHtml = `<label class="toggle-wrap"><input type="checkbox" data-infra-field="${esc(field.name)}" ${val ? "checked" : ""}> <span>${val ? "已启用" : "已禁用"}</span></label>`;
          } else if (field.type === "select") {
            inputHtml = `<select data-infra-field="${esc(field.name)}">${(field.choices || [])
              .map((c) => `<option value="${esc(c)}" ${String(val ?? "") === c ? "selected" : ""}>${esc(c || "（默认）")}</option>`)
              .join("")}</select>`;
          } else if (field.type === "number") {
            inputHtml = `<input type="number" data-infra-field="${esc(field.name)}" value="${esc(val ?? "")}" ${field.min != null ? `min="${field.min}"` : ""} ${field.max != null ? `max="${field.max}"` : ""} ${field.step != null ? `step="${field.step}"` : ""}>`;
          } else {
            inputHtml = `<input type="text" data-infra-field="${esc(field.name)}" value="${esc(val ?? "")}">`;
          }
          return `<div class="cfg-field ${err ? "has-error" : ""}">
            <label>${esc(field.label)}${field.required ? ' <span class="req">*</span>' : ""}</label>
            ${inputHtml}
            ${field.description ? `<small>${esc(field.description)}</small>` : ""}
            ${err ? `<div class="field-err">${esc(err)}</div>` : ""}
          </div>`;
        })
        .join("");
      return `<fieldset class="cfg-group"><legend>${esc(groupName)}</legend><div class="cfg-grid">${items}</div></fieldset>`;
    })
    .join("");
  body.innerHTML = `
    <form id="infra-config-form" novalidate>
      ${formHtml}
      <div class="cfg-toolbar">
        <span class="subtle" id="infra-dirty-label">${infraDirty ? "● 有未保存修改" : "✓ 与已保存配置一致（仅保存环境变量名，不保存密钥明文）"}</span>
        <div class="cfg-btns">
          <button type="button" id="infra-reset-cfg">恢复默认 L1 参数</button>
          <button type="button" id="infra-discard-cfg" ${!infraDirty ? "disabled" : ""}>放弃修改</button>
          <button type="submit" class="btn-primary">保存全局配置</button>
        </div>
      </div>
    </form>
  `;
  $("infra-discard-cfg")?.addEventListener("click", () => {
    infraDraft = structuredClone(infraState.config);
    infraDirty = false;
    infraErrors = {};
    renderInfraPanel();
  });
  $("infra-reset-cfg")?.addEventListener("click", async () => {
    try {
      infraState = await apiJson("/api/infra/reset", { method: "POST" });
      infraDraft = structuredClone(infraState.config);
      infraDirty = false;
      infraErrors = {};
      onToast("已恢复 L1 全局默认配置", "success");
      renderInfraPanel();
    } catch (err) {
      onToast(`重置 L1 配置失败：${err.message}`, "error");
    }
  });
  $("infra-config-form")?.addEventListener("input", (event) => {
    const target = event.target;
    const name = target.dataset.infraField;
    if (!name) return;
    const schemaItem = (infraState.schema || []).find((f) => f.name === name);
    if (!schemaItem) return;
    if (schemaItem.type === "boolean") {
      infraDraft[name] = target.checked;
      const span = target.parentElement?.querySelector("span");
      if (span) span.textContent = target.checked ? "已启用" : "已禁用";
    } else if (schemaItem.type === "number") {
      infraDraft[name] = target.value === "" ? null : Number(target.value);
    } else {
      infraDraft[name] = target.value;
    }
    infraDirty = true;
    delete infraErrors[name];
    target.closest(".cfg-field")?.classList.remove("has-error");
    target.closest(".cfg-field")?.querySelector(".field-err")?.remove();
    if ($("infra-dirty-label")) $("infra-dirty-label").textContent = "● 有未保存修改";
    if ($("infra-discard-cfg")) $("infra-discard-cfg").disabled = false;
  });
  $("infra-config-form")?.addEventListener("submit", async (event) => {
    event.preventDefault();
    try {
      infraState = await apiJson("/api/infra", {
        method: "PUT",
        body: JSON.stringify({ config: infraDraft }),
      });
      infraDraft = structuredClone(infraState.config);
      infraDirty = false;
      infraErrors = {};
      onToast("L1 全局共性配置已保存并持久化", "success");
      renderInfraPanel();
    } catch (err) {
      infraErrors = {};
      for (const item of err.errors || []) infraErrors[item.field] = item.message;
      onToast(`L1 配置校验失败：${err.message}`, "error");
      renderInfraPanel();
    }
  });
}

export function onServicesTabDeactivated() {
  closeLogStream();
}

export async function refreshServices(probe = false) {
  try {
    const [svcRes, sysRes] = await Promise.all([
      apiJson(`/api/services?probe=${probe ? "true" : "false"}`),
      apiJson("/api/system/health"),
    ]);
    services = svcRes.services || [];
    systemHealth = sysRes;
    if (!selectedId && services.length) {
      selectedId = services[0].id;
      syncDraft(services[0], true);
    } else if (!dirty) {
      syncDraft(getSelected(), true);
    }
    onSystemUpdate(systemHealth, services);
    renderServicesView();
  } catch (err) {
    onToast(`刷新服务状态失败：${err.message}`, "error");
  }
}

function selectService(id) {
  if (id === selectedId) return;
  selectedId = id;
  const svc = getSelected();
  syncDraft(svc, true);
  renderServicesView();
  if (activeTab === "logs") openLogStream();
}

async function runAction(id, action) {
  const actionLabel = { start: "启动", stop: "停止", restart: "重启" }[action] || action;
  try {
    onToast(`正在${actionLabel} ${id}…`, "info");
    const updated = await apiJson(`/api/services/${encodeURIComponent(id)}/${action}`, { method: "POST" });
    services = services.map((item) => (item.id === updated.id ? updated : item));
    if (selectedId === updated.id && !dirty) syncDraft(updated, true);
    onToast(`${updated.title} ${actionLabel}操作完成（状态：${updated.status}）`, updated.status === "failed" ? "error" : "success");
    await refreshServices(true);
    if (activeTab === "logs" && selectedId === id) openLogStream();
  } catch (err) {
    onToast(`${actionLabel}失败：${err.message}`, "error");
  }
}

function openLogStream() {
  closeLogStream();
  const svc = getSelected();
  if (!svc) return;
  apiJson(`/api/services/${encodeURIComponent(svc.id)}/logs?tail=300`)
    .then((data) => {
      logLines = data.lines || [];
      renderServiceLogs();
    })
    .catch(() => {});
  logStream = new EventSource(`/api/services/${encodeURIComponent(svc.id)}/logs/stream?tail=300`);
  logStream.addEventListener("logs", (event) => {
    try {
      const data = JSON.parse(event.data);
      if (data.service_id === selectedId) {
        logLines = data.lines || [];
        renderServiceLogs();
      }
    } catch {
      /* ignore */
    }
  });
}

function closeLogStream() {
  if (logStream) {
    logStream.close();
    logStream = null;
  }
}

function renderServiceLogs() {
  const node = $("svc-log-output");
  if (!node) return;
  const query = ($("svc-log-filter")?.value || "").trim().toLowerCase();
  const shown = query ? logLines.filter((line) => line.toLowerCase().includes(query)) : logLines;
  const nearBottom = node.scrollHeight - node.scrollTop - node.clientHeight < 60;
  node.textContent = shown.length ? shown.join("\n") : "（暂无日志输出）";
  if ($("svc-log-autoscroll")?.checked && nearBottom) {
    node.scrollTop = node.scrollHeight;
  }
}

function renderFleetSummary() {
  const node = $("svc-summary");
  if (!node) return;
  const total = services.length;
  const running = services.filter((s) => s.status === "running").length;
  const healthy = services.filter((s) => s.health?.healthy).length;
  const restartNeed = services.filter((s) => s.restart_required).length;
  const failed = services.filter((s) => s.status === "failed").length;
  node.innerHTML = [
    ["托管服务总数", total, ""],
    ["运行中", running, running > 0 ? "ok" : ""],
    ["健康就绪", healthy, healthy > 0 ? "ok" : ""],
    ["配置待重启", restartNeed, restartNeed > 0 ? "warn" : ""],
    ["异常退出", failed, failed > 0 ? "danger" : ""],
  ]
    .map(
      ([label, value, cls]) => `<div class="metric ${cls}">
        <div class="metric-label">${esc(label)}</div>
        <div class="metric-value">${esc(value)}</div>
      </div>`,
    )
    .join("");
}

function renderCards() {
  const node = $("svc-cards");
  if (!node) return;
  node.innerHTML = services
    .map((s) => {
      const selected = s.id === selectedId;
      const healthText = s.health?.healthy
        ? `健康 (${s.health.latency_ms ?? "—"} ms)`
        : s.status === "running"
          ? `未就绪 (${esc(s.health?.error || "checking")})`
          : "离线";
      const running = s.status === "running" || s.status === "starting";
      return `<article class="svc-card ${selected ? "selected" : ""} ${esc(s.status)}" data-svc-id="${esc(s.id)}">
        <div class="svc-card-head">
          <div>
            <div class="svc-cat">${esc(s.layer === "shared_service" ? "L2 共享推理服务" : "L2 机器人环境服务")} · ${esc(s.category)}</div>
            <h3>${esc(s.title)}</h3>
          </div>
          <span class="status ${esc(s.status)}">${esc(serviceStatusLabel(s.status))}</span>
        </div>
        <p class="svc-desc">${esc(s.description)}</p>
        <div class="svc-meta-grid">
          <span><b>PID</b> ${s.pid ?? "—"}</span>
          <span><b>端口</b> ${esc(s.host)}:${s.port}</span>
          <span><b>健康</b> ${healthText}</span>
          <span><b>运行时长</b> ${s.uptime_s != null ? seconds(s.uptime_s) : "—"}</span>
        </div>
        ${s.restart_required ? '<div class="svc-pill-warn">⚠ 配置已变更，重启后生效</div>' : ""}
        ${s.last_error ? `<div class="svc-err">${esc(s.last_error)}</div>` : ""}
        <div class="svc-actions">
          <button data-svc-action="start" data-svc-id="${esc(s.id)}" ${running ? "disabled" : ""} class="btn-primary">启动</button>
          <button data-svc-action="stop" data-svc-id="${esc(s.id)}" ${!running ? "disabled" : ""}>停止</button>
          <button data-svc-action="restart" data-svc-id="${esc(s.id)}" class="btn-warn">重启</button>
        </div>
      </article>`;
    })
    .join("");
}

function renderInspector() {
  const svc = getSelected();
  const body = $("svc-inspector-body");
  if (!svc || !body) return;
  $("svc-selected-title").textContent = svc.title;
  $("svc-selected-sub").textContent = `${svc.id} · 配置版本 v${svc.config_version}${svc.running_config_version != null ? ` · 运行版本 v${svc.running_config_version}` : ""}`;

  [...($("svc-tabs")?.querySelectorAll("[data-svc-tab]") || [])].forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.svcTab === activeTab);
  });

  $("svc-pane-config").hidden = activeTab !== "config";
  $("svc-pane-logs").hidden = activeTab !== "logs";
  $("svc-pane-health").hidden = activeTab !== "health";

  if (activeTab === "config") {
    renderConfigForm(svc);
  } else if (activeTab === "logs") {
    renderServiceLogs();
  } else {
    renderHealthPane(svc);
  }
}

function renderConfigForm(svc) {
  const container = $("svc-pane-config");
  if (!container) return;
  if (!draftConfig) draftConfig = structuredClone(svc.config);
  const groups = new Map();
  for (const field of svc.schema || []) {
    if (!groups.has(field.group)) groups.set(field.group, []);
    groups.get(field.group).push(field);
  }
  const banner = svc.restart_required
    ? `<div class="notice warn svc-restart-banner">
        <span>配置已保存（v${svc.config_version}），当前运行实例仍在使用 v${svc.running_config_version}。请重启服务使新配置生效。</span>
        <button id="svc-banner-restart" class="btn-warn">立即重启</button>
      </div>`
    : "";

  const formHtml = [...groups.entries()]
    .map(([groupName, fields]) => {
      const items = fields
        .map((field) => {
          const val = draftConfig[field.name];
          const err = fieldErrors[field.name];
          let inputHtml = "";
          if (field.type === "boolean") {
            inputHtml = `<label class="toggle-wrap"><input type="checkbox" data-field="${esc(field.name)}" ${val ? "checked" : ""}> <span>${val ? "已启用" : "已禁用"}</span></label>`;
          } else if (field.type === "select") {
            inputHtml = `<select data-field="${esc(field.name)}">${(field.choices || [])
              .map((c) => `<option value="${esc(c)}" ${String(val) === c ? "selected" : ""}>${esc(c)}</option>`)
              .join("")}</select>`;
          } else if (field.type === "number") {
            inputHtml = `<input type="number" data-field="${esc(field.name)}" value="${esc(val ?? "")}" ${field.min != null ? `min="${field.min}"` : ""} ${field.max != null ? `max="${field.max}"` : ""} ${field.step != null ? `step="${field.step}"` : ""} ${field.required ? "required" : ""}>`;
          } else {
            inputHtml = `<input type="text" data-field="${esc(field.name)}" value="${esc(val ?? "")}" ${field.required ? "required" : ""}>`;
          }
          return `<div class="cfg-field ${err ? "has-error" : ""}">
            <label>${esc(field.label)}${field.required ? ' <span class="req">*</span>' : ""}</label>
            ${inputHtml}
            ${field.description ? `<small>${esc(field.description)}</small>` : ""}
            ${err ? `<div class="field-err">${esc(err)}</div>` : ""}
          </div>`;
        })
        .join("");
      return `<fieldset class="cfg-group"><legend>${esc(groupName)}</legend><div class="cfg-grid">${items}</div></fieldset>`;
    })
    .join("");

  container.innerHTML = `
    ${banner}
    <form id="svc-config-form" novalidate>
      ${formHtml}
      <div class="cfg-toolbar">
        <span class="subtle">${dirty ? "● 有未保存修改" : "✓ 与已保存配置一致"}</span>
        <div class="cfg-btns">
          <button type="button" id="svc-reset-cfg">恢复默认参数</button>
          <button type="button" id="svc-discard-cfg" ${!dirty ? "disabled" : ""}>放弃修改</button>
          <button type="submit" class="btn-primary">保存配置</button>
        </div>
      </div>
    </form>
  `;

  $("svc-banner-restart")?.addEventListener("click", () => runAction(svc.id, "restart"));
  $("svc-discard-cfg")?.addEventListener("click", () => {
    syncDraft(svc, true);
    renderConfigForm(svc);
  });
  $("svc-reset-cfg")?.addEventListener("click", async () => {
    try {
      const updated = await apiJson(`/api/services/${encodeURIComponent(svc.id)}/config/reset`, { method: "POST" });
      services = services.map((s) => (s.id === updated.id ? updated : s));
      syncDraft(updated, true);
      onToast(
        updated.restart_required ? "已恢复默认配置，请重启服务生效" : "已恢复默认配置",
        "success",
      );
      renderServicesView();
    } catch (err) {
      onToast(`重置失败：${err.message}`, "error");
    }
  });
  $("svc-config-form")?.addEventListener("input", (event) => {
    const target = event.target;
    const name = target.dataset.field;
    if (!name) return;
    const schemaItem = (svc.schema || []).find((f) => f.name === name);
    if (!schemaItem) return;
    if (schemaItem.type === "boolean") {
      draftConfig[name] = target.checked;
      const span = target.parentElement?.querySelector("span");
      if (span) span.textContent = target.checked ? "已启用" : "已禁用";
    } else if (schemaItem.type === "number") {
      draftConfig[name] = target.value === "" ? "" : Number(target.value);
    } else {
      draftConfig[name] = target.value;
    }
    dirty = true;
    delete fieldErrors[name];
    target.closest(".cfg-field")?.classList.remove("has-error");
    const errDiv = target.closest(".cfg-field")?.querySelector(".field-err");
    if (errDiv) errDiv.remove();
    const discardBtn = $("svc-discard-cfg");
    if (discardBtn) discardBtn.disabled = false;
  });
  $("svc-config-form")?.addEventListener("submit", async (event) => {
    event.preventDefault();
    try {
      const updated = await apiJson(`/api/services/${encodeURIComponent(svc.id)}/config`, {
        method: "PUT",
        body: JSON.stringify({ config: draftConfig }),
      });
      services = services.map((s) => (s.id === updated.id ? updated : s));
      syncDraft(updated, true);
      onToast(
        updated.restart_required
          ? "配置已保存！检测到服务正在运行，请点击重启生效"
          : "配置已保存并持久化",
        "success",
      );
      renderServicesView();
    } catch (err) {
      fieldErrors = {};
      for (const item of err.errors || []) {
        fieldErrors[item.field] = item.message;
      }
      onToast(`配置校验失败：${err.message}`, "error");
      renderConfigForm(svc);
    }
  });
}

function renderHealthPane(svc) {
  const container = $("svc-pane-health");
  if (!container) return;
  const infoText = svc.health?.info ? JSON.stringify(svc.health.info, null, 2) : "（暂无健康探针响应）";
  const lanUrl = svc.host === "0.0.0.0" ? `http://${location.hostname}:${svc.port}` : svc.endpoint_url;
  container.innerHTML = `
    <div class="health-grid">
      <div class="tele-card">
        <div class="tele-card-title">访问端点与日志</div>
        <div class="tele-kv"><span>局域网地址</span><code>${esc(lanUrl)}</code></div>
        <div class="tele-kv"><span>健康探针</span><code>${esc(svc.health?.probe_url || "—")}</code></div>
        <div class="tele-kv"><span>响应耗时</span><code>${svc.health?.latency_ms != null ? `${svc.health.latency_ms} ms` : "—"}</code></div>
        <div class="tele-kv"><span>日志文件</span><code>${esc(svc.log_path)}</code></div>
        <div class="cfg-btns" style="margin-top:10px;">
          <button type="button" id="svc-copy-url">复制端点 URL</button>
          <button type="button" id="svc-copy-cmd">复制启动命令</button>
        </div>
      </div>
      <div class="tele-card">
        <div class="tele-card-title">启动命令预览</div>
        <pre class="cmd-pre">${esc(svc.command_preview)}</pre>
      </div>
    </div>
    <div class="tele-card" style="margin-top:14px;">
      <div class="tele-card-title">最新 /info 健康响应</div>
      <pre class="cmd-pre">${esc(infoText)}</pre>
    </div>
  `;
  $("svc-copy-url")?.addEventListener("click", () => {
    navigator.clipboard?.writeText(lanUrl);
    onToast("已复制端点 URL", "success");
  });
  $("svc-copy-cmd")?.addEventListener("click", () => {
    navigator.clipboard?.writeText(svc.command_preview);
    onToast("已复制启动命令", "success");
  });
}

export function renderServicesView() {
  renderFleetSummary();
  renderCards();
  renderInspector();
}
