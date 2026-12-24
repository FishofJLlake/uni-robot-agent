import { $, esc } from "./common.js";

function fmtNum(v, unit = "") {
  if (v == null || !Number.isFinite(Number(v))) return "—";
  return `${Number(v).toFixed(2)}${unit}`;
}

export function renderTelemetry(state) {
  const panel = $("telemetry-panel");
  const container = $("telemetry-content");
  if (!panel || !container) return;
  const t = state?.device_telemetry;
  if (!t || (!t.devices && !t.arms)) {
    panel.hidden = true;
    return;
  }
  panel.hidden = false;

  if (t.devices) {
    const base = t.devices.base || {};
    const pose2d = base.pose_2d || {};
    const vel = base.velocity || {};
    const torso = t.devices.torso || {};
    const assembly = t.devices.assembly || {};
    const safetyBadges = [
      assembly.estop_active
        ? `<span class="tele-badge danger">急停激活 E-STOP</span>`
        : `<span class="tele-badge ok">急停正常</span>`,
      assembly.obstacle_stop_active
        ? `<span class="tele-badge warn">障碍暂停</span>`
        : `<span class="tele-badge ok">通道畅通</span>`,
      assembly.operator_recovery_required
        ? `<span class="tele-badge danger">需人工恢复</span>`
        : "",
      torso.folded ? `<span class="tele-badge info">躯干已折叠</span>` : `<span class="tele-badge info">躯干展开</span>`,
      assembly.arms_stowed ? `<span class="tele-badge info">双臂已收纳</span>` : `<span class="tele-badge neutral">双臂作业中</span>`,
      assembly.battery_pct != null ? `<span class="tele-badge ok">电量 ${esc(assembly.battery_pct)}%</span>` : "",
    ]
      .filter(Boolean)
      .join("");

    const armEntries = Object.entries(t.devices).filter(([k, v]) => v && typeof v === "object" && v.control_pose);
    const gripperEntries = Object.entries(t.devices).filter(([k, v]) => v && typeof v === "object" && "opening" in v);

    const armCards = armEntries
      .map(([name, arm]) => {
        const pos = (arm.control_pose?.position || []).map((x) => Number(x).toFixed(3)).join(", ");
        const joints = (arm.joints_rad || []).map((x) => Number(x).toFixed(2)).join(", ");
        return `<div class="tele-card">
          <div class="tele-card-title">${esc(name)}</div>
          <div class="tele-kv"><span>参考系</span><code>${esc(arm.frame || "base_link")}</code></div>
          <div class="tele-kv"><span>末端位置 (m)</span><code>[${esc(pos || "—")}]</code></div>
          <div class="tele-kv"><span>关节角 (rad)</span><code>[${esc(joints || "—")}]</code></div>
        </div>`;
      })
      .join("");

    const gripperCards = gripperEntries
      .map(([name, g]) => {
        const pct = Math.max(0, Math.min(100, Math.round((Number(g.opening) || 0) * 100)));
        return `<div class="tele-card">
          <div class="tele-card-title">${esc(name)}</div>
          <div class="tele-kv"><span>开合度</span><code>${fmtNum(g.opening)} (${pct}%)</code></div>
          <div class="tele-bar"><i style="width:${pct}%"></i></div>
          <div class="tele-kv"><span>行程 (m)</span><code>${fmtNum(g.opening_m, " m")}</code></div>
        </div>`;
      })
      .join("");

    container.innerHTML = `
      <div class="tele-badges">${safetyBadges}</div>
      <div class="tele-grid">
        <div class="tele-card">
          <div class="tele-card-title">轮式底盘 (base)</div>
          <div class="tele-kv"><span>位姿 (${esc(pose2d.frame || "map")})</span><code>x=${fmtNum(pose2d.x_m)} y=${fmtNum(pose2d.y_m)} yaw=${fmtNum(pose2d.yaw_rad)}</code></div>
          <div class="tele-kv"><span>速度</span><code>vx=${fmtNum(vel.vx_m_s)} wz=${fmtNum(vel.wz_rad_s)}</code></div>
          <div class="tele-kv"><span>状态</span><code>${base.stationary ? "静止 Stationary" : "运动中 Moving"}</code></div>
        </div>
        <div class="tele-card">
          <div class="tele-card-title">折叠升降躯干 (torso)</div>
          <div class="tele-kv"><span>高度</span><code>${fmtNum(torso.height_m, " m")}</code></div>
          <div class="tele-kv"><span>折叠角 / 腰部</span><code>${fmtNum(torso.fold_angle_rad)} / ${fmtNum(torso.waist_yaw_rad)} rad</code></div>
          <div class="tele-kv"><span>高速行驶许可</span><code>${torso.safe_for_fast_travel ? "允许" : "限速保护"}</code></div>
        </div>
        ${armCards}
        ${gripperCards}
      </div>
    `;
    return;
  }

  const armCards = Object.entries(t.arms || {})
    .map(([name, arm]) => {
      const pos = (arm.control_pose?.position || []).map((x) => Number(x).toFixed(3)).join(", ");
      const pct = Math.max(0, Math.min(100, Math.round((Number(arm.gripper) || 0) * 100)));
      return `<div class="tele-card">
        <div class="tele-card-title">${esc(name)}</div>
        <div class="tele-kv"><span>末端位置 (m)</span><code>[${esc(pos || "—")}]</code></div>
        <div class="tele-kv"><span>夹爪开合</span><code>${fmtNum(arm.gripper)} (${pct}%)</code></div>
      </div>`;
    })
    .join("");
  container.innerHTML = `<div class="tele-grid">${armCards}</div>`;
}
