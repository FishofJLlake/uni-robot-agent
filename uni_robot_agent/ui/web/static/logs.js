import { $, esc } from "./common.js";

function fmtTime(ts) {
  if (ts == null || !Number.isFinite(Number(ts))) return "--:--:--";
  return new Date(Number(ts) * 1000).toLocaleTimeString();
}

export function renderLogs(state) {
  const container = $("run-logs");
  if (!container) return;
  const levelFilter = $("log-level-filter")?.value || "ALL";
  const query = ($("log-search")?.value || "").trim().toLowerCase();
  const entries = (state?.logs || []).filter((item) => {
    if (levelFilter !== "ALL" && item.level !== levelFilter) return false;
    if (query) {
      const hay = `${item.level} ${item.source} ${item.message}`.toLowerCase();
      if (!hay.includes(query)) return false;
    }
    return true;
  });
  const countNode = $("log-count");
  if (countNode) countNode.textContent = `${entries.length} / ${(state?.logs || []).length}`;
  if (!entries.length) {
    container.innerHTML = '<div class="log-empty">暂无匹配日志记录</div>';
    return;
  }
  const nearBottom = container.scrollHeight - container.scrollTop - container.clientHeight < 60;
  container.innerHTML = entries
    .map(
      (item) => `<div class="log-line level-${esc((item.level || "INFO").toLowerCase())}">
        <span class="log-ts">${esc(fmtTime(item.timestamp))}</span>
        <span class="log-lvl">${esc(item.level || "INFO")}</span>
        <span class="log-src">${esc(item.source || "runtime")}</span>
        <span class="log-msg">${esc(item.message || "")}</span>
      </div>`,
    )
    .join("");
  if ($("log-autoscroll")?.checked && nearBottom) {
    container.scrollTop = container.scrollHeight;
  }
}

export function collectVisibleLogsText() {
  const container = $("run-logs");
  if (!container) return "";
  return [...container.querySelectorAll(".log-line")].map((row) => row.innerText.replace(/\s+/g, " ").trim()).join("\n");
}
