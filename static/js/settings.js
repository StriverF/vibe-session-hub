import { saveDisabledIndexTools, syncNow } from "./api.js";
import { els, state } from "./state.js";
import { renderAppearanceOptions } from "./theme.js";
import { escapeHtml, formatTime, renderToolLogo, showToast } from "./utils.js";

let configVersion = 0;
let persistedConfigVersion = 0;
let syncedConfigVersion = 0;
let lastPersistedDisabledTools = [];
let saveLoopPromise = null;
let onAfterSyncCallback = null;
let onRefreshFacetsCallback = null;
let onOpenLanTabCallback = null;

function syncDirtyFlag() {
  state.indexConfigDirty = configVersion !== syncedConfigVersion;
}

export function syncPersistedDisabledToolsFromServer(serverDisabledTools) {
  const normalized = Array.isArray(serverDisabledTools)
    ? [...serverDisabledTools]
    : [];
  lastPersistedDisabledTools = normalized;
  if (saveLoopPromise || persistedConfigVersion < configVersion) {
    return;
  }
  state.disabledIndexTools = [...normalized];
}

function formatIcloudStatusLine(facets, syncConfig) {
  const status = facets?.icloud_status || "";
  const access = facets?.icloud_access || "";
  const bridgeSec = Number(syncConfig?.icloud_bridge_interval_sec || 60);
  if (status === "synced") {
    return "iCloud Drive 多机同步已开启";
  }
  if (status === "synced_via_app") {
    return `iCloud Drive 应用桥接同步已开启（每 ${bridgeSec} 秒同步远端分片）`;
  }
  if (status === "local_fallback") {
    return "iCloud 权限受限，当前仅同步本机（打开桌面客户端可自动桥接）";
  }
  if (status === "local_only" || access === "disabled") {
    return "仅本地索引模式（未启用 iCloud 多机同步）";
  }
  return "正在检测同步状态…";
}

function getIndexableTools() {
  const catalogList = state.toolCatalog?.indexable_tools;
  if (Array.isArray(catalogList) && catalogList.length) {
    return catalogList;
  }
  return [];
}

function renderSettingsTabState(enabledCount) {
  const activeTab =
    state.settingsTab === "theme"
      ? "theme"
      : state.settingsTab === "lan"
        ? "lan"
        : "index";
  if (els.settingsTabs) {
    for (const btn of els.settingsTabs.querySelectorAll("button[data-settings-tab]")) {
      const isSelected = btn.dataset.settingsTab === activeTab;
      btn.classList.toggle("active", isSelected);
      btn.setAttribute("aria-selected", isSelected ? "true" : "false");
    }
  }
  if (els.settingsPanelIndex) {
    els.settingsPanelIndex.classList.toggle("hidden", activeTab !== "index");
  }
  if (els.settingsPanelLan) {
    els.settingsPanelLan.classList.toggle("hidden", activeTab !== "lan");
  }
  if (els.settingsPanelTheme) {
    els.settingsPanelTheme.classList.toggle("hidden", activeTab !== "theme");
  }
  if (els.settingsIndexTabDot) {
    els.settingsIndexTabDot.classList.toggle(
      "hidden",
      !state.indexConfigDirty || state.isSyncing
    );
  }
  if (els.settingsFooterNote) {
    if (activeTab === "theme") {
      els.settingsFooterNote.textContent = "配色方案实时生效，并自动保存至本机偏好";
    } else if (activeTab === "lan") {
      els.settingsFooterNote.textContent =
        "配对凭证以 0600 权限仅存本机；局域网不可达时自动回退 iCloud 同步";
    } else {
      els.settingsFooterNote.textContent =
        enabledCount === 0
          ? "已暂停全部本机工具索引，仅保留跨设备与手动关联会话"
          : "仅影响本机本地采集，跨设备与手动关联会话不受影响";
    }
  }
}

