import {
  $,
  esc,
  clock,
  elapsed,
  statusHTML,
  statusLabel,
  live,
} from "./common.js";
import { renderMetrics, renderQueue } from "./metrics.js";
import { renderViewer, viewerReady } from "./viewer.js";
import { bounds, batchAt, advance } from "./playback.js";
import { reveal, animate, reducedMotion } from "./motion.js";
import { renderConsole, positionBatchCursor } from "./console.js";
import { renderTimeline } from "./timeline.js";
import { renderTelemetry } from "./telemetry.js";
import { renderLogs, collectVisibleLogsText } from "./logs.js";
import {
  initServicesController,
  startServicesWatch,
  onServicesTabActivated,
  onServicesTabDeactivated,
} from "./services.js";
import {
  initScenariosController,
  showScenarioList,
  showScenarioWorkbench,
  highlightScenarioRun,
  loadScenarioDetail,
} from "./scenarios.js";

let runs = [],
  state = null,
  stream = null,
  currentId = null,
  currentScenarioRoute = null,
  activeManagedRunIds = new Set(),
  routeVersion = 0,
  servicesEnabled = false,
  scenariosEnabled = false,
  runsControlEnabled = false,
  playing = false;

const ui = { follow: true, batchId: "", camera: "", frameId: null, time: null, playing: false };

function showToast(message, type = "info") {
  const container = $("toast-container");
  if (!container) return;
  const el = document.createElement("div");
  el.className = `toast ${type}`;
  el.textContent = message;
  container.appendChild(el);
  setTimeout(() => {
    el.classList.add("fade-out");
    setTimeout(() => el.remove(), 260);
  }, 3400);
}

function connection(text, connected = false) {
  $("connection").textContent = text;
  $("connection").classList.toggle("connected", connected);
}

async function request(url, options = undefined) {
  const r = await fetch(url, { cache: "no-store", ...options });
  if (!r.ok) throw new Error(`HTTP ${r.status}: ${await r.text()}`);
  return r.json();
}

function updateSystemStrip(sys) {
  if (!sys) return;
  $("system-strip").hidden = false;
  const load = sys.load_avg?.[0];
  $("sys-cpu").textContent = load != null ? `${load} / ${sys.cpu_count}C` : `${sys.cpu_count}C`;
  if (sys.memory_available_mb != null && sys.memory_total_mb != null) {
    $("sys-mem").textContent = `${(sys.memory_available_mb / 1024).toFixed(1)} / ${(sys.memory_total_mb / 1024).toFixed(1)} GiB`;
  }
  $("sys-disk").textContent = `${sys.disk_free_gb} / ${sys.disk_total_gb} GiB`;
  if (sys.gpus?.length) {
    const g = sys.gpus[0];
    $("sys-gpu").textContent = `${g.memory_used_mb}/${g.memory_total_mb} MiB · ${g.utilization_pct}%`;
  } else {
    $("sys-gpu").textContent = "—";
  }
  $("sys-svcs").textContent = `${sys.services_running}/${sys.services_total} 运行 · ${sys.services_healthy} 健康${sys.services_restart_required ? ` · ${sys.services_restart_required} 待重启` : ""}`;
}

