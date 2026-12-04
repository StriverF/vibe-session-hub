import {
  copyText,
  fetchLiveSnapshot,
  markLiveSessionDone,
  openLocalToolApp,
  remoteOpenOnLanPeer,
  saveWorkbenchTools,
} from "./api.js";
import { getDeviceTypeLabel, renderDeviceIcon } from "./device-icons.js";
import {
  canOpenRemoteDirectly,
  DEFAULT_WORKBENCH_TOOLS,
  els,
  state,
} from "./state.js";
import {
  buildCrossMacJumpUrl,
  escapeHtml,
  formatDuration,
  formatTime,
  renderToolLogo,
  shortenPath,
  showToast,
} from "./utils.js";

const STATUS_PRIORITY = {
  waiting: 0,
  unread: 1,
  working: 2,
};

const STATUS_META = {
  waiting: {
    label: "待我确认",
    cls: "status-waiting",
  },
  unread: {
    label: "跑完未看",
    cls: "status-unread",
  },
  working: {
    label: "运行中",
    cls: "status-working",
  },
};

const ATTENTION_TYPE_LABELS = {
  question: "待回答问题",
  decision: "待确认决策",
  permission: "待确认操作",
  plan_approval: "待确认方案",
  subagent: "子任务待确认",
};

let eventSource = null;
let fallbackPollTimer = null;
let durationTickTimer = null;
let reconnectTimer = null;
let onOpenSessionCb = null;
let onOpenLanSettingsCb = null;
let favoriteSaveQueue = Promise.resolve();
let briefPopoverEl = null;
let briefHoverShowTimer = null;
let briefHoverHideTimer = null;
let activeHoverKey = "";
let activeHoverText = "";
let sessionsByMachine = new Map();
let lastCanvasHtml = null;

function ensureBriefPopover() {
  if (briefPopoverEl) return briefPopoverEl;
  if (
    typeof document === "undefined" ||
    typeof document.createElement !== "function" ||
    !document.body
  ) {
    return null;
  }
  const existing = document.getElementById("wbBriefPopover");
  if (existing) {
    briefPopoverEl = existing;
    return briefPopoverEl;
  }
  const el = document.createElement("div");
  el.id = "wbBriefPopover";
  el.className = "wb-brief-popover hidden";
  el.setAttribute("role", "tooltip");
  el.addEventListener("mouseenter", () => {
    clearTimeout(briefHoverHideTimer);
  });
  el.addEventListener("mouseleave", () => {
    scheduleHideBriefPopover(120);
  });
  document.body.appendChild(el);
  briefPopoverEl = el;
  return el;
}

function hideBriefPopover() {
  clearTimeout(briefHoverShowTimer);
  clearTimeout(briefHoverHideTimer);
  activeHoverKey = "";
  activeHoverText = "";
  if (briefPopoverEl) {
    briefPopoverEl.classList.add("hidden");
  }
}

function scheduleHideBriefPopover(delay = 120) {
  clearTimeout(briefHoverShowTimer);
  clearTimeout(briefHoverHideTimer);
  briefHoverHideTimer = setTimeout(() => {
    hideBriefPopover();
  }, delay);
}

function isTextOverflowing(el) {
  if (!el) return false;
  if (el.scrollHeight > el.clientHeight + 2 || el.scrollWidth > el.clientWidth + 2) {
    return true;
  }
  try {
    if (typeof document?.createRange === "function" && el.firstChild) {
      const range = document.createRange();
      range.selectNodeContents(el);
      const rect = range.getBoundingClientRect();
      if (rect && rect.height > el.clientHeight + 2) {
        return true;
      }
    }
  } catch (_) {}
  return false;
}

function positionBriefPopover(anchorEl, text) {
  const pop = ensureBriefPopover();
  if (!pop || !anchorEl || !text) return;
  pop.textContent = text;
  pop.classList.remove("hidden");
  pop.style.left = "0px";
  pop.style.top = "0px";

  const anchorRect = anchorEl.getBoundingClientRect();
  const popRect = pop.getBoundingClientRect();
  const vw = typeof window !== "undefined" ? window.innerWidth || 1200 : 1200;
  const vh = typeof window !== "undefined" ? window.innerHeight || 800 : 800;
  const margin = 12;
  const gap = 8;

  let left = anchorRect.left;
  if (left + popRect.width > vw - margin) {
    left = vw - margin - popRect.width;
  }
  left = Math.max(margin, left);

  let top = anchorRect.top - popRect.height - gap;
  if (top < margin) {
    top = anchorRect.bottom + gap;
  }
  if (top + popRect.height > vh - margin) {
    top = Math.max(margin, vh - margin - popRect.height);
  }

  pop.style.left = `${Math.round(left)}px`;
  pop.style.top = `${Math.round(top)}px`;
}

function saveCollapsedMachines() {
  try {
    localStorage.setItem(
      "vibe_hub_wb_collapsed_machines",
      JSON.stringify(state.workbench.collapsedMachines || {})
    );
  } catch (_) {}
}

function getAllActiveSessions(snapshot) {
  const list = [];
  if (!snapshot || !Array.isArray(snapshot.machines)) return list;
  for (const machine of snapshot.machines) {
    if (state.workbench.collapsedMachines?.[machine.machine_id]) continue;
    for (const s of getMachineActiveSessions(machine)) {
      list.push(s);
    }
  }
  return list;
}

function getMachineActiveSessions(machine) {
  return sessionsByMachine.get(machine.machine_id) || [];
}

