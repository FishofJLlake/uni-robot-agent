import { $, esc, clock, elapsed, statusHTML, statusLabel, live } from "./common.js";

let catalog = { integrations: [], robot_targets: [], shared_services: {}, agent_backends: [] };
let scenarioSchema = [];
let scenarios = [];
let summary = {};
let activeScenarioId = "";
let activeSubTab = "config";
let activeScenarioDetail = null;
let draftConfig = null;
let dirty = false;
let fieldErrors = {};
let onToast = () => {};
let onNavigate = () => {};
let onSelectScenarioRun = () => {};
let onRunsChanged = () => {};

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
    const detail = data?.detail;
    const msg =
      typeof detail === "string"
        ? detail
        : detail?.message || `HTTP ${res.status}`;
    const err = new Error(msg);
    err.status = res.status;
    err.detail = detail;
    err.errors = Array.isArray(detail?.errors) ? detail.errors : [];
    throw err;
  }
  return data;
}

function parseTargets(raw) {
  return String(raw || "")
    .split(/[,，\n]/)
    .map((s) => s.trim())
    .filter(Boolean);
}

function profilesForIntegration(name) {
  const found = (catalog.integrations || []).find((item) => item.name === name);
  return found?.tool_profiles || ["direct"];
}

function preflightSummaryStatus(preflight = []) {
  if (preflight.some((p) => p.status === "error")) return "error";
  if (preflight.some((p) => p.status === "warn")) return "warn";
  return "ok";
}

function preflightLabel(status) {
  return { ok: "就绪", warn: "待检查", error: "有错误" }[status] || status;
}

export function initScenariosController(callbacks = {}) {
  onToast = callbacks.onToast || (() => {});
  onNavigate = callbacks.onNavigate || (() => {});
  onSelectScenarioRun = callbacks.onSelectScenarioRun || (() => {});
  onRunsChanged = callbacks.onRunsChanged || (() => {});

  $("sc-refresh")?.addEventListener("click", () => refreshScenarios());
  $("sc-search")?.addEventListener("input", renderScenarioCards);
  $("sc-integration-filter")?.addEventListener("change", renderScenarioCards);

  $("sc-new-toggle")?.addEventListener("click", () => {
    const panel = $("scenario-create-panel");
    panel.hidden = !panel.hidden;
    if (!panel.hidden) {
      populateCreateForm();
      $("sc-new-id")?.focus();
    }
  });
  $("sc-new-cancel")?.addEventListener("click", () => {
    $("scenario-create-panel").hidden = true;
    $("sc-create-error").textContent = "";
  });
  $("sc-new-integration")?.addEventListener("change", () => {
    syncCreateProfileChoices();
  });
  $("sc-create-form")?.addEventListener("submit", handleCreateScenario);

  $("scenario-cards")?.addEventListener("click", (event) => {
    const btn = event.target.closest("[data-sc-open]");
    if (btn) {
      event.stopPropagation();
      onNavigate(`#scenario/${encodeURIComponent(btn.dataset.scId)}/${btn.dataset.scOpen}`);
      return;
    }
    const card = event.target.closest("[data-sc-card-id]");
    if (card) {
      onNavigate(`#scenario/${encodeURIComponent(card.dataset.scCardId)}/config`);
    }
  });

  $("sc-back")?.addEventListener("click", () => onNavigate("#scenarios"));
  $("sc-wb-tabs")?.addEventListener("click", (event) => {
    const btn = event.target.closest("[data-sc-tab]");
    if (!btn || !activeScenarioId) return;
    onNavigate(`#scenario/${encodeURIComponent(activeScenarioId)}/${btn.dataset.scTab}`);
  });

  $("sc-validate-btn")?.addEventListener("click", () => runLaunch(true));
  $("sc-launch-btn")?.addEventListener("click", () => runLaunch(false));
  $("sc-duplicate-btn")?.addEventListener("click", handleDuplicateScenario);
  $("sc-delete-btn")?.addEventListener("click", handleDeleteScenario);
  $("sc-copy-cli")?.addEventListener("click", () => {
    const text = $("sc-cli-preview")?.textContent || "";
    if (text && text !== "—") {
      navigator.clipboard?.writeText(text);
      onToast("已复制等效 CLI 命令", "success");
    }
  });

  $("sc-monitor-refresh")?.addEventListener("click", async () => {
    if (activeScenarioId) await loadScenarioDetail(activeScenarioId, true);
  });
  $("sc-monitor-new-run")?.addEventListener("click", () => {
    if (activeScenarioId) onNavigate(`#scenario/${encodeURIComponent(activeScenarioId)}/config`);
  });
  $("sc-runs-list")?.addEventListener("click", (event) => {
    const row = event.target.closest("[data-sc-run-id]");
    if (!row || !activeScenarioId) return;
    onNavigate(`#scenario/${encodeURIComponent(activeScenarioId)}/monitor/${row.dataset.scRunId}`);
  });
}