function draw() {
  if (!state) return;
  $("task-title").textContent = state.run_label || state.task;
  $("instruction").textContent = state.instruction;
  $("instruction").title = state.instruction;
  $("run-context").textContent =
    `${state.integration || "RUN"} / ${state.model || "MODEL NOT RECORDED"}`;
  const scBadge = $("run-scenario-badge");
  if (scBadge) {
    if (scenariosEnabled && state.scenario_id) {
      scBadge.hidden = false;
      scBadge.textContent = `场景：${state.scenario_name || state.scenario_id} ↗`;
      scBadge.href = `#scenario/${encodeURIComponent(state.scenario_id)}/config`;
    } else {
      scBadge.hidden = true;
    }
  }
  const stopBtn = $("stop-run");
  if (stopBtn) {
    const canStop =
      runsControlEnabled &&
      currentId &&
      activeManagedRunIds.has(currentId) &&
      live(state);
    stopBtn.hidden = !canStop;
  }
  const runnerPanel = $("runner-log-panel");
  if (runnerPanel) {
    runnerPanel.hidden = !runsControlEnabled || !currentId;
  }
  $("run-status").className = `status ${state.status}`;
  $("run-status").textContent = statusLabel(state.status);
  $("run-error").hidden = !state.error;
  $("run-error").textContent = state.error || "";
  const replan = state.replan_state;
  const showReplan = replan && replan.phase && replan.phase !== "ready_to_replan";
  $("replan-banner").hidden = !showReplan;
  if (showReplan) {
    $("replan-banner").textContent = `Replanning 拦截 (${replan.phase})：${replan.reason || ""} — ${replan.next_action || ""}`;
  }
  renderMetrics(state);
  renderQueue(state);
  renderTelemetry(state);
  renderViewer(state, ui);
  renderConsole(state, ui);
  renderTimeline(state, ui);
  renderLogs(state);
  $("history-note").textContent = state.history_limited
    ? "Recent history window shown · full history remains in trajectory.jsonl"
    : state.read_errors
      ? `${state.read_errors} malformed records skipped · inspect trajectory.jsonl`
      : "Original run artifacts remain authoritative";
}

function selectBatch(id) {
  if (!state?.batches.some((b) => b.id === id)) return;
  playing = false;
  $("play").textContent = "▶";
  ui.follow = false;
  ui.batchId = id;
  const previousIndex = Number($("batch-position").dataset.index ?? 0);
  ui.time = state.batches.find((b) => b.id === id).timestamp ?? bounds(state).start;
  ui.playing = false;
  draw();
  $("console").scrollTop = 0;
  const index = state.batches.findIndex((batch) => batch.id === id);
  reveal($("console"), index < previousIndex ? -1 : 1);
  const selected = $("batch-items").querySelector(".selected");
  if (selected)
    $("batches").scrollTo({
      left: selected.offsetLeft - ($("batches").clientWidth - selected.offsetWidth) / 2,
      behavior: reducedMotion() ? "instant" : "smooth",
    });
}

function stepBatch(direction) {
  if (!state?.batches.length) return;
  const index = ui.batchId ? state.batches.findIndex((b) => b.id === ui.batchId) : state.batches.length - 1;
  const next = Math.max(0, Math.min(state.batches.length - 1, index + direction));
  selectBatch(state.batches[next].id);
}