export function setSettingsTab(tab) {
  state.settingsTab =
    tab === "theme" ? "theme" : tab === "lan" ? "lan" : "index";
  renderSettingsModal();
  if (state.settingsTab === "lan" && typeof onOpenLanTabCallback === "function") {
    Promise.resolve(onOpenLanTabCallback()).catch(() => {});
  }
}

export function renderSettingsModal() {
  const syncCfg = state.syncConfig || {};
  const intervalSec = Number(syncCfg.interval_sec || 90);
  const totalSessions = Number(state.facets?.total ?? 0);
  const localTotal = Number(state.facets?.local_total ?? 0);
  const lastSyncAt = Number(syncCfg.last_sync_at || state.facets?.last_sync_at || 0);
  const lastElapsedMs = Number(
    syncCfg.last_sync_elapsed_ms || state.facets?.last_sync_elapsed_ms || 0
  );

  if (els.settingsAutoSyncBadge) {
    els.settingsAutoSyncBadge.textContent = `每 ${intervalSec} 秒自动同步`;
  }

  if (els.settingsSyncSummary) {
    const lastSyncText = lastSyncAt
      ? `上次同步 ${formatTime(lastSyncAt)}${lastElapsedMs > 0 ? ` (${lastElapsedMs}ms)` : ""}`
      : "服务启动时已完成初始索引";
    els.settingsSyncSummary.textContent = `共索引 ${totalSessions} 条会话（本机 ${localTotal} 条）· ${lastSyncText}`;
  }

  if (els.settingsIcloudStatus) {
    els.settingsIcloudStatus.textContent = formatIcloudStatusLine(state.facets, syncCfg);
  }

  if (els.settingsSyncVisual) {
    els.settingsSyncVisual.classList.toggle("is-syncing", state.isSyncing);
  }
  if (els.settingsSyncIndicator) {
    els.settingsSyncIndicator.classList.toggle("hidden", !state.isSyncing);
  }
  if (els.syncNowBtn) {
    els.syncNowBtn.disabled = state.isSyncing;
    els.syncNowBtn.classList.toggle("is-syncing", state.isSyncing);
  }
  if (els.syncNowBtnLabel) {
    if (state.isSyncing) {
      els.syncNowBtnLabel.textContent = "同步中…";
    } else if (state.indexConfigDirty) {
      els.syncNowBtnLabel.textContent = "同步并应用";
    } else {
      els.syncNowBtnLabel.textContent = "立即同步索引";
    }
  }

  if (els.settingsPendingNotice) {
    els.settingsPendingNotice.classList.toggle(
      "hidden",
      !state.indexConfigDirty || state.isSyncing
    );
  }

  const tools = getIndexableTools();
  const disabledSet = new Set(
    Array.isArray(state.disabledIndexTools) ? state.disabledIndexTools : []
  );
  const localToolCounts = state.facets?.local_tool_counts || {};
  const enabledCount = tools.filter((t) => !disabledSet.has(t.tool)).length;

  if (els.settingsEnabledCount) {
    els.settingsEnabledCount.textContent = `已启用 ${enabledCount} / ${tools.length}`;
  }
  if (els.enableAllIndexToolsBtn) {
    els.enableAllIndexToolsBtn.classList.toggle("hidden", disabledSet.size === 0);
  }

  if (els.indexToolsGrid) {
    els.indexToolsGrid.innerHTML = tools
      .map((t) => {
        const enabled = !disabledSet.has(t.tool);
        const localCount = Number(localToolCounts[t.tool] || 0);
        let statusText = "已开启 · 本机暂无会话";
        if (!enabled) {
          statusText = "已暂停本地索引";
        } else if (localCount > 0) {
          statusText = `本机已索引 ${localCount} 条`;
        }
        return `
          <label class="index-tool-card ${enabled ? "" : "is-disabled"}" data-index-tool="${escapeHtml(t.tool)}">
            <div class="index-tool-main">
              ${renderToolLogo(t.tool, "tool-logo-md")}
              <div class="index-tool-info">
                <div class="index-tool-name">${escapeHtml(t.label)}</div>
                <div class="index-tool-meta">${escapeHtml(statusText)}</div>
              </div>
            </div>
            <span class="index-tool-switch">
              <input
                type="checkbox"
                class="index-tool-checkbox"
                data-index-tool="${escapeHtml(t.tool)}"
                ${enabled ? "checked" : ""}
                aria-label="索引 ${escapeHtml(t.label)}"
              />
              <span class="index-tool-slider" aria-hidden="true"></span>
            </span>
          </label>
        `;
      })
      .join("");
  }

  renderAppearanceOptions();
  renderSettingsTabState(enabledCount);
}