function populateCreateForm() {
  const sel = $("sc-new-integration");
  if (!sel) return;
  const list = catalog.integrations || [];
  sel.innerHTML = list
    .map((item) => `<option value="${esc(item.name)}">${esc(item.name)}</option>`)
    .join("");
  if (list.some((item) => item.name === "wheeled_folding_dual_arm")) {
    sel.value = "wheeled_folding_dual_arm";
  }
  syncCreateProfileChoices();
}

function syncCreateProfileChoices() {
  const intName = $("sc-new-integration")?.value || "wheeled_folding_dual_arm";
  const profiles = profilesForIntegration(intName);
  const sel = $("sc-new-profile");
  if (!sel) return;
  sel.innerHTML = profiles
    .map((p) => `<option value="${esc(p)}">${esc(p)}</option>`)
    .join("");
}

async function handleCreateScenario(event) {
  event.preventDefault();
  $("sc-create-error").textContent = "";
  const id = ($("sc-new-id")?.value || "").trim();
  const name = ($("sc-new-name")?.value || "").trim();
  const integration = $("sc-new-integration")?.value || "wheeled_folding_dual_arm";
  const tool_profile = $("sc-new-profile")?.value || "direct";
  const description = ($("sc-new-desc")?.value || "").trim();
  const matchedTarget = (catalog.robot_targets || []).find((t) => t.integration === integration);
  try {
    const created = await apiJson("/api/scenarios", {
      method: "POST",
      body: JSON.stringify({
        config: {
          id,
          name,
          integration,
          tool_profile,
          description,
          env_service_id: matchedTarget?.service_id || "",
          robot_id: matchedTarget?.robot_id || "",
        },
      }),
    });
    $("scenario-create-panel").hidden = true;
    $("sc-create-form").reset();
    onToast(`已创建场景「${created.config.name}」`, "success");
    await refreshScenarios();
    onNavigate(`#scenario/${encodeURIComponent(created.config.id)}/config`);
  } catch (err) {
    $("sc-create-error").textContent = err.errors?.length
      ? err.errors.map((e) => `${e.field}: ${e.message}`).join("; ")
      : err.message;
    onToast(`创建场景失败：${err.message}`, "error");
  }
}

export async function refreshCatalogAndSchema() {
  try {
    const [catRes, schemaRes] = await Promise.all([
      apiJson("/api/catalog"),
      apiJson("/api/scenarios/schema"),
    ]);
    catalog = catRes || catalog;
    scenarioSchema = schemaRes?.schema || [];
    const filter = $("sc-integration-filter");
    if (filter) {
      const prev = filter.value;
      filter.innerHTML =
        '<option value="all">全部机器人集成</option>' +
        (catalog.integrations || [])
          .map((item) => `<option value="${esc(item.name)}">${esc(item.name)}</option>`)
          .join("");
      if ([...filter.options].some((o) => o.value === prev)) filter.value = prev;
    }
  } catch {
    /* ignore background catalog fetch failure */
  }
}

export async function refreshScenarios() {
  try {
    await refreshCatalogAndSchema();
    const res = await apiJson("/api/scenarios");
    scenarios = res.scenarios || [];
    summary = res.summary || {};
    renderSummary();
    renderScenarioCards();
    return scenarios;
  } catch (err) {
    onToast(`加载场景列表失败：${err.message}`, "error");
    return [];
  }
}

export function getLoadedScenarios() {
  return scenarios;
}