function orderMachineSessions(machine) {
  const previous = new Map(getMachineActiveSessions(machine).map((s, index) => [s.uid, { status: s.status, index }]));
  const list = [];
  for (const tool of machine?.tools || []) {
    for (const s of tool.sessions || []) {
      list.push(s);
    }
  }
  list.sort((a, b) => {
    const priority = (STATUS_PRIORITY[a.status] ?? 9) - (STATUS_PRIORITY[b.status] ?? 9);
    if (priority) return priority;
    // New arrivals lead their group. Activity within a group keeps its place.
    const oldA = previous?.get(a.uid);
    const oldB = previous?.get(b.uid);
    const rankA = oldA && oldA.status === a.status ? oldA.index : -1;
    const rankB = oldB && oldB.status === b.status ? oldB.index : -1;
    return rankA - rankB || Number(b.updated_at || 0) - Number(a.updated_at || 0);
  });
  return list;
}

function findSessionInSnapshot(snapshot, uid) {
  if (!snapshot || !uid || !Array.isArray(snapshot.machines)) return null;
  for (const machine of snapshot.machines) {
    for (const tool of machine.tools || []) {
      for (const s of tool.sessions || []) {
        if (s.uid === uid) return s;
      }
    }
  }
  return null;
}

function formatStatusTime(session) {
  const since = Number(session.status_since || session.updated_at || 0);
  if (!since) return "";
  if (session.status === "waiting") {
    return `已等 ${formatDuration(since)}`;
  }
  if (session.status === "working") {
    return formatDuration(since);
  }
  return formatTime(since) || "刚刚";
}

function cleanCardBrief(raw) {
  let text = String(raw || "");
  if (!text) return "";
  text = text
    .replace(/<system-reminder>[\s\S]*?<\/system-reminder>/gi, " ")
    .replace(
      /<\/?(?:pasted_content|user_request|attached_files|context_summary|additional_metadata|tool_result)[^>]*>/gi,
      " "
    )
    .replace(/\[([^\]]+)\]\((?:https?:\/\/|file:\/\/)[^)]+\)/g, "$1")
    .replace(/(?:^|\s)#{1,6}\s+/g, " ")
    .replace(/\*\*|__|``?/g, "")
    .replace(/^\s*[-*•]\s+/, "")
    .replace(/\s+/g, " ")
    .trim();
  return text;
}

function isScratchWorkspacePath(raw) {
  const norm = String(raw || "").trim().replace(/\\/g, "/").replace(/\/+$/, "");
  if (!norm || norm === "/" || norm === "~") return true;
  const lower = norm.toLowerCase();
  if (lower.includes("/scratch-workspaces/") || lower.endsWith("/scratch-workspaces")) return true;
  if (lower.includes("/library/application support/") || lower.includes("/library/caches/")) return true;
  if (
    lower === "/tmp" ||
    lower === "/private/tmp" ||
    lower.startsWith("/tmp/") ||
    lower.startsWith("/private/tmp/") ||
    lower.startsWith("/var/folders/") ||
    lower.startsWith("/private/var/folders/")
  ) {
    return true;
  }
  const parts = norm.split("/").filter(Boolean);
  if (parts.length === 2 && (parts[0].toLowerCase() === "users" || parts[0].toLowerCase() === "home")) {
    return true;
  }
  return false;
}

function getSessionProjectLabel(session) {
  return cleanCardBrief(session?.project_name || "");
}

function buildCardBrief(session) {
  const titleNorm = cleanCardBrief(session.title || "").toLowerCase();
  if (session.status === "waiting") {
    const typeLabel = ATTENTION_TYPE_LABELS[session.attention_type] || "待确认";
    const reason = cleanCardBrief(session.attention_reason || session.summary || "");
    return {
      text: reason ? `${typeLabel}：${reason}` : "等待你的确认或决策后继续",
      isWaiting: true,
    };
  }

  const candidates = [
    cleanCardBrief(session.summary || ""),
    cleanCardBrief(session.first_prompt || ""),
  ];
  for (const cand of candidates) {
    if (cand && cand.toLowerCase() !== titleNorm) {
      return { text: cand, isWaiting: false };
    }
  }

  const projectLabel = getSessionProjectLabel(session);
  const hasRealCwd = session.cwd && !isScratchWorkspacePath(session.cwd);
  const folder = hasRealCwd ? shortenPath(session.cwd) : "";
  if (session.status === "unread") {
    return {
      text:
        !projectLabel && folder
          ? `工作区 ${folder} · 本轮已跑完，点击查看结果`
          : "本轮任务已完成，点击回到会话查看结果",
      isWaiting: false,
    };
  }
  return {
    text:
      !projectLabel && folder
        ? `工作区 ${folder} · 正在处理任务…`
        : `正在 ${session.tool_label || "Agent"} 中执行任务…`,
    isWaiting: false,
  };
}

function getOpenButtonMeta(session) {
  if (session.is_local) {
    if (session.runtime_kind === "cli") {
      const host = session.cli_terminal || "终端";
      return {
        label: `切到 ${host} ↗`,
        cls: "wb-card-open-btn",
        title: `直接切换到 ${host} 中的对应终端会话`,
      };
    }
    return {
      label: "打开 ↗",
      cls: "wb-card-open-btn",
      title: `在 ${session.tool_label} 中直接打开此会话`,
    };
  }
  if (session.can_remote_open_lan) {
    return {
      label: "⚡ 对方打开 ↗",
      cls: "wb-card-open-btn is-remote-lan",
      title: `通过局域网直连在「${session.machine_name}」上直接弹起窗口`,
    };
  }
  if (canOpenRemoteDirectly(session)) {
    return {
      label: "打开 ↗",
      cls: "wb-card-open-btn",
      title: "打开此会话",
    };
  }
  return {
    label: "复制跨机链接",
    cls: "wb-card-open-btn is-copy",
    title: `复制跨机链接后在「${session.machine_name}」粘贴打开`,
  };
}