function cards() {
  const query = $("search").value.toLowerCase(),
    filter = $("status-filter").value,
    scenarioFilterEl = $("scenario-filter"),
    scenarioFilter = scenarioFilterEl?.value || "all";
  if (scenarioFilterEl) {
    const scMap = new Map();
    for (const r of runs) {
      if (r.scenario_id) scMap.set(r.scenario_id, r.scenario_name || r.scenario_id);
    }
    const prev = scenarioFilterEl.value;
    scenarioFilterEl.innerHTML =
      '<option value="all">全部场景</option>' +
      [...scMap.entries()]
        .map(([id, label]) => `<option value="${esc(id)}">${esc(label)}</option>`)
        .join("");
    if ([...scenarioFilterEl.options].some((o) => o.value === prev)) {
      scenarioFilterEl.value = prev;
    }
  }
  const shown = runs
    .filter((r) =>
      `${r.task} ${r.scenario_name || ""} ${r.scenario_id || ""} ${r.model} ${r.directory}`
        .toLowerCase()
        .includes(query),
    )
    .filter((r) => scenarioFilter === "all" || r.scenario_id === scenarioFilter)
    .filter(
      (r) =>
        filter === "all" ||
        (filter === "success" && r.status === "success") ||
        (filter === "running" && live(r)) ||
        (filter === "failed" &&
          [
            "failed",
            "error",
            "episode_timeout",
            "deployment_failed",
            "environment_failed",
            "cancelled",
          ].includes(r.status)),
    );
  $("collection-count").textContent =
    `${runs.length} RUN${runs.length === 1 ? "" : "S"}`;
  if (!runs.length) {
    $("cards").innerHTML = `<div class="empty empty-wide">
      <span class="empty-glyph">⌘</span>
      <strong>暂无运行记录</strong>
      <span>${scenariosEnabled ? '可前往“任务场景”配置并一键启动任务，或在“服务与全局配置”管理底层服务。' : servicesEnabled ? '可前往“服务与全局配置”启动环境服务，并运行一次任务后点击“刷新运行列表”。' : "所选目录尚未发现运行产物。"}</span>
      ${scenariosEnabled ? '<a href="#scenarios" class="btn-primary empty-cta">前往任务场景工作台 →</a>' : servicesEnabled ? '<a href="#services" class="btn-primary empty-cta">前往服务管理与配置 →</a>' : ""}
    </div>`;
    return;
  }
  $("cards").innerHTML =
    shown
      .map(
        (r) =>
          `<a class="run-card ${esc(r.status)}" href="#run/${r.id}" aria-label="Open ${esc(r.task)}"><div class="card-image">${r.frame ? `<img src="${esc(r.frame.url)}" loading="lazy" alt="${esc(r.task)} last observation">` : '<span class="subtle">NO RECORDED FRAME</span>'}${statusHTML(r.status)}</div><div class="card-body">${r.scenario_name || r.scenario_id ? `<div class="card-scenario-tag">${esc(r.scenario_name || r.scenario_id)}</div>` : ""}<h3>${esc(r.run_label || r.task)}</h3><p>${esc(r.integration || "Environment not recorded")} / ${esc(r.model || "Model not recorded")}</p><p title="${esc(r.directory)}">${esc(r.name)}</p><div class="card-stats"><span>${clock(elapsed(r))}</span><span>${r.steps ?? "—"} steps</span><span>Open console ↗</span></div></div></a>`,
      )
      .join("") || '<div class="empty"><strong>没有匹配的运行记录</strong></div>';
}

function isServicesRoute() {
  return location.hash === "#services" || (location.pathname === "/services" && !location.hash.startsWith("#run/") && !location.hash.startsWith("#scenario") && location.hash !== "#monitor");
}

