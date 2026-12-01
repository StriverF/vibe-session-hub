import {
  copyText,
  discoverLanPeers,
  fetchLanStatus,
  generateLanPairingCode,
  pairLanPeer,
  saveLanConfig,
  unpairLanPeer,
} from "./api.js";
import { renderDeviceIcon } from "./device-icons.js";
import { els, state } from "./state.js";
import { escapeHtml, formatTime, showToast } from "./utils.js";

let countdownTimer = null;
let onLanChangedCallback = null;

function formatCodeSpaced(code) {
  const s = String(code || "").trim();
  if (s.length === 6) return `${s.slice(0, 3)} ${s.slice(3)}`;
  return s || "------";
}

function updatePairingCountdown() {
  const active = state.lan.status?.active_pairing_code;
  if (!active || !active.code || !active.expires_at) {
    if (els.lanCodeDisplay) els.lanCodeDisplay.classList.add("hidden");
    return;
  }
  const remainSec = Math.max(0, Math.ceil((active.expires_at - Date.now()) / 1000));
  if (remainSec <= 0) {
    if (state.lan.status) state.lan.status.active_pairing_code = null;
    if (els.lanCodeDisplay) els.lanCodeDisplay.classList.add("hidden");
    return;
  }
  if (els.lanCodeDisplay) els.lanCodeDisplay.classList.remove("hidden");
  if (els.lanCodeDigits) els.lanCodeDigits.textContent = formatCodeSpaced(active.code);
  if (els.lanCodeCountdown) els.lanCodeCountdown.textContent = `有效 ${remainSec}s`;
}

function ensureCountdownTicker() {
  if (countdownTimer) return;
  countdownTimer = setInterval(() => {
    if (
      els.settingsModal &&
      !els.settingsModal.classList.contains("hidden") &&
      state.settingsTab === "lan"
    ) {
      updatePairingCountdown();
    }
  }, 1000);
}