function renderSummary() {
  const node = $("sc-summary");
  if (!node) return;
  const active = summary.active_runs ?? 0;
  const leased = summary.leased_robots ?? 0;
  node.innerHTML = [
    ["任务场景总数", summary.total_scenarios ?? scenarios.length, ""],
    ["并发运行中", active, active > 0 ? "ok" : ""],
    ["已占用机器人", leased, leased > 0 ? "warn" : ""],
    ["历史总运行", summary.total_runs ?? 0, ""],
  ]
    .map(
      ([label, value, cls]) => `<div class="metric ${cls}">
        <div class="metric-label">${esc(label)}</div>
        <div class="metric-value">${esc(value)}</div>
      </div>`,
    )
    .join("");
}

function renderScenarioCards() {
  const node = $("scenario-cards");
  if (!node) return;
  const query = ($("sc-search")?.value || "").trim().toLowerCase();
  const intFilter = $("sc-integration-filter")?.value || "all";
  const shown = scenarios.filter((item) => {
    const cfg = item.config;
    if (intFilter !== "all" && cfg.integration !== intFilter) return false;
    if (!query) return true;
    const hay = [
      cfg.id,
      cfg.name,
      cfg.description,
      cfg.integration,
      cfg.tool_profile,
      ...(cfg.tags || []),
      ...(cfg.detection_targets || []),
    ]
      .join(" ")
      .toLowerCase();
    return hay.includes(query);
  });
  if (!shown.length) {
    node.innerHTML = `<div class="empty empty-wide">
      <span class="empty-glyph">◫</span>
      <strong>暂无匹配的任务场景</strong>
      <span>点击右上角“+ 新建任务场景”即可创建专属的参数配置与监控视图。</span>
    </div>`;
    return;
  }
  node.innerHTML = shown
    .map((item) => {
      const cfg = item.config;
      const stats = item.stats || {};
      const pfStatus = preflightSummaryStatus(item.preflight);
      const targets = (cfg.detection_targets || []).slice(0, 4);
      const busyHtml = item.busy
        ? `<div class="svc-pill-warn">● 机器人占用中：${esc(item.busy.active_run_id || item.busy.run_id)}</div>`
        : "";
      return `<article class="svc-card sc-card ${stats.active_runs > 0 ? "running" : ""}" data-sc-card-id="${esc(cfg.id)}">
        <div class="svc-card-head">
          <div>
            <div class="svc-cat">${esc(cfg.integration)} · ${esc(cfg.tool_profile)}</div>
            <h3>${esc(cfg.name)}</h3>
          </div>
          <span class="tele-badge ${pfStatus}">${esc(preflightLabel(pfStatus))}</span>
        </div>
        <p class="svc-desc">${esc(cfg.description || "无场景描述")}</p>
        ${
          targets.length
            ? `<div class="sc-tag-row">${targets.map((t) => `<span class="sc-tag">◎ ${esc(t)}</span>`).join("")}</div>`
            : ""
        }
        <div class="svc-meta-grid">
          <span><b>运行总计</b> ${stats.total_runs ?? 0}</span>
          <span><b>活跃中</b> ${stats.active_runs ?? 0}</span>
          <span><b>成功次数</b> ${stats.success_count ?? 0}</span>
          <span><b>端点</b> ${esc(item.env_url || "未解析")}</span>
        </div>
        ${busyHtml}
        <div class="svc-actions">
          <button type="button" class="btn-primary" data-sc-id="${esc(cfg.id)}" data-sc-open="config">参数配置与启动</button>
          <button type="button" data-sc-id="${esc(cfg.id)}" data-sc-open="monitor">场景监控 (${stats.total_runs ?? 0})</button>
        </div>
      </article>`;
    })
    .join("");
}

export async function showScenarioList() {
  activeScenarioId = "";
  activeScenarioDetail = null;
  $("scenarios-list-pane").hidden = false;
  $("scenario-workbench").hidden = true;
  await refreshScenarios();
}

export async function showScenarioWorkbench(scenarioId, tab = "config", runId = null) {
  activeScenarioId = scenarioId;
  activeSubTab = tab === "monitor" ? "monitor" : "config";
  $("scenarios-list-pane").hidden = true;
  $("scenario-workbench").hidden = false;

  [...($("sc-wb-tabs")?.querySelectorAll("[data-sc-tab]") || [])].forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.scTab === activeSubTab);
  });
  $("sc-pane-config").hidden = activeSubTab !== "config";
  $("sc-pane-monitor-header").hidden = activeSubTab !== "monitor";

  await refreshCatalogAndSchema();
  const detail = await loadScenarioDetail(scenarioId, false);
  if (!detail) return null;

  if (activeSubTab === "monitor") {
    const runs = detail.runs || [];
    const chosen =
      (runId && runs.some((r) => r.id === runId) ? runId : null) ||
      runs.find((r) => r.managed_active || live(r))?.id ||
      runs[0]?.id ||
      null;
    renderScenarioRunsStrip(runs, chosen);
    onSelectScenarioRun(chosen);
    return { detail, chosenRunId: chosen };
  }
  onSelectScenarioRun(null);
  return { detail, chosenRunId: null };
}