export function getWorkbenchTopbarSummaryText() {
  const snap = state.workbench.snapshot;
  if (!snap || !snap.summary) return "正在连接实时监控…";
  const s = snap.summary;
  const parts = [];
  if (s.waiting > 0) parts.push(`${s.waiting} 待确认`);
  if (s.unread > 0) parts.push(`${s.unread} 未看`);
  if (s.working > 0) parts.push(`${s.working} 运行中`);
  if (s.idle_tools > 0) parts.push(`${s.idle_tools} 空闲`);
  return parts.length ? parts.join(" · ") : "全部工具空闲可用";
}

function setTextIfChanged(el, text) {
  if (el.textContent !== text) el.textContent = text;
}

function updateTopbarBadges() {
  const snap = state.workbench.snapshot;
  const s = snap?.summary || { waiting: 0, unread: 0, working: 0 };

  if (els.tabWorkbenchBadge) {
    const badge = els.tabWorkbenchBadge;
    const status = Object.keys(STATUS_PRIORITY).find((key) => s[key] > 0);
    for (const key of Object.keys(STATUS_PRIORITY)) {
      badge.classList.toggle(`badge-${key}`, status === key);
    }
    badge.classList.toggle("hidden", !status);
    if (status) setTextIfChanged(badge, String(s[status]));
  }

  if (state.activeTab === "workbench" && els.syncMeta) {
    setTextIfChanged(els.syncMeta, getWorkbenchTopbarSummaryText());
  }

  if (els.workbenchSyncChip && els.workbenchSyncLabel) {
    const lanPeers = Number(s.lan_connected_peers || 0);
    const onlineMachines = Number(s.online_machines || 1);
    const totalMachines = Number(s.total_machines || 1);
    els.workbenchSyncChip.classList.toggle(
      "is-connected",
      Boolean(state.workbench.sseConnected)
    );
    els.workbenchSyncChip.classList.toggle(
      "is-reconnecting",
      !state.workbench.sseConnected
    );
    els.workbenchSyncChip.classList.toggle(
      "is-lan-live",
      Boolean(state.workbench.sseConnected && lanPeers > 0)
    );
    let label = "实时监控中 · 本机";
    if (!state.workbench.sseConnected) {
      label = "重连实时监控…";
    } else if (lanPeers > 0) {
      label = `⚡ 局域网直连 · ${lanPeers + 1} 台在线`;
    } else if (totalMachines > 1) {
      label = `实时监控中 · ${onlineMachines}/${totalMachines} 台在线`;
    }
    setTextIfChanged(els.workbenchSyncLabel, label);
  }
}

function renderCardSubagents(session) {
  const subs = Array.isArray(session.subagents) ? session.subagents : [];
  if (!subs.length) return "";
  const expanded = Boolean(state.workbench.expandedSubagents?.[session.uid]);
  const waitCnt = subs.filter((s) => s.status === "waiting").length;
  const runCnt = subs.filter((s) => s.status === "working").length;

  const label =
    waitCnt > 0
      ? `子任务待确认 (${waitCnt}/${subs.length})`
      : runCnt > 0
        ? `含 ${runCnt} 个运行中子任务`
        : `含 ${subs.length} 个子任务`;

  const listHtml = expanded
    ? `<div class="wb-card-subs-list">
        ${subs
          .map((sub) => {
            const st = sub.status || "idle";
            const stText =
              st === "waiting" ? "待确认" : st === "working" ? "运行中" : "已完成";
            return `
              <div class="wb-card-sub-row">
                <span class="wb-dot dot-${escapeHtml(st === "idle" ? "idle" : st)}" aria-hidden="true"></span>
                <span class="wb-card-sub-name">${escapeHtml(sub.name || sub.id)}</span>
                <span class="wb-card-sub-state">${stText}</span>
              </div>
            `;
          })
          .join("")}
      </div>`
    : "";

  return `
    <div class="wb-card-subs ${expanded ? "is-expanded" : ""} ${waitCnt > 0 ? "is-waiting" : ""}">
      <button
        type="button"
        class="wb-card-subs-toggle"
        data-wb-toggle-subs="${escapeHtml(session.uid)}"
        aria-expanded="${expanded ? "true" : "false"}"
      >
        <span>${escapeHtml(label)}</span>
        <span class="wb-chevron" aria-hidden="true">▾</span>
      </button>
      ${listHtml}
    </div>
  `;
}