async function flushDisabledToolSaves() {
  let lastSaveSucceeded = true;
  while (persistedConfigVersion < configVersion) {
    const targetVersion = configVersion;
    const snapshot = Array.isArray(state.disabledIndexTools)
      ? [...state.disabledIndexTools]
      : [];
    try {
      const res = await saveDisabledIndexTools(snapshot);
      if (
        res &&
        res.ok &&
        Array.isArray(res.preferences?.disabled_index_tools)
      ) {
        lastPersistedDisabledTools = [...res.preferences.disabled_index_tools];
        persistedConfigVersion = targetVersion;
        lastSaveSucceeded = true;
        if (configVersion === targetVersion) {
          state.disabledIndexTools = [...lastPersistedDisabledTools];
        }
        syncDirtyFlag();
        renderSettingsModal();
      } else {
        throw new Error((res && res.error) || "save_failed");
      }
    } catch (_) {
      lastSaveSucceeded = false;
      if (configVersion === targetVersion) {
        state.disabledIndexTools = [...lastPersistedDisabledTools];
        configVersion = persistedConfigVersion;
        syncDirtyFlag();
        showToast("保存索引设置失败，请稍后重试");
        renderSettingsModal();
        break;
      }
    }
  }
  return lastSaveSucceeded;
}

function ensureDisabledToolSavesFlushed() {
  if (!saveLoopPromise && persistedConfigVersion < configVersion) {
    saveLoopPromise = flushDisabledToolSaves().finally(() => {
      saveLoopPromise = null;
    });
  }
  return saveLoopPromise || Promise.resolve(true);
}

export async function runManualSync({ reason = "manual" } = {}) {
  if (state.isSyncing) return null;
  state.isSyncing = true;
  renderSettingsModal();

  let syncSucceeded = false;
  try {
    while (persistedConfigVersion < configVersion || saveLoopPromise) {
      const savedOk = await ensureDisabledToolSavesFlushed();
      if (!savedOk && persistedConfigVersion === configVersion) {
        if (reason === "config" && syncedConfigVersion === persistedConfigVersion) {
          return null;
        }
        break;
      }
    }
    if (reason === "config" && syncedConfigVersion === persistedConfigVersion) {
      return null;
    }

    const syncStartVersion = persistedConfigVersion;
    const info = await syncNow({ force_local: true });
    if (info && info.ok !== false) {
      syncSucceeded = true;
      syncedConfigVersion = syncStartVersion;
      syncDirtyFlag();
      if (info.last_sync_at) {
        state.syncConfig = {
          ...(state.syncConfig || {}),
          last_sync_at: info.last_sync_at,
          last_sync_elapsed_ms: info.elapsed_ms ?? 0,
        };
      }
      if (onAfterSyncCallback) {
        await onAfterSyncCallback();
      }
      const prefix = reason === "config" ? "已按新索引配置完成同步" : "同步完成";
      showToast(`${prefix}：共索引 ${info.total_sessions} 条会话 (${info.elapsed_ms}ms)`);
      return info;
    }
    showToast((info && info.error) || "同步索引失败，请稍后重试");
    return null;
  } catch (_) {
    showToast("同步索引失败，请检查本地服务状态");
    return null;
  } finally {
    state.isSyncing = false;
    renderSettingsModal();
    if (
      syncSucceeded &&
      state.indexConfigDirty &&
      els.settingsModal &&
      els.settingsModal.classList.contains("hidden")
    ) {
      runManualSync({ reason: "config" });
    }
  }
}