export async function loadScenarioDetail(scenarioId, preserveDraft = true) {
  try {
    const detail = await apiJson(`/api/scenarios/${encodeURIComponent(scenarioId)}`);
    activeScenarioDetail = detail;
    if (!preserveDraft || !dirty) {
      draftConfig = structuredClone(detail.config);
      dirty = false;
      fieldErrors = {};
    }
    renderWorkbenchHeader(detail);
    renderLaunchCard(detail);
    renderScenarioConfigForm(detail);
    renderPreview(detail);
    if (activeSubTab === "monitor") {
      renderScenarioRunsStrip(detail.runs || [], null);
    }
    return detail;
  } catch (err) {
    onToast(`加载场景「${scenarioId}」失败：${err.message}`, "error");
    return null;
  }
}

function renderWorkbenchHeader(detail) {
  const cfg = detail.config;
  $("sc-wb-eyebrow").textContent = `SCENARIO / ${cfg.id}`;
  $("sc-wb-title").textContent = cfg.name;
  $("sc-wb-desc").textContent = cfg.description || "无场景描述";
  const pfStatus = preflightSummaryStatus(detail.preflight);
  const badges = [
    ["info", `${cfg.integration}`],
    ["info", `profile: ${cfg.tool_profile}`],
    [cfg.use_sam3 ? "ok" : "neutral", cfg.use_sam3 ? "SAM3 启用" : "无 SAM3"],
    [cfg.use_actor ? "ok" : "neutral", cfg.use_actor ? "Actor 启用" : "Direct 模式"],
    [pfStatus, `依赖${preflightLabel(pfStatus)}`],
  ];
  if (detail.stats?.active_runs > 0) {
    badges.push(["ok", `${detail.stats.active_runs} 个运行中`]);
  }
  $("sc-wb-badges").innerHTML = badges
    .map(([cls, text]) => `<span class="tele-badge ${cls}">${esc(text)}</span>`)
    .join("");
  $("sc-cfg-version").textContent = `v${cfg.config_version} · ${detail.env_url || "未绑定端点"}`;
}

function renderPreflight(preflight = []) {
  const node = $("sc-preflight-list");
  if (!node) return;
  if (!preflight.length) {
    node.innerHTML = '<div class="subtle">点击“校验配置”检查依赖。</div>';
    return;
  }
  node.innerHTML = preflight
    .map(
      (item) => `<div class="preflight-item ${esc(item.status)}">
        <div class="pf-head">
          <span class="pf-dot"></span>
          <strong>${esc(item.label)}</strong>
          <span class="pf-status">${esc(preflightLabel(item.status))}</span>
        </div>
        <div class="pf-msg">${esc(item.message)}</div>
        ${
          item.service_id && item.status !== "ok"
            ? `<a href="#services" class="pf-link">前往服务管理启动 ${esc(item.service_id)} →</a>`
            : ""
        }
      </div>`,
    )
    .join("");
}

function renderLaunchCard(detail) {
  const cfg = detail.config;
  const instEl = $("sc-launch-instruction");
  if (instEl && instEl.dataset.scenarioId !== cfg.id) {
    instEl.value = cfg.default_instruction || "";
    instEl.dataset.scenarioId = cfg.id;
    $("sc-launch-targets").value = (cfg.detection_targets || []).join(", ");
    $("sc-launch-min-score").value = "";
    $("sc-launch-constraints").value = cfg.scene_constraints || "";
    $("sc-launch-label").value = "";
    $("sc-launch-env-url").value = "";
    $("sc-launch-max-turns").value = "";
    $("sc-launch-timeout").value = "";
  }
  renderPreflight(detail.preflight);
  const busyEl = $("sc-busy-banner");
  if (detail.busy) {
    busyEl.hidden = false;
    const rid = detail.busy.run_id;
    busyEl.innerHTML = `当前目标机器人端点 <code>${esc(detail.busy.env_url)}</code> 正在被运行 <code>${esc(rid)}</code>（场景：${esc(detail.busy.scenario_id)}）占用。如需并发运行，请在上方填写另一台机器人的 URL，或先 <a href="#scenario/${encodeURIComponent(detail.busy.scenario_id)}/monitor/${esc(rid)}" class="pf-link">前往监控停止该任务 →</a>`;
  } else {
    busyEl.hidden = true;
  }
}