function renderSessionCard(session) {
  const meta = STATUS_META[session.status] || STATUS_META.working;
  const timeText = formatStatusTime(session);
  const brief = buildCardBrief(session);
  const openBtn = getOpenButtonMeta(session);

  const cliBadge =
    session.runtime_kind === "cli"
      ? `<span class="wb-mini-tag wb-cli-tag">${escapeHtml(session.cli_terminal ? `CLI · ${session.cli_terminal}` : "CLI")}</span>`
      : "";
  const projectLabel = getSessionProjectLabel(session);
  const projectTitle =
    session.cwd && !isScratchWorkspacePath(session.cwd)
      ? `环境 / 工作区：${shortenPath(session.cwd)}`
      : `环境 / 项目：${projectLabel}`;
  const projectBadge = projectLabel
    ? `<span class="wb-project-tag" title="${escapeHtml(projectTitle)}">
        <svg class="wb-project-icon" viewBox="0 0 16 16" fill="none" aria-hidden="true">
          <path d="M2.25 4.25C2.25 3.56 2.81 3 3.5 3H6.15C6.53 3 6.89 3.17 7.13 3.47L7.9 4.42C8.02 4.57 8.2 4.65 8.39 4.65H12.5C13.19 4.65 13.75 5.21 13.75 5.9V11.75C13.75 12.44 13.19 13 12.5 13H3.5C2.81 13 2.25 12.44 2.25 11.75V4.25Z" stroke="currentColor" stroke-width="1.35" stroke-linejoin="round"/>
        </svg>
        <span class="wb-project-name">${escapeHtml(projectLabel)}</span>
      </span>`
    : "";
  const prBadge =
    session.prs && session.prs.length
      ? `<span class="pr-pill">PR #${escapeHtml(session.prs[0].number)}</span>`
      : "";
  const metaRow =
    projectBadge || prBadge
      ? `<div class="wb-card-meta">${projectBadge}${prBadge}</div>`
      : "";

  return `
    <article
      class="wb-session-card ${meta.cls}"
      data-wb-uid="${escapeHtml(session.uid)}"
    >
      <div class="wb-card-top">
        <div class="wb-card-tool">
          ${renderToolLogo(session.tool, "tool-logo-md")}
          <span class="wb-card-tool-name">${escapeHtml(session.tool_label)}</span>
          ${cliBadge}
        </div>
        <span class="wb-card-status ${meta.cls}">
          <span class="wb-dot dot-${escapeHtml(session.status)}" aria-hidden="true"></span>
          <span>${escapeHtml(meta.label)}</span>
          ${timeText ? `<span class="wb-card-status-time">· ${escapeHtml(timeText)}</span>` : ""}
        </span>
      </div>

      <h3
        class="wb-card-title"
        data-wb-hover-full="1"
        data-wb-hover-key="${escapeHtml(session.uid)}:title"
        data-wb-full-text="${escapeHtml(session.title)}"
      >${escapeHtml(session.title)}</h3>

      ${metaRow}

      <p
        class="wb-card-brief ${brief.isWaiting ? "is-waiting" : ""}"
        data-wb-hover-full="1"
        data-wb-hover-key="${escapeHtml(session.uid)}:brief"
        data-wb-full-text="${escapeHtml(brief.text)}"
      >${escapeHtml(brief.text)}</p>

      ${renderCardSubagents(session)}

      <div class="wb-card-footer">
        <button
          type="button"
          class="wb-card-done-btn"
          data-wb-done-uid="${escapeHtml(session.uid)}"
          data-wb-done-ts="${Number(session.updated_at || 0)}"
          title="标记已完成（退出当前活跃工作台，有新进展会自动恢复）"
        >✓ 完成</button>
        <button
          type="button"
          class="${openBtn.cls}"
          data-wb-open-uid="${escapeHtml(session.uid)}"
          title="${escapeHtml(openBtn.title)}"
        >${escapeHtml(openBtn.label)}</button>
      </div>
    </article>
  `;
}

function renderIdleToolChip(machine, tool) {
  if (machine.is_local) {
    return `
      <button
        type="button"
        class="wb-idle-chip is-interactive"
        data-wb-open-tool="${escapeHtml(tool.tool)}"
        title="点击打开 ${escapeHtml(tool.label)} 开始新会话"
      >
        ${renderToolLogo(tool.tool, "tool-logo-sm")}
        <span class="wb-idle-chip-name">${escapeHtml(tool.label)}</span>
        <span class="wb-idle-chip-state">
          <span class="wb-dot dot-idle" aria-hidden="true"></span>
          <span>空闲</span>
        </span>
        <span class="wb-idle-chip-action">打开 ↗</span>
      </button>
    `;
  }

  if (machine.can_remote_open_lan) {
    return `
      <button
        type="button"
        class="wb-idle-chip is-interactive is-remote-lan"
        data-wb-remote-open-tool="${escapeHtml(tool.tool)}"
        data-wb-machine-id="${escapeHtml(machine.machine_id)}"
        data-wb-machine-name="${escapeHtml(machine.machine_name)}"
        title="通过局域网直连在「${escapeHtml(machine.machine_name)}」上打开 ${escapeHtml(tool.label)}"
      >
        ${renderToolLogo(tool.tool, "tool-logo-sm")}
        <span class="wb-idle-chip-name">${escapeHtml(tool.label)}</span>
        <span class="wb-idle-chip-state">
          <span class="wb-dot dot-idle" aria-hidden="true"></span>
          <span>空闲</span>
        </span>
        <span class="wb-idle-chip-action">⚡ 对方打开 ↗</span>
      </button>
    `;
  }

  return `
    <div class="wb-idle-chip is-passive" title="${escapeHtml(machine.machine_name)} · ${escapeHtml(tool.label)} 空闲">
      ${renderToolLogo(tool.tool, "tool-logo-sm")}
      <span class="wb-idle-chip-name">${escapeHtml(tool.label)}</span>
      <span class="wb-idle-chip-state">
        <span class="wb-dot dot-idle" aria-hidden="true"></span>
        <span>空闲</span>
      </span>
    </div>
  `;
}