export function renderLanPanel() {
  const st = state.lan.status;
  const localOnly = Boolean(st?.local_only);
  const enabled = Boolean(st?.enabled) && !localOnly;
  const running = Boolean(st?.running);
  const port = Number(st?.port || 17385);
  const peers = Array.isArray(st?.peers) ? st.peers : [];
  const connectedCnt = Number(st?.connected_count || 0);

  if (els.settingsLanTabDot) {
    els.settingsLanTabDot.classList.toggle("hidden", connectedCnt <= 0);
  }
  if (els.lanLocalOnlyBanner) {
    els.lanLocalOnlyBanner.classList.toggle("hidden", !localOnly);
  }
  if (els.lanEnableToggle) {
    els.lanEnableToggle.checked = enabled;
    els.lanEnableToggle.disabled = localOnly || state.lan.savingConfig;
  }
  if (els.lanPortInput && document.activeElement !== els.lanPortInput) {
    els.lanPortInput.value = String(port);
    els.lanPortInput.disabled = localOnly || state.lan.savingConfig;
  }
  if (els.lanSavePortBtn) {
    els.lanSavePortBtn.disabled = localOnly || state.lan.savingConfig;
  }
  if (els.lanGenCodeBtn) {
    els.lanGenCodeBtn.disabled = localOnly || state.lan.savingConfig;
  }
  if (els.lanDiscoverBtn) {
    els.lanDiscoverBtn.disabled = localOnly || state.lan.discovering;
    els.lanDiscoverBtn.textContent = state.lan.discovering
      ? "正在扫描…"
      : "扫描局域网设备";
  }
  if (els.lanPairSubmitBtn) {
    els.lanPairSubmitBtn.disabled = localOnly || state.lan.pairing;
    els.lanPairSubmitBtn.textContent = state.lan.pairing ? "配对中…" : "立即配对";
  }

  if (els.lanRunStatusBadge) {
    els.lanRunStatusBadge.classList.remove("is-running", "is-error", "is-off");
    if (localOnly) {
      els.lanRunStatusBadge.textContent = "仅本地已禁用";
      els.lanRunStatusBadge.classList.add("is-off");
    } else if (st?.bind_error) {
      els.lanRunStatusBadge.textContent = "端口监听失败";
      els.lanRunStatusBadge.classList.add("is-error");
    } else if (running && connectedCnt > 0) {
      els.lanRunStatusBadge.textContent = `直连中 · ${connectedCnt} 台在线`;
      els.lanRunStatusBadge.classList.add("is-running");
    } else if (running) {
      els.lanRunStatusBadge.textContent = `监听中 :${port}`;
      els.lanRunStatusBadge.classList.add("is-running");
    } else {
      els.lanRunStatusBadge.textContent = "未启用";
      els.lanRunStatusBadge.classList.add("is-off");
    }
  }

  if (els.lanLocalAddrList) {
    const addrs = Array.isArray(st?.local_addresses) ? st.local_addresses : [];
    if (localOnly) {
      els.lanLocalAddrList.innerHTML = `<span class="lan-addr-hint">仅本地模式下不暴露局域网地址</span>`;
    } else if (!addrs.length) {
      els.lanLocalAddrList.innerHTML = `<span class="lan-addr-hint">未检测到局域网 IP（端口 :${port}）</span>`;
    } else {
      els.lanLocalAddrList.innerHTML = addrs
        .slice(0, 2)
        .map((addr) => {
          const ep = `${addr}:${port}`;
          return `<button type="button" class="lan-addr-chip" data-lan-copy-addr="${escapeHtml(ep)}" title="点击复制本机直连地址">
            <span>${escapeHtml(ep)}</span>
            <span class="lan-addr-copy">复制</span>
          </button>`;
        })
        .join("");
    }
  }

  updatePairingCountdown();

  if (els.lanDiscoveredList) {
    const found = Array.isArray(state.lan.discovered) ? state.lan.discovered : [];
    if (!found.length) {
      els.lanDiscoveredList.classList.add("hidden");
      els.lanDiscoveredList.innerHTML = "";
    } else {
      els.lanDiscoveredList.classList.remove("hidden");
      els.lanDiscoveredList.innerHTML = found
        .map((d) => {
          const icon = renderDeviceIcon(
            d.machine_type,
            d.machine_name,
            "device-icon-xs",
            { machineId: d.machine_id }
          );
          return `<button
            type="button"
            class="lan-discovered-item"
            data-lan-pick-host="${escapeHtml(d.host)}"
            data-lan-pick-port="${Number(d.port || 17385)}"
          >
            ${icon}
            <span class="lan-disc-name">${escapeHtml(d.machine_name)}</span>
            <span class="lan-disc-ep">${escapeHtml(d.host)}:${Number(d.port || 17385)}</span>
            <span class="lan-disc-cta">${d.already_paired ? "已配对" : "填入"}</span>
          </button>`;
        })
        .join("");
    }
  }

  if (els.lanPeersCount) {
    els.lanPeersCount.textContent = `${peers.length} 台`;
  }

  if (els.lanPeersList) {
    if (!peers.length) {
      els.lanPeersList.innerHTML = `<div class="lan-peers-empty">暂未配对其他电脑。在两台电脑开启双机直连后，任选一台生成 6 位配对码并在另一台输入即可完成双向配对。</div>`;
    } else {
      els.lanPeersList.innerHTML = peers
        .map((p) => {
          const icon = renderDeviceIcon(
            p.machine_type,
            p.machine_name,
            "device-icon-sm",
            { machineId: p.machine_id }
          );
          const statusBadge = p.connected
            ? `<span class="lan-peer-state is-online">⚡ 局域网直连在线</span>`
            : `<span class="lan-peer-state is-offline">离线 · 已自动使用 iCloud 兜底</span>`;
          const lastText = p.last_seen_at
            ? `最近通信 ${formatTime(p.last_seen_at)}`
            : `配对于 ${formatTime(p.paired_at) || "刚刚"}`;
          return `
            <div class="lan-peer-row">
              <div class="lan-peer-left">
                ${icon}
                <div class="lan-peer-info">
                  <div class="lan-peer-title-row">
                    <span class="lan-peer-name">${escapeHtml(p.machine_name)}</span>
                    ${statusBadge}
                  </div>
                  <div class="lan-peer-meta">
                    <span>${escapeHtml(p.host)}:${Number(p.port)}</span>
                    <span>·</span>
                    <span>${escapeHtml(lastText)}</span>
                  </div>
                </div>
              </div>
              <button
                type="button"
                class="btn btn-ghost btn-xs lan-unpair-btn"
                data-lan-unpair="${escapeHtml(p.machine_id)}"
                data-lan-name="${escapeHtml(p.machine_name)}"
              >取消配对</button>
            </div>
          `;
        })
        .join("");
    }
  }
}

export async function loadLanStatus({ silent = true } = {}) {
  try {
    const data = await fetchLanStatus();
    if (data && data.ok) {
      state.lan.status = data;
      renderLanPanel();
      if (!silent) showToast("双机直连状态已刷新");
    }
  } catch (_) {
    if (!silent) showToast("读取双机直连状态失败");
  }
}