function collectLaunchPayload(dryRun) {
  const targetsRaw = ($("sc-launch-targets")?.value || "").trim();
  const minScoreRaw = ($("sc-launch-min-score")?.value || "").trim();
  const maxTurnsRaw = ($("sc-launch-max-turns")?.value || "").trim();
  const timeoutRaw = ($("sc-launch-timeout")?.value || "").trim();
  const payload = {
    instruction: ($("sc-launch-instruction")?.value || "").trim(),
    env_url: ($("sc-launch-env-url")?.value || "").trim(),
    run_label: ($("sc-launch-label")?.value || "").trim(),
    scene_constraints: ($("sc-launch-constraints")?.value ?? "").trim(),
    dry_run: Boolean(dryRun),
  };
  if (targetsRaw) payload.detection_targets = parseTargets(targetsRaw);
  if (minScoreRaw !== "") payload.detection_min_score = Number(minScoreRaw);
  if (maxTurnsRaw !== "") payload.max_turns = Number(maxTurnsRaw);
  if (timeoutRaw !== "") payload.episode_timeout_s = Number(timeoutRaw);
  return payload;
}

async function runLaunch(dryRun) {
  if (!activeScenarioId) return;
  const payload = collectLaunchPayload(dryRun);
  const btn = $(dryRun ? "sc-validate-btn" : "sc-launch-btn");
  if (btn) btn.disabled = true;
  try {
    const res = await apiJson(`/api/scenarios/${encodeURIComponent(activeScenarioId)}/runs`, {
      method: "POST",
      body: JSON.stringify(payload),
    });
    renderPreflight(res.preflight || []);
    $("sc-cli-preview").textContent = res.cli_preview || "—";
    $("sc-resolved-preview").textContent = JSON.stringify(res.resolved_config || {}, null, 2);
    if (dryRun) {
      $("sc-preview-details").open = true;
      onToast("配置合并校验通过（Dry-Run）", "success");
    } else {
      onToast(`任务已启动 (run_id: ${res.run_id})，正在打开场景监控…`, "success");
      onRunsChanged();
      onNavigate(`#scenario/${encodeURIComponent(activeScenarioId)}/monitor/${res.run_id}`);
    }
  } catch (err) {
    if (err.status === 409) {
      onToast(`机器人正在执行其他任务：${err.message}`, "error");
    } else {
      const msg = err.errors?.length
        ? err.errors.map((e) => `${e.field}: ${e.message}`).join("; ")
        : err.message;
      onToast(`${dryRun ? "校验" : "启动"}失败：${msg}`, "error");
    }
  } finally {
    if (btn) btn.disabled = false;
  }
}

function renderPreview(detail) {
  $("sc-cli-preview").textContent = detail.cli_preview || detail.compose_error || "—";
  $("sc-resolved-preview").textContent = detail.resolved_config
    ? JSON.stringify(detail.resolved_config, null, 2)
    : detail.compose_error || "（配置不完整，无法合成）";
}