function renderMachineIsland(machine) {
  const isCollapsed = Boolean(state.workbench.collapsedMachines?.[machine.machine_id]);
  const activeSessions = getMachineActiveSessions(machine);
  const idleTools = (machine.tools || []).filter((t) => t.is_idle && t.is_favorite);

  const devIcon = renderDeviceIcon(
    machine.machine_type,
    machine.machine_name,
    "device-icon-sm",
    { machineId: machine.machine_id }
  );
  const modelTip =
    machine.machine_model ||
    getDeviceTypeLabel(machine.machine_type, machine.machine_name, machine.machine_id);

  let presenceText = "";
  let presenceClass = "";
  if (machine.is_local) {
    presenceText = "本机";
    presenceClass = "is-local";
  } else if (machine.lan_connected) {
    presenceText = "⚡ 局域网直连";
    presenceClass = "is-lan";
  } else if (!machine.has_live_shard) {
    presenceText = "等待对端升级同步";
    presenceClass = "is-legacy";
  } else if (machine.live_online) {
    presenceText = machine.lan_paired
      ? `iCloud 兜底 · ${formatTime(machine.last_live_at) || "刚刚"}`
      : `同步于 ${formatTime(machine.last_live_at) || "刚刚"}`;
    presenceClass = "is-online";
  } else {
    presenceText = machine.last_live_at
      ? `离线 · ${formatTime(machine.last_live_at)}`
      : "离线";
    presenceClass = "is-offline";
  }

  const c = machine.counts || {};
  const statChips = [];
  if (c.waiting > 0) {
    statChips.push(`<span class="wb-m-chip is-waiting">${c.waiting} 待确认</span>`);
  }
  if (c.unread > 0) {
    statChips.push(`<span class="wb-m-chip is-unread">${c.unread} 未看</span>`);
  }
  if (c.working > 0) {
    statChips.push(`<span class="wb-m-chip is-working">${c.working} 运行中</span>`);
  }
  if (idleTools.length > 0) {
    statChips.push(`<span class="wb-m-chip is-idle">${idleTools.length} 空闲</span>`);
  }

  let bodyHtml = "";
  if (!isCollapsed) {
    const cardsHtml = activeSessions.length
      ? `<div class="wb-cards-grid">${activeSessions.map(renderSessionCard).join("")}</div>`
      : "";

    const idleHtml = idleTools.length
      ? `<div class="wb-idle-strip ${activeSessions.length ? "has-divider" : ""}">
           <div class="wb-idle-strip-label">
             ${activeSessions.length ? "空闲可用工具" : "暂无活跃会话 · 以下常用工具空闲可用"}
           </div>
           <div class="wb-idle-chips">
             ${idleTools.map((t) => renderIdleToolChip(machine, t)).join("")}
           </div>
         </div>`
      : "";

    const emptyHtml =
      !activeSessions.length && !idleTools.length
        ? `<div class="wb-machine-empty">未勾选常驻工具，点右上角「常用工具」选择要展示的 Agent</div>`
        : "";

    bodyHtml = `<div class="wb-island-body">${cardsHtml}${idleHtml}${emptyHtml}</div>`;
  }

  return `
    <section class="wb-island ${isCollapsed ? "is-collapsed" : ""}" data-wb-machine="${escapeHtml(machine.machine_id)}">
      <button
        type="button"
        class="wb-island-head"
        data-wb-toggle-machine="${escapeHtml(machine.machine_id)}"
        title="${escapeHtml(modelTip)}"
        aria-expanded="${isCollapsed ? "false" : "true"}"
      >
        <span class="wb-chevron" aria-hidden="true">▾</span>
        ${devIcon}
        <span class="wb-island-name">${escapeHtml(machine.machine_name)}</span>
        <span class="wb-presence-tag ${presenceClass}">${escapeHtml(presenceText)}</span>
        <span class="wb-machine-chips">${statChips.join("")}</span>
      </button>
      ${bodyHtml}
    </section>
  `;
}

// The canvas templates contain text leaves and element groups. Match repeated
// cards and islands by ID so that updating a sibling preserves focus and images.
function canvasKey(el) {
  return el.dataset.wbUid || el.dataset.wbMachine || el.dataset.wbOpenTool ||
    el.dataset.wbRemoteOpenTool || el.classList[0] || "";
}

function patchCanvasChildren(parent, template) {
  let cursor = parent.firstElementChild;
  for (const next of Array.from(template.children)) {
    const key = canvasKey(next);
    let current = cursor;
    while (current && (current.tagName !== next.tagName || canvasKey(current) !== key)) {
      current = current.nextElementSibling;
    }
    if (!current) {
      parent.insertBefore(next, cursor);
      continue;
    }
    if (current !== cursor) {
      if (parent.moveBefore) parent.moveBefore(current, cursor);
      else parent.insertBefore(current, cursor);
    }
    cursor = current.nextElementSibling;
    if (current.isEqualNode(next)) continue;
    // A failed device image switches to a local SVG via a runtime CSS class.
    if (current.dataset.deviceType && current.dataset.deviceType === next.dataset.deviceType) continue;
    for (const name of current.getAttributeNames()) {
      if (!next.hasAttribute(name)) current.removeAttribute(name);
    }
    for (const attr of next.attributes) {
      if (current.getAttribute(attr.name) !== attr.value) current.setAttribute(attr.name, attr.value);
    }
    if (next.childElementCount) {
      patchCanvasChildren(current, next);
    } else if (current.childElementCount || current.textContent !== next.textContent) {
      current.textContent = next.textContent;
    }
  }
  while (cursor) {
    const stale = cursor;
    cursor = cursor.nextElementSibling;
    stale.remove();
  }
}

function renderWorkbenchCanvas() {
  const canvas = els.workbenchList?.firstElementChild;
  if (!canvas) return;
  const snap = state.workbench.snapshot;
  const machines = Array.isArray(snap?.machines) ? snap.machines : [];
  const html = machines.length ? machines.map(renderMachineIsland).join("") :
    `<div class="empty-list">${snap ? "暂无可展示的设备与工具，点击右上角「常用工具」配置。" : "正在检测各电脑活跃 Agent 会话…"}</div>`;
  if (html === lastCanvasHtml) return;
  const template = document.createElement("template");
  template.innerHTML = html;
  patchCanvasChildren(canvas, template.content);
  lastCanvasHtml = html;

  if (
    activeHoverKey &&
    briefPopoverEl &&
    !briefPopoverEl.classList.contains("hidden")
  ) {
    const stillEl =
      typeof CSS !== "undefined" && typeof CSS.escape === "function"
        ? els.workbenchList.querySelector(
            `[data-wb-hover-key="${CSS.escape(activeHoverKey)}"]`
          )
        : null;
    if (!stillEl) {
      hideBriefPopover();
    } else {
      const nextText = (
        stillEl.dataset.wbFullText ||
        stillEl.textContent ||
        ""
      ).trim();
      if (!nextText || !isTextOverflowing(stillEl)) {
        hideBriefPopover();
      } else if (nextText !== activeHoverText) {
        activeHoverText = nextText;
        positionBriefPopover(stillEl, nextText);
      }
    }
  }
}

export function renderWorkbench() {
  updateTopbarBadges();
  renderWorkbenchCanvas();
}