function parseScenarioRoute() {
  const wb = location.hash.match(/^#scenario\/([^/]+)(?:\/(config|monitor)(?:\/([a-f0-9]+))?)?$/);
  if (wb) {
    return {
      mode: "workbench",
      scenarioId: decodeURIComponent(wb[1]),
      tab: wb[2] || "config",
      runId: wb[3] || null,
    };
  }
  if (
    location.hash === "#scenarios" ||
    (location.pathname === "/scenarios" && !location.hash.startsWith("#run/") && location.hash !== "#monitor" && location.hash !== "#services")
  ) {
    return { mode: "list" };
  }
  return null;
}

async function refreshActiveManagedRuns() {
  if (!runsControlEnabled) return;
  try {
    const res = await request("/api/active-runs");
    activeManagedRunIds = new Set((res.active_runs || []).map((item) => item.run_id));
  } catch {
    /* ignore */
  }
}

async function loadRunnerLog(runId) {
  const output = $("runner-log-output");
  if (!output || !runId || !runsControlEnabled) return;
  try {
    const data = await request(`/api/runs/${runId}/runner-log?tail=300`);
    output.textContent = data.lines?.length ? data.lines.join("\n") : "（暂无进程启动日志）";
  } catch {
    output.textContent = "（无法读取进程启动日志）";
  }
}

async function openRunStream(runId, version) {
  playing = false;
  $("play").textContent = "▶";
  ui.follow = true;
  ui.batchId = "";
  ui.camera = "";
  ui.frameId = null;
  ui.time = null;
  ui.playing = false;
  try {
    const data = await request(`/api/runs/${runId}`);
    if (version !== routeVersion) return;
    state = data;
    draw();
    reveal(document.querySelector(".workspace"));
    loadRunnerLog(runId);
    connection("Connected", true);
    stream = new EventSource(`/api/runs/${runId}/events`);
    stream.addEventListener("state", (event) => {
      if (version !== routeVersion) return;
      state = JSON.parse(event.data);
      draw();
      connection(live(state) ? "Live connection" : "Replay ready", true);
    });
    stream.onopen = () => connection("Connected", true);
    stream.onerror = () =>
      connection(
        state && !live(state)
          ? "Run finished · reconnect to replay"
          : "Reconnecting",
      );
  } catch (e) {
    connection("Unavailable");
    $("run-error").hidden = false;
    $("run-error").textContent = e.message;
  }
}

async function route() {
  const version = ++routeVersion;
  if (stream) stream.close();
  stream = null;
  state = null;
  currentScenarioRoute = null;
  $("loading").hidden = true;

  const setActiveNav = (active) => {
    $("nav-monitor").classList.toggle("active", active === "monitor");
    $("nav-scenarios")?.classList.toggle("active", active === "scenarios");
    $("nav-services").classList.toggle("active", active === "services");
  };

  if (servicesEnabled && isServicesRoute()) {
    currentId = null;
    $("overview").hidden = true;
    $("detail").hidden = true;
    $("scenarios-view").hidden = true;
    $("services-view").hidden = false;
    setActiveNav("services");
    $("brand-page").textContent = "services";
    onServicesTabActivated();
    return;
  }

  onServicesTabDeactivated();
  $("services-view").hidden = true;

  const scRoute = scenariosEnabled ? parseScenarioRoute() : null;
  if (scRoute) {
    currentScenarioRoute = scRoute;
    $("overview").hidden = true;
    $("scenarios-view").hidden = false;
    setActiveNav("scenarios");
    $("brand-page").textContent = "scenarios";
    if (scRoute.mode === "list") {
      currentId = null;
      $("detail").hidden = true;
      await showScenarioList();
      return;
    }
    await refreshActiveManagedRuns();
    const res = await showScenarioWorkbench(scRoute.scenarioId, scRoute.tab, scRoute.runId);
    if (version !== routeVersion) return;
    if (scRoute.tab === "monitor" && res?.chosenRunId) {
      currentId = res.chosenRunId;
      $("detail").hidden = false;
      $("back").hidden = true;
      highlightScenarioRun(currentId);
      await openRunStream(currentId, version);
    } else {
      currentId = null;
      $("detail").hidden = true;
    }
    return;
  }

  $("scenarios-view").hidden = true;
  setActiveNav("monitor");
  $("brand-page").textContent = "observe";

  const match = location.hash.match(/^#run\/([a-f0-9]+)$/);
  currentId = match?.[1] ?? (runs.length === 1 && !servicesEnabled ? runs[0].id : null);
  $("detail").hidden = !currentId;
  $("overview").hidden = !!currentId;
  if (!currentId) {
    cards();
    return;
  }
  await refreshActiveManagedRuns();
  $("back").hidden = runs.length === 1 && !servicesEnabled;
  await openRunStream(currentId, version);
}

$("search").addEventListener("input", cards);
$("scenario-filter")?.addEventListener("change", cards);
$("status-filter").addEventListener("change", cards);
$("back").addEventListener("click", () => {
  location.hash = "#monitor";
});
$("stop-run")?.addEventListener("click", async () => {
  if (!currentId || !runsControlEnabled) return;
  if (!window.confirm("确定要发送停止信号终止当前运行任务吗？")) return;
  try {
    $("stop-run").disabled = true;
    await request(`/api/runs/${currentId}/stop`, { method: "POST" });
    showToast("已发送停止信号，正在收尾当前任务", "success");
    await refreshActiveManagedRuns();
    if (currentScenarioRoute?.mode === "workbench") {
      await loadScenarioDetail(currentScenarioRoute.scenarioId, true);
    }
    draw();
  } catch (err) {
    showToast(`停止任务失败：${err.message}`, "error");
  } finally {
    if ($("stop-run")) $("stop-run").disabled = false;
  }
});
$("runner-log-refresh")?.addEventListener("click", (event) => {
  event.preventDefault();
  event.stopPropagation();
  if (currentId) loadRunnerLog(currentId);
});
$("runs-refresh")?.addEventListener("click", async () => {
  try {
    const res = await request("/api/runs/refresh", { method: "POST" });
    runs = res.runs || [];
    cards();
    showToast(`已刷新运行列表（共 ${runs.length} 条记录）`, "success");
  } catch (err) {
    showToast(`刷新失败：${err.message}`, "error");
  }
});
$("log-level-filter")?.addEventListener("change", () => renderLogs(state));
$("log-search")?.addEventListener("input", () => renderLogs(state));
$("log-copy")?.addEventListener("click", () => {
  navigator.clipboard?.writeText(collectVisibleLogsText());
  showToast("已复制当前日志视图", "success");
});
$("follow").addEventListener("click", () => {
  playing = false;
  $("play").textContent = "▶";
  ui.follow = true;
  ui.batchId = "";
  ui.playing = false;
  draw();
  $("console").scrollTop = $("console").scrollHeight;
  reveal($("console"));
});
function selectCamera(camera) {
  ui.camera = camera;
  renderViewer(state, ui);
}
$("camera").addEventListener("change", () => selectCamera($("camera").value));
$("camera-tiles").addEventListener("click", (event) => {
  const tile = event.target.closest("[data-camera]");
  if (tile) selectCamera(tile.dataset.camera);
});
function seek(time) {
  ui.follow = false;
  ui.time = time;
  const previous = ui.batchId;
  ui.batchId = batchAt(state, time);
  renderViewer(state, ui);
  if (previous !== ui.batchId) {
    renderConsole(state, ui);
    renderTimeline(state, ui);
    $("console").scrollTop = 0;
    const selected = $("batch-items").querySelector(".selected");
    if (selected)
      $("batches").scrollTo({
        left: selected.offsetLeft - ($("batches").clientWidth - selected.offsetWidth) / 2,
        behavior: "instant",
      });
  }
}
$("frame-slider").addEventListener("input", () => {
  playing = ui.playing = false;
  seek(bounds(state).start + Number($("frame-slider").value));
});
$("play").addEventListener("click", () => {
  if (!state?.frames.length) return;
  playing = ui.playing = !playing;
  if (playing) {
    const { start, end } = bounds(state);
    if (ui.follow || ui.time == null || ui.time >= end) ui.time = start;
    ui.follow = false;
    seek(ui.time);
  } else renderViewer(state, ui);
});
let lastTick = performance.now();
setInterval(() => {
  const now = performance.now(),
    delta = Math.min(0.5, (now - lastTick) / 1000);
  lastTick = now;
  if (!playing || !state || !viewerReady()) return;
  const time = advance(state, ui.time, delta * Number($("playback-speed").value), $("skip-still").checked);
  if (time >= bounds(state).end) playing = ui.playing = false;
  seek(time);
}, 100);
$("fullscreen").addEventListener("click", () => {
  if (document.fullscreenElement) document.exitFullscreen();
  else $("viewer").requestFullscreen?.();
});
$("frame").addEventListener("error", () => {
  $("frame").hidden = true;
  $("frame-empty").hidden = false;
  $("frame-empty").querySelector("strong").textContent =
    "Recorded image unavailable";
  $("frame-empty").querySelector("span:last-child").textContent =
    "The file may be missing or the monitor has stopped.";
});
$("batch-prev").addEventListener("click", () => stepBatch(-1));
$("batch-next").addEventListener("click", () => stepBatch(1));
$("batches").addEventListener("keydown", (event) => {
  if (!["ArrowLeft", "ArrowRight"].includes(event.key)) return;
  event.preventDefault();
  stepBatch(event.key === "ArrowLeft" ? -1 : 1);
  $("batch-items").querySelector(".selected")?.focus({ preventScroll: true });
});
$("console").addEventListener("click", (event) => {
  const details = event.target.closest("summary")?.parentElement;
  if (!details) return;
  requestAnimationFrame(() => {
    if (details.open)
      animate(
        details.querySelector(".tool-body"),
        [
          { opacity: 0, transform: "translateY(-4px)" },
          { opacity: 1, transform: "translateY(0)" },
        ],
        180,
      );
  });
});
window.addEventListener("resize", () => positionBatchCursor());
$("batches").addEventListener("click", (e) => {
  const target = e.target.closest("[data-batch]");
  if (target) selectBatch(target.dataset.batch);
});
$("timeline").addEventListener("click", (e) => {
  const target = e.target.closest("[data-batch]");
  if (target?.dataset.batch) selectBatch(target.dataset.batch);
});
$("timeline").addEventListener("keydown", (e) => {
  if (["Enter", " "].includes(e.key) && e.target.dataset.batch) {
    e.preventDefault();
    selectBatch(e.target.dataset.batch);
  }
});
window.addEventListener("hashchange", route);
setInterval(() => {
  if (state && live(state)) {
    renderMetrics(state);
    renderQueue(state);
    renderTimeline(state, ui);
  }
}, 1000);
setInterval(async () => {
  if (!currentId && !isServicesRoute() && !currentScenarioRoute) {
    try {
      const updated = await request("/api/runs");
      if (JSON.stringify(updated) !== JSON.stringify(runs)) {
        runs = updated;
        cards();
      }
      connection("Connected", true);
    } catch {
      connection("Reconnecting");
    }
  } else if (runsControlEnabled && currentId) {
    await refreshActiveManagedRuns();
    if ($("runner-log-panel")?.open) {
      loadRunnerLog(currentId);
    }
  }
}, 5000);

try {
  const caps = await request("/api/capabilities").catch(() => ({ services_enabled: false }));
  servicesEnabled = Boolean(caps.services_enabled);
  scenariosEnabled = Boolean(caps.scenarios_enabled);
  runsControlEnabled = Boolean(caps.runs_control_enabled);
  $("nav-services").hidden = !servicesEnabled;
  $("sys-jump-services").hidden = !servicesEnabled;
  if ($("nav-scenarios")) $("nav-scenarios").hidden = !scenariosEnabled;
  if ($("sys-jump-scenarios")) $("sys-jump-scenarios").hidden = !scenariosEnabled;
  $("host-mode").textContent = scenariosEnabled
    ? "SCENARIO · MONITOR · SERVICES"
    : servicesEnabled
      ? "MONITOR · SERVICE CONTROL"
      : "LOCAL · READ ONLY";
  runs = await request("/api/runs");
  if (servicesEnabled) {
    initServicesController({
      onToast: showToast,
      onSystemUpdate: (sys) => updateSystemStrip(sys),
    });
    startServicesWatch();
  }
  if (scenariosEnabled) {
    initScenariosController({
      onToast: showToast,
      onNavigate: (hash) => {
        if (location.hash === hash) route();
        else location.hash = hash;
      },
      onSelectScenarioRun: () => {},
      onRunsChanged: async () => {
        await refreshActiveManagedRuns();
        try {
          runs = await request("/api/runs");
        } catch {
          /* ignore */
        }
      },
    });
  }
  connection("Connected", true);
  await route();
} catch (e) {
  $("loading").textContent = `Could not open records: ${e.message}`;
  connection("Unavailable");
}