function renderScenarioConfigForm(detail) {
  const container = $("sc-config-form-container");
  if (!container) return;
  if (!draftConfig) draftConfig = structuredClone(detail.config);

  const groups = new Map();
  for (const field of scenarioSchema) {
    if (field.name === "id") continue; // Immutable slug after creation.
    if (!groups.has(field.group)) groups.set(field.group, []);
    groups.get(field.group).push(field);
  }

  const profileChoices = profilesForIntegration(draftConfig.integration);
  const robotTargets = catalog.robot_targets || [];

  const formHtml = [...groups.entries()]
    .map(([groupName, fields]) => {
      const items = fields
        .map((field) => {
          const val = draftConfig[field.name];
          const err = fieldErrors[field.name];
          let inputHtml = "";
          if (field.name === "tool_profile") {
            inputHtml = `<select data-sc-field="tool_profile">${profileChoices
              .map((c) => `<option value="${esc(c)}" ${val === c ? "selected" : ""}>${esc(c)}</option>`)
              .join("")}</select>`;
          } else if (field.name === "env_service_id") {
            const opts = [
              `<option value="" ${!val ? "selected" : ""}>（不使用托管服务 / 仅用外部 URL）</option>`,
              ...robotTargets.map(
                (t) =>
                  `<option value="${esc(t.service_id)}" ${val === t.service_id ? "selected" : ""}>${esc(t.title)} (${esc(t.service_id)} · ${esc(t.status)})</option>`,
              ),
            ];
            if (val && !robotTargets.some((t) => t.service_id === val)) {
              opts.push(`<option value="${esc(val)}" selected>${esc(val)}（自定义）</option>`);
            }
            inputHtml = `<select data-sc-field="env_service_id">${opts.join("")}</select>`;
          } else if (field.name === "detection_targets") {
            const textVal = Array.isArray(val) ? val.join(", ") : String(val ?? "");
            inputHtml = `<input type="text" data-sc-field="detection_targets" value="${esc(textVal)}" placeholder="red cup, green bowl">`;
          } else if (field.type === "boolean") {
            inputHtml = `<label class="toggle-wrap"><input type="checkbox" data-sc-field="${esc(field.name)}" ${val ? "checked" : ""}> <span>${val ? "已启用" : "已禁用"}</span></label>`;
          } else if (field.type === "select") {
            const choices = field.name === "integration"
              ? (catalog.integrations || []).map((i) => i.name)
              : field.choices || [];
            inputHtml = `<select data-sc-field="${esc(field.name)}">${choices
              .map((c) => `<option value="${esc(c)}" ${String(val ?? "") === c ? "selected" : ""}>${esc(c || "（默认 / 继承 L1）")}</option>`)
              .join("")}</select>`;
          } else if (field.type === "number") {
            inputHtml = `<input type="number" data-sc-field="${esc(field.name)}" value="${esc(val ?? "")}" ${field.min != null ? `min="${field.min}"` : ""} ${field.max != null ? `max="${field.max}"` : ""} ${field.step != null ? `step="${field.step}"` : ""}>`;
          } else {
            inputHtml = `<input type="text" data-sc-field="${esc(field.name)}" value="${esc(val ?? "")}" ${field.required ? "required" : ""}>`;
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
    <form id="sc-config-form" novalidate>
      ${formHtml}
      <div class="cfg-toolbar">
        <span class="subtle" id="sc-dirty-label">${dirty ? "● 有未保存修改" : "✓ 与已保存配置一致"}</span>
        <div class="cfg-btns">
          <button type="button" id="sc-discard-cfg" ${!dirty ? "disabled" : ""}>放弃修改</button>
          <button type="submit" class="btn-primary">保存场景配置</button>
        </div>
      </div>
    </form>
  `;

  $("sc-discard-cfg")?.addEventListener("click", () => {
    draftConfig = structuredClone(detail.config);
    dirty = false;
    fieldErrors = {};
    renderScenarioConfigForm(detail);
  });

  $("sc-config-form")?.addEventListener("input", (event) => {
    const target = event.target;
    const name = target.dataset.scField;
    if (!name) return;
    if (name === "detection_targets") {
      draftConfig.detection_targets = parseTargets(target.value);
    } else if (target.type === "checkbox") {
      draftConfig[name] = target.checked;
      const span = target.parentElement?.querySelector("span");
      if (span) span.textContent = target.checked ? "已启用" : "已禁用";
    } else if (target.type === "number") {
      draftConfig[name] = target.value === "" ? 0 : Number(target.value);
    } else {
      draftConfig[name] = target.value;
    }
    dirty = true;
    delete fieldErrors[name];
    target.closest(".cfg-field")?.classList.remove("has-error");
    target.closest(".cfg-field")?.querySelector(".field-err")?.remove();
    if ($("sc-dirty-label")) $("sc-dirty-label").textContent = "● 有未保存修改";
    if ($("sc-discard-cfg")) $("sc-discard-cfg").disabled = false;

    if (name === "integration") {
      const profiles = profilesForIntegration(draftConfig.integration);
      if (!profiles.includes(draftConfig.tool_profile)) {
        draftConfig.tool_profile = profiles[0] || "direct";
      }
      renderScenarioConfigForm(detail);
    } else if (name === "env_service_id" && draftConfig.env_service_id) {
      const matched = (catalog.robot_targets || []).find((t) => t.service_id === draftConfig.env_service_id);
      if (matched && matched.integration && matched.integration !== draftConfig.integration) {
        draftConfig.integration = matched.integration;
        const profiles = profilesForIntegration(matched.integration);
        if (!profiles.includes(draftConfig.tool_profile)) {
          draftConfig.tool_profile = profiles[0] || "direct";
        }
        if (matched.robot_id && !draftConfig.robot_id) {
          draftConfig.robot_id = matched.robot_id;
        }
        renderScenarioConfigForm(detail);
      }
    }
  });

  $("sc-config-form")?.addEventListener("submit", async (event) => {
    event.preventDefault();
    try {
      const updated = await apiJson(`/api/scenarios/${encodeURIComponent(detail.config.id)}`, {
        method: "PUT",
        body: JSON.stringify({ config: draftConfig }),
      });
      activeScenarioDetail = updated;
      draftConfig = structuredClone(updated.config);
      dirty = false;
      fieldErrors = {};
      // Sync L4 default fields so fresh edits reflect immediately.
      if ($("sc-launch-instruction")) $("sc-launch-instruction").dataset.scenarioId = "";
      renderWorkbenchHeader(updated);
      renderLaunchCard(updated);
      renderScenarioConfigForm(updated);
      renderPreview(updated);
      onToast("场景配置已保存并持久化", "success");
    } catch (err) {
      fieldErrors = {};
      for (const item of err.errors || []) fieldErrors[item.field] = item.message;
      onToast(`保存场景失败：${err.message}`, "error");
      renderScenarioConfigForm(detail);
    }
  });
}

async function handleDuplicateScenario() {
  if (!activeScenarioDetail) return;
  const baseId = activeScenarioDetail.config.id;
  const newId = window.prompt("请输入新场景 ID (Slug，小写字母/数字/-/_):", `${baseId}_copy`);
  if (!newId) return;
  try {
    const duplicated = await apiJson(`/api/scenarios/${encodeURIComponent(baseId)}/duplicate`, {
      method: "POST",
      body: JSON.stringify({ id: newId.trim() }),
    });
    onToast(`已复制为新场景「${duplicated.config.name}」`, "success");
    await refreshScenarios();
    onNavigate(`#scenario/${encodeURIComponent(duplicated.config.id)}/config`);
  } catch (err) {
    onToast(`复制失败：${err.message}`, "error");
  }
}

async function handleDeleteScenario() {
  if (!activeScenarioDetail) return;
  const cfg = activeScenarioDetail.config;
  if (!window.confirm(`确定要删除场景「${cfg.name} (${cfg.id})」吗？历史运行产物不会被删除。`)) {
    return;
  }
  try {
    await apiJson(`/api/scenarios/${encodeURIComponent(cfg.id)}`, { method: "DELETE" });
    onToast(`已删除场景「${cfg.name}」`, "success");
    onNavigate("#scenarios");
  } catch (err) {
    onToast(`删除失败：${err.message}`, "error");
  }
}

export function renderScenarioRunsStrip(runs, selectedRunId) {
  const countNode = $("sc-runs-count");
  const listNode = $("sc-runs-list");
  if (!listNode) return;
  if (countNode) countNode.textContent = String(runs.length);
  if (!runs.length) {
    listNode.innerHTML = `<div class="sc-runs-empty">当前场景还没有运行记录，请切换到「参数配置与启动」发起第一次任务。</div>`;
    return;
  }
  listNode.innerHTML = runs
    .map((r) => {
      const isSelected = selectedRunId && r.id === selectedRunId;
      const isLive = r.managed_active || live(r);
      const label = r.run_label || r.task || r.name;
      return `<button type="button" class="sc-run-pill ${isSelected ? "selected" : ""} ${isLive ? "live" : ""}" data-sc-run-id="${esc(r.id)}">
        <span class="sc-run-pill-top">
          <strong>${isLive ? "● " : ""}${esc(label)}</strong>
          ${statusHTML(r.status)}
        </span>
        <span class="sc-run-pill-sub">${esc((r.instruction || "").slice(0, 56) || r.name)} · ${clock(elapsed(r))}</span>
      </button>`;
    })
    .join("");
}

export function highlightScenarioRun(runId) {
  if (!activeScenarioDetail) return;
  renderScenarioRunsStrip(activeScenarioDetail.runs || [], runId);
}