export function applyLiveSnapshot(snap) {
  if (!snap || typeof snap !== "object") return;
  const machines = Array.isArray(snap.machines) ? snap.machines : [];
  sessionsByMachine = new Map(machines.map((m) => [m.machine_id, orderMachineSessions(m)]));
  state.workbench.snapshot = snap;
  state.workbench.loading = false;
  if (Array.isArray(snap.favorite_tools)) {
    state.workbenchTools = [...snap.favorite_tools];
  }
  renderWorkbench();
  if (
    els.workbenchToolsModal &&
    !els.workbenchToolsModal.classList.contains("hidden")
  ) {
    renderWorkbenchToolsModal();
  }
}

async function triggerOpenWorkbenchSession(item) {
  if (!item) return;
  if (!item.is_local && item.can_remote_open_lan) {
    try {
      const res = await remoteOpenOnLanPeer({
        machineId: item.machine_id,
        uid: item.uid,
        action: "open_session",
      });
      if (res && res.ok) {
        showToast(res.message || `已在「${item.machine_name}」上直接打开会话`);
        try {
          const snap = await fetchLiveSnapshot({ refresh: true });
          applyLiveSnapshot(snap);
        } catch (_) {}
        return;
      }
      showToast(res?.message || `直连「${item.machine_name}」打开失败`, {
        actionLabel: "复制链接",
        onAction: () =>
          copyText(
            buildCrossMacJumpUrl(item),
            `已复制跨机链接！在「${item.machine_name}」粘贴回车即可打开`
          ),
      });
      return;
    } catch (_) {
      showToast(`无法直连「${item.machine_name}」，可复制跨机链接打开`, {
        actionLabel: "复制链接",
        onAction: () =>
          copyText(
            buildCrossMacJumpUrl(item),
            `已复制跨机链接！在「${item.machine_name}」粘贴回车即可打开`
          ),
      });
      return;
    }
  }
  if (!item.is_local && !canOpenRemoteDirectly(item)) {
    copyText(
      buildCrossMacJumpUrl(item),
      `已复制跨机链接！在「${item.machine_name}」粘贴回车即可打开`
    );
    return;
  }
  if (typeof onOpenSessionCb === "function") {
    await onOpenSessionCb(item);
    try {
      const snap = await fetchLiveSnapshot({ refresh: true });
      applyLiveSnapshot(snap);
    } catch (_) {}
  }
}

async function handleRemoteOpenIdleTool(machineId, machineName, toolId) {
  try {
    const res = await remoteOpenOnLanPeer({
      machineId,
      tool: toolId,
      action: "open_tool",
    });
    showToast(
      res?.message ||
        (res?.ok
          ? `已在「${machineName}」上打开工具`
          : `在「${machineName}」上打开工具失败`)
    );
  } catch (_) {
    showToast(`无法直连「${machineName}」打开该工具`);
  }
}

async function handleMarkDone(uid, updatedAt, title) {
  try {
    const res = await markLiveSessionDone(uid, { updatedAt, undo: false });
    if (res && res.ok && res.snapshot) {
      applyLiveSnapshot(res.snapshot);
      const shortTitle = title ? `「${String(title).slice(0, 18)}」` : "该会话";
      showToast(`已将${shortTitle}标记为已完成`, {
        actionLabel: "撤销",
        duration: 5000,
        onAction: async () => {
          try {
            const undoRes = await markLiveSessionDone(uid, {
              updatedAt,
              undo: true,
            });
            if (undoRes && undoRes.ok && undoRes.snapshot) {
              applyLiveSnapshot(undoRes.snapshot);
              showToast("已恢复到工作台活跃列表");
            }
          } catch (_) {
            showToast("撤销失败，请稍后重试");
          }
        },
      });
    }
  } catch (_) {
    showToast("标记完成失败，请稍后重试");
  }
}

async function handleOpenIdleTool(toolId) {
  try {
    const res = await openLocalToolApp(toolId);
    showToast(res?.message || (res?.ok ? "已打开工具" : "打开工具失败"));
  } catch (_) {
    showToast("打开工具失败，请确认该应用已安装");
  }
}

export function renderWorkbenchToolsModal() {
  if (!els.workbenchToolsGrid) return;
  const allTools = state.toolCatalog?.indexable_tools || [];
  const favSet = new Set(
    Array.isArray(state.workbenchTools) ? state.workbenchTools : DEFAULT_WORKBENCH_TOOLS
  );
  const localMachine = (state.workbench.snapshot?.machines || []).find(
    (m) => m.is_local
  );
  const localToolStateMap = {};
  for (const t of localMachine?.tools || []) {
    localToolStateMap[t.tool] = t;
  }

  if (els.workbenchToolsCount) {
    els.workbenchToolsCount.textContent = `已选 ${favSet.size} / ${allTools.length}`;
  }

  els.workbenchToolsGrid.innerHTML = allTools
    .map((t) => {
      const checked = favSet.has(t.tool);
      const liveInfo = localToolStateMap[t.tool];
      const activeCnt = liveInfo ? (liveInfo.sessions || []).length : 0;
      const metaText = !checked
        ? activeCnt > 0
          ? `未设常驻 · 当前有 ${activeCnt} 个活跃会话`
          : "未设常驻 · 空闲时隐藏"
        : activeCnt > 0
          ? `常驻监控 · 当前 ${activeCnt} 个活跃`
          : "常驻监控 · 空闲时提示可用";
      return `
        <label class="index-tool-card ${checked ? "" : "is-disabled"}" data-wb-fav-tool="${escapeHtml(t.tool)}">
          <div class="index-tool-main">
            ${renderToolLogo(t.tool, "tool-logo-md")}
            <div class="index-tool-info">
              <div class="index-tool-name">${escapeHtml(t.label)}</div>
              <div class="index-tool-meta">${escapeHtml(metaText)}</div>
            </div>
          </div>
          <span class="index-tool-switch">
            <input
              type="checkbox"
              class="index-tool-checkbox"
              data-wb-fav-checkbox="${escapeHtml(t.tool)}"
              ${checked ? "checked" : ""}
              aria-label="常驻显示 ${escapeHtml(t.label)}"
            />
            <span class="index-tool-slider" aria-hidden="true"></span>
          </span>
        </label>
      `;
    })
    .join("");
}

