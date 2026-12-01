import { showToast } from "./utils.js";

const DEV_TAB_STORAGE_KEY = "vibe_hub_dev_active_tab";

let devSource = null;
let initialBootId = "";
let reloadPending = false;
let reconnectTimer = null;

export function consumeSavedDevActiveTab() {
  try {
    const saved = sessionStorage.getItem(DEV_TAB_STORAGE_KEY);
    if (saved === "workbench" || saved === "search") {
      sessionStorage.removeItem(DEV_TAB_STORAGE_KEY);
      return saved;
    }
  } catch (_) {}
  return null;
}

function saveDevActiveTab(getActiveTab) {
  try {
    const tab = typeof getActiveTab === "function" ? getActiveTab() : "";
    if (tab === "workbench" || tab === "search") {
      sessionStorage.setItem(DEV_TAB_STORAGE_KEY, tab);
    }
  } catch (_) {}
}

function triggerHardReload(getActiveTab) {
  if (reloadPending) return;
  reloadPending = true;
  saveDevActiveTab(getActiveTab);

  const nativeHandler = window.webkit?.messageHandlers?.vibeHubWindow;
  if (window.__VIBE_HUB_NATIVE__ && nativeHandler) {
    try {
      nativeHandler.postMessage({ action: "hardReload" });
      return;
    } catch (_) {}
  }
  window.location.reload();
}

function hotSwapStylesheets(revision) {
  const links = Array.from(document.querySelectorAll('link[rel="stylesheet"]'));
  if (!links.length) return;
  const stamp = `${revision || Date.now()}-${Date.now()}`;
  for (const oldLink of links) {
    const rawHref = oldLink.getAttribute("href") || "";
    if (!rawHref) continue;
    const baseHref = rawHref.split("?")[0];
    const nextLink = document.createElement("link");
    nextLink.rel = "stylesheet";
    nextLink.href = `${baseHref}?v=${encodeURIComponent(stamp)}`;
    nextLink.onload = () => {
      oldLink.remove();
    };
    nextLink.onerror = () => {
      nextLink.remove();
    };
    oldLink.insertAdjacentElement("afterend", nextLink);
  }
}

function waitForBackendRebootAndReload(getActiveTab) {
  if (reconnectTimer) return;
  let attempts = 0;

  const poll = async () => {
    attempts += 1;
    try {
      const res = await fetch("/api/health", { cache: "no-store" });
      if (res.ok) {
        const data = await res.json();
        const nextBoot = String(data?.boot_id || data?.server?.boot_id || "");
        if (nextBoot && (!initialBootId || nextBoot !== initialBootId)) {
          reconnectTimer = null;
          triggerHardReload(getActiveTab);
          return;
        }
      }
    } catch (_) {
      // Backend is mid-restart; retry shortly
    }
    if (attempts < 80) {
      reconnectTimer = setTimeout(poll, 250);
    } else {
      reconnectTimer = null;
    }
  };

  reconnectTimer = setTimeout(poll, 250);
}

export function initDevHotReload({ devMode = false, bootId = "", getActiveTab } = {}) {
  if (!devMode || typeof window === "undefined" || typeof EventSource === "undefined") {
    return;
  }
  if (devSource) return;
  initialBootId = String(bootId || "");

  const es = new EventSource("/api/dev/events");
  devSource = es;

  es.addEventListener("hello", (ev) => {
    try {
      const data = JSON.parse(ev.data || "{}");
      const serverBoot = String(data.boot_id || "");
      if (initialBootId && serverBoot && serverBoot !== initialBootId) {
        triggerHardReload(getActiveTab);
        return;
      }
      if (!initialBootId && serverBoot) {
        initialBootId = serverBoot;
      }
    } catch (_) {}
  });

  es.addEventListener("change", (ev) => {
    let data = null;
    try {
      data = JSON.parse(ev.data || "{}");
    } catch (_) {
      return;
    }
    if (!data || !data.kind) return;

    if (data.kind === "css") {
      hotSwapStylesheets(data.revision);
      showToast("样式已热更新");
      return;
    }

    if (data.kind === "reload") {
      triggerHardReload(getActiveTab);
      return;
    }

    if (data.kind === "backend_restarting") {
      showToast("后端已更新，正在热重启…");
      try {
        es.close();
      } catch (_) {}
      devSource = null;
      waitForBackendRebootAndReload(getActiveTab);
      return;
    }

    if (data.kind === "backend_error") {
      showToast(`后端语法错误：${data.error || "修复保存后自动重启"}`);
    }
  });

  es.onerror = () => {
    waitForBackendRebootAndReload(getActiveTab);
  };
}