export function bindLanPeerEvents({ onLanChanged } = {}) {
  onLanChangedCallback = onLanChanged || null;
  ensureCountdownTicker();

  if (els.lanEnableToggle) {
    els.lanEnableToggle.addEventListener("change", async () => {
      state.lan.savingConfig = true;
      renderLanPanel();
      try {
        const res = await saveLanConfig({
          enabled: els.lanEnableToggle.checked,
          port: els.lanPortInput?.value,
        });
        if (res?.status) state.lan.status = res.status;
        if (res?.ok) {
          showToast(
            els.lanEnableToggle.checked
              ? "已开启局域网双机直连服务"
              : "已关闭局域网双机直连（将继续使用 iCloud 同步）"
          );
          if (onLanChangedCallback) await onLanChangedCallback();
        } else {
          showToast(res?.error || "切换双机直连状态失败");
        }
      } catch (_) {
        showToast("保存双机直连设置失败");
      } finally {
        state.lan.savingConfig = false;
        renderLanPanel();
      }
    });
  }

  if (els.lanSavePortBtn) {
    els.lanSavePortBtn.addEventListener("click", async () => {
      const port = Number(els.lanPortInput?.value || 0);
      if (!port || port < 1 || port > 65535) {
        showToast("请输入有效的端口号（1–65535）");
        return;
      }
      state.lan.savingConfig = true;
      renderLanPanel();
      try {
        const res = await saveLanConfig({ port });
        if (res?.status) state.lan.status = res.status;
        if (res?.ok) {
          showToast(`双机直连端口已更新为 ${port}`);
          if (onLanChangedCallback) await onLanChangedCallback();
        } else {
          showToast(res?.error || "更新端口失败");
        }
      } catch (_) {
        showToast("更新端口失败");
      } finally {
        state.lan.savingConfig = false;
        renderLanPanel();
      }
    });
  }

  if (els.lanLocalAddrList) {
    els.lanLocalAddrList.addEventListener("click", (e) => {
      const btn = e.target.closest("button[data-lan-copy-addr]");
      if (!btn) return;
      copyText(btn.dataset.lanCopyAddr, `已复制直连地址 ${btn.dataset.lanCopyAddr}`);
    });
  }

  if (els.lanGenCodeBtn) {
    els.lanGenCodeBtn.addEventListener("click", async () => {
      try {
        const res = await generateLanPairingCode();
        if (res && res.ok) {
          await loadLanStatus({ silent: true });
          showToast(`已生成 6 位配对码（3 分钟内单次有效）`);
        } else {
          showToast(res?.error || "生成配对码失败");
        }
      } catch (_) {
        showToast("生成配对码失败");
      }
    });
  }

  if (els.lanDiscoverBtn) {
    els.lanDiscoverBtn.addEventListener("click", async () => {
      if (state.lan.discovering) return;
      state.lan.discovering = true;
      renderLanPanel();
      try {
        const res = await discoverLanPeers();
        state.lan.discovered = Array.isArray(res?.discovered) ? res.discovered : [];
        if (!state.lan.discovered.length) {
          showToast("暂未自动发现其他设备，请确认对方已开启双机直连或直接填写对方 IP");
        } else {
          showToast(`发现 ${state.lan.discovered.length} 台局域网设备，点击即可自动填入`);
        }
      } catch (_) {
        showToast("扫描局域网设备失败");
      } finally {
        state.lan.discovering = false;
        renderLanPanel();
      }
    });
  }

  if (els.lanDiscoveredList) {
    els.lanDiscoveredList.addEventListener("click", (e) => {
      const btn = e.target.closest("button[data-lan-pick-host]");
      if (!btn) return;
      if (els.lanPairHost) els.lanPairHost.value = btn.dataset.lanPickHost || "";
      if (els.lanPairPort) els.lanPairPort.value = btn.dataset.lanPickPort || "17385";
      if (els.lanPairCode) els.lanPairCode.focus();
    });
  }

  if (els.lanPairForm) {
    els.lanPairForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      if (state.lan.pairing) return;
      const host = els.lanPairHost?.value?.trim() || "";
      const port = els.lanPairPort?.value?.trim() || "17385";
      const code = els.lanPairCode?.value?.trim() || "";
      if (!host) {
        showToast("请输入对方电脑的局域网 IP 或主机名");
        els.lanPairHost?.focus();
        return;
      }
      if (!/^\d{6}$/.test(code.replace(/\s+/g, ""))) {
        showToast("请输入对方显示的 6 位数字配对码");
        els.lanPairCode?.focus();
        return;
      }
      state.lan.pairing = true;
      renderLanPanel();
      try {
        const res = await pairLanPeer({ host, port, code });
        if (res?.status) state.lan.status = res.status;
        if (res && res.ok) {
          if (els.lanPairCode) els.lanPairCode.value = "";
          showToast(`已与「${res.peer?.machine_name || host}」建立双向局域网直连！`);
          if (onLanChangedCallback) await onLanChangedCallback();
        } else {
          showToast(res?.error || "配对失败，请核对地址与配对码");
        }
      } catch (_) {
        showToast("配对请求失败，请检查网络连接");
      } finally {
        state.lan.pairing = false;
        renderLanPanel();
      }
    });
  }

  if (els.lanRefreshStatusBtn) {
    els.lanRefreshStatusBtn.addEventListener("click", () => {
      loadLanStatus({ silent: false });
    });
  }

  if (els.lanPeersList) {
    els.lanPeersList.addEventListener("click", async (e) => {
      const btn = e.target.closest("button[data-lan-unpair]");
      if (!btn) return;
      const mid = btn.dataset.lanUnpair;
      const name = btn.dataset.lanName || mid;
      if (!mid) return;
      try {
        const res = await unpairLanPeer(mid);
        if (res?.status) state.lan.status = res.status;
        renderLanPanel();
        if (res && res.ok) {
          showToast(`已取消与「${name}」的局域网直连`);
          if (onLanChangedCallback) await onLanChangedCallback();
        }
      } catch (_) {
        showToast("取消配对失败");
      }
    });
  }
}