export function openWorkbenchToolsModal() {
  if (!els.workbenchToolsModal) return;
  renderWorkbenchToolsModal();
  els.workbenchToolsModal.classList.remove("hidden");
}

export function closeWorkbenchToolsModal() {
  if (!els.workbenchToolsModal) return;
  els.workbenchToolsModal.classList.add("hidden");
}

function persistFavoriteTools(nextTools) {
  state.workbenchTools = [...nextTools];
  renderWorkbenchToolsModal();
  favoriteSaveQueue = favoriteSaveQueue
    .then(async () => {
      const res = await saveWorkbenchTools(nextTools);
      if (res && res.ok && Array.isArray(res.preferences?.workbench_tools)) {
        state.workbenchTools = [...res.preferences.workbench_tools];
      }
      const snap = await fetchLiveSnapshot({ refresh: true });
      applyLiveSnapshot(snap);
    })
    .catch(() => {
      showToast("保存常用工具配置失败，请重试");
    });
}

export function moveWorkbenchSelection(delta) {
  const visible = getAllActiveSessions(state.workbench.snapshot);
  if (!visible.length) return;
  const curIdx = visible.findIndex((s) => s.uid === state.workbench.selectedUid);
  const nextIdx =
    curIdx < 0
      ? 0
      : Math.max(0, Math.min(visible.length - 1, curIdx + delta));
  state.workbench.selectedUid = visible[nextIdx].uid;
  els.workbenchList
    ?.querySelector(`.wb-session-card[data-wb-uid="${CSS.escape(state.workbench.selectedUid)}"]`)
    ?.scrollIntoView({ block: "nearest" });
}

export function openSelectedWorkbenchSession() {
  const visible = getAllActiveSessions(state.workbench.snapshot);
  const item =
    findSessionInSnapshot(state.workbench.snapshot, state.workbench.selectedUid) ||
    visible[0];
  if (item) {
    triggerOpenWorkbenchSession(item);
  }
}

export async function refreshWorkbenchNow({ silent = false } = {}) {
  const btn = els.refreshWorkbenchBtn;
  if (btn && !silent) {
    btn.classList.add("is-refreshing");
  }
  try {
    const snap = await fetchLiveSnapshot({ refresh: true });
    applyLiveSnapshot(snap);
    if (!silent) {
      showToast("工作台实时状态已刷新");
    }
  } catch (_) {
    if (!silent) {
      showToast("刷新工作台失败，请稍后重试");
    }
  } finally {
    if (btn && !silent) {
      setTimeout(() => btn.classList.remove("is-refreshing"), 280);
    }
  }
}

function startFallbackPolling() {
  if (fallbackPollTimer) return;
  fallbackPollTimer = setInterval(async () => {
    if (state.workbench.sseConnected) return;
    try {
      const snap = await fetchLiveSnapshot({ refresh: false });
      applyLiveSnapshot(snap);
    } catch (_) {}
  }, 5000);
}

function connectLiveStream() {
  if (typeof EventSource === "undefined") {
    startFallbackPolling();
    return;
  }
  if (eventSource) {
    try {
      eventSource.close();
    } catch (_) {}
    eventSource = null;
  }
  try {
    const es = new EventSource("/api/live/stream");
    eventSource = es;

    es.onopen = () => {
      state.workbench.sseConnected = true;
      updateTopbarBadges();
    };

    es.addEventListener("snapshot", (ev) => {
      state.workbench.sseConnected = true;
      try {
        const snap = JSON.parse(ev.data);
        applyLiveSnapshot(snap);
      } catch (_) {}
    });

    es.onerror = () => {
      state.workbench.sseConnected = false;
      updateTopbarBadges();
      startFallbackPolling();
      if (es.readyState === EventSource.CLOSED) {
        clearTimeout(reconnectTimer);
        reconnectTimer = setTimeout(connectLiveStream, 4000);
      }
    };
  } catch (_) {
    startFallbackPolling();
  }
}