function persistDisabledTools(nextDisabled) {
  state.disabledIndexTools = [...nextDisabled];
  configVersion += 1;
  syncDirtyFlag();
  renderSettingsModal();
  return ensureDisabledToolSavesFlushed();
}

export async function toggleIndexTool(toolId, enabled) {
  if (!toolId) return;
  const prev = Array.isArray(state.disabledIndexTools) ? [...state.disabledIndexTools] : [];
  const nextSet = new Set(prev);
  if (enabled) {
    nextSet.delete(toolId);
  } else {
    nextSet.add(toolId);
  }
  const canonicalOrder = getIndexableTools().map((t) => t.tool);
  const next = canonicalOrder.filter((id) => nextSet.has(id));
  await persistDisabledTools(next);
}

export async function enableAllIndexTools() {
  const prev = Array.isArray(state.disabledIndexTools) ? [...state.disabledIndexTools] : [];
  if (!prev.length) return;
  await persistDisabledTools([]);
}

export function openSettingsModal(initialTab = null) {
  if (!els.settingsModal) return;
  if (initialTab === "index" || initialTab === "lan" || initialTab === "theme") {
    state.settingsTab = initialTab;
  }
  renderSettingsModal();
  els.settingsModal.classList.remove("hidden");
  if (state.settingsTab === "lan" && typeof onOpenLanTabCallback === "function") {
    Promise.resolve(onOpenLanTabCallback()).catch(() => {});
  }
  if (onRefreshFacetsCallback && !state.isSyncing) {
    Promise.resolve(onRefreshFacetsCallback()).catch(() => {});
  }
}

export function closeSettingsModal() {
  if (!els.settingsModal || els.settingsModal.classList.contains("hidden")) return;
  els.settingsModal.classList.add("hidden");
  if (state.indexConfigDirty && !state.isSyncing) {
    runManualSync({ reason: "config" });
  }
}

export function bindSettingsEvents({
  onAfterSync,
  onRefreshFacets,
  onOpenLanTab,
} = {}) {
  onAfterSyncCallback = onAfterSync || null;
  onRefreshFacetsCallback = onRefreshFacets || null;
  onOpenLanTabCallback = onOpenLanTab || null;

  if (els.openSettingsModalBtn) {
    els.openSettingsModalBtn.addEventListener("click", () => openSettingsModal());
  }
  if (els.closeSettingsModalBtn) {
    els.closeSettingsModalBtn.addEventListener("click", closeSettingsModal);
  }
  if (els.doneSettingsModalBtn) {
    els.doneSettingsModalBtn.addEventListener("click", closeSettingsModal);
  }
  if (els.settingsModal) {
    els.settingsModal.addEventListener("click", (e) => {
      if (e.target === els.settingsModal) closeSettingsModal();
    });
  }
  if (els.settingsTabs) {
    els.settingsTabs.addEventListener("click", (e) => {
      const btn = e.target.closest("button[data-settings-tab]");
      if (!btn) return;
      setSettingsTab(btn.dataset.settingsTab);
    });
  }
  if (els.syncNowBtn) {
    els.syncNowBtn.addEventListener("click", () => {
      runManualSync({ reason: "manual" });
    });
  }
  if (els.enableAllIndexToolsBtn) {
    els.enableAllIndexToolsBtn.addEventListener("click", () => {
      enableAllIndexTools();
    });
  }
  if (els.indexToolsGrid) {
    els.indexToolsGrid.addEventListener("change", (e) => {
      const input = e.target.closest("input.index-tool-checkbox");
      if (!input) return;
      toggleIndexTool(input.dataset.indexTool, input.checked);
    });
  }
}