export function bindWorkbenchEvents({
  onOpenSession,
  onOpenLanSettings,
} = {}) {
  onOpenSessionCb = onOpenSession || null;
  onOpenLanSettingsCb = onOpenLanSettings || null;

  if (els.workbenchSyncChip) {
    els.workbenchSyncChip.addEventListener("click", () => {
      if (typeof onOpenLanSettingsCb === "function") {
        onOpenLanSettingsCb();
      }
    });
  }

  if (els.workbenchList) {
    els.workbenchList.addEventListener("mouseover", (e) => {
      const target = e.target.closest("[data-wb-hover-full]");
      if (!target) return;
      const key = target.dataset.wbHoverKey || "";
      const fullText = (
        target.dataset.wbFullText ||
        target.textContent ||
        ""
      ).trim();
      if (!fullText || !isTextOverflowing(target)) {
        if (activeHoverKey === key) hideBriefPopover();
        return;
      }
      clearTimeout(briefHoverHideTimer);
      if (
        activeHoverKey === key &&
        briefPopoverEl &&
        !briefPopoverEl.classList.contains("hidden")
      ) {
        return;
      }
      clearTimeout(briefHoverShowTimer);
      const delay =
        briefPopoverEl && !briefPopoverEl.classList.contains("hidden")
          ? 30
          : 100;
      briefHoverShowTimer = setTimeout(() => {
        if (!target.isConnected) return;
        activeHoverKey = key;
        activeHoverText = fullText;
        positionBriefPopover(target, fullText);
      }, delay);
    });

    els.workbenchList.addEventListener("mouseout", (e) => {
      const target = e.target.closest("[data-wb-hover-full]");
      if (!target) return;
      const related = e.relatedTarget;
      if (
        related &&
        (target.contains(related) || briefPopoverEl?.contains(related))
      ) {
        return;
      }
      scheduleHideBriefPopover(120);
    });

    els.workbenchList.addEventListener(
      "scroll",
      () => {
        hideBriefPopover();
      },
      { passive: true }
    );

    els.workbenchList.addEventListener("click", (e) => {
      hideBriefPopover();
      const doneBtn = e.target.closest("button[data-wb-done-uid]");
      if (doneBtn) {
        e.stopPropagation();
        const uid = doneBtn.dataset.wbDoneUid;
        const ts = Number(doneBtn.dataset.wbDoneTs || 0);
        const item = findSessionInSnapshot(state.workbench.snapshot, uid);
        handleMarkDone(uid, ts, item?.title || "");
        return;
      }

      const openSessionBtn = e.target.closest("button[data-wb-open-uid]");
      if (openSessionBtn) {
        e.stopPropagation();
        const uid = openSessionBtn.dataset.wbOpenUid;
        const item = findSessionInSnapshot(state.workbench.snapshot, uid);
        if (item) {
          state.workbench.selectedUid = uid;
          triggerOpenWorkbenchSession(item);
        }
        return;
      }

      const toggleSubsBtn = e.target.closest("button[data-wb-toggle-subs]");
      if (toggleSubsBtn) {
        e.stopPropagation();
        const uid = toggleSubsBtn.dataset.wbToggleSubs;
        if (uid) {
          state.workbench.expandedSubagents[uid] =
            !state.workbench.expandedSubagents[uid];
          renderWorkbenchCanvas();
        }
        return;
      }

      const openToolBtn = e.target.closest("button[data-wb-open-tool]");
      if (openToolBtn) {
        e.stopPropagation();
        handleOpenIdleTool(openToolBtn.dataset.wbOpenTool);
        return;
      }

      const remoteOpenToolBtn = e.target.closest("button[data-wb-remote-open-tool]");
      if (remoteOpenToolBtn) {
        e.stopPropagation();
        handleRemoteOpenIdleTool(
          remoteOpenToolBtn.dataset.wbMachineId,
          remoteOpenToolBtn.dataset.wbMachineName || "对方电脑",
          remoteOpenToolBtn.dataset.wbRemoteOpenTool
        );
        return;
      }

      const toggleMachineBtn = e.target.closest("button[data-wb-toggle-machine]");
      if (toggleMachineBtn) {
        const mid = toggleMachineBtn.dataset.wbToggleMachine;
        if (mid) {
          state.workbench.collapsedMachines[mid] =
            !state.workbench.collapsedMachines[mid];
          saveCollapsedMachines();
          renderWorkbenchCanvas();
        }
      }
    });

    els.workbenchList.addEventListener("dblclick", (e) => {
      if (e.target.closest("button")) return;
      const card = e.target.closest(".wb-session-card[data-wb-uid]");
      if (!card) return;
      const item = findSessionInSnapshot(state.workbench.snapshot, card.dataset.wbUid);
      if (item) {
        triggerOpenWorkbenchSession(item);
      }
    });
  }

  if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
    window.addEventListener("blur", hideBriefPopover);
    window.addEventListener("resize", hideBriefPopover);
    window.addEventListener("keydown", (e) => {
      if (e.key === "Escape") hideBriefPopover();
    });
  }

  if (els.openWorkbenchToolsBtn) {
    els.openWorkbenchToolsBtn.addEventListener("click", () => {
      openWorkbenchToolsModal();
    });
  }

  if (els.refreshWorkbenchBtn) {
    els.refreshWorkbenchBtn.addEventListener("click", () => {
      refreshWorkbenchNow({ silent: false });
    });
  }

  if (els.closeWorkbenchToolsModalBtn) {
    els.closeWorkbenchToolsModalBtn.addEventListener("click", closeWorkbenchToolsModal);
  }
  if (els.doneWorkbenchToolsModalBtn) {
    els.doneWorkbenchToolsModalBtn.addEventListener("click", closeWorkbenchToolsModal);
  }
  if (els.workbenchToolsModal) {
    els.workbenchToolsModal.addEventListener("click", (e) => {
      if (e.target === els.workbenchToolsModal) closeWorkbenchToolsModal();
    });
  }

  if (els.resetWorkbenchToolsBtn) {
    els.resetWorkbenchToolsBtn.addEventListener("click", () => {
      persistFavoriteTools([...DEFAULT_WORKBENCH_TOOLS]);
      showToast("已恢复默认常用工具");
    });
  }

  if (els.workbenchToolsGrid) {
    els.workbenchToolsGrid.addEventListener("change", (e) => {
      const cb = e.target.closest("input[data-wb-fav-checkbox]");
      if (!cb) return;
      const toolId = cb.dataset.wbFavCheckbox;
      if (!toolId) return;
      const cur = Array.isArray(state.workbenchTools)
        ? [...state.workbenchTools]
        : [...DEFAULT_WORKBENCH_TOOLS];
      let next;
      if (cb.checked) {
        next = cur.includes(toolId) ? cur : [...cur, toolId];
      } else {
        next = cur.filter((id) => id !== toolId);
      }
      persistFavoriteTools(next);
    });
  }
}

export async function initWorkbench() {
  try {
    const snap = await fetchLiveSnapshot({ refresh: false });
    applyLiveSnapshot(snap);
  } catch (_) {
    renderWorkbench();
  }
  connectLiveStream();

  if (!durationTickTimer) {
    durationTickTimer = setInterval(() => {
      if (state.activeTab === "workbench" && state.workbench.snapshot) {
        renderWorkbenchCanvas();
      }
    }, 30000);
  }
}
