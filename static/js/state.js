export const THEME_OPTIONS = [
  {
    id: "prism-aurora",
    name: "星环极光 · 默认",
    desc: "Logo 光谱暗黑 · 极光流彩",
    bg: "#0b0c10",
    surface: "#12131a",
    text: "#f3f4f8",
    muted: "#6f7387",
    accent: "#8b5cf6",
    pill: "linear-gradient(135deg, #38bdf8 0%, #8b5cf6 44%, #ec4899 74%, #fb923c 100%)",
  },
  {
    id: "obsidian-amber",
    name: "曜石暖金",
    desc: "沉稳黑曜 · 暖陶主色",
    bg: "#111113",
    surface: "#18181b",
    text: "#f3f2ee",
    muted: "#74726e",
    accent: "#d97757",
  },
  {
    id: "graphite-mono",
    name: "极简钛灰",
    desc: "无彩度碳黑 · 纯白高亮",
    bg: "#0c0c0e",
    surface: "#141417",
    text: "#f4f4f5",
    muted: "#71717a",
    accent: "#e4e4e7",
  },
  {
    id: "forest-sage",
    name: "松烟翡翠",
    desc: "深林暗绿 · 护眼翠色",
    bg: "#0c1210",
    surface: "#131b18",
    text: "#ecf3f0",
    muted: "#698076",
    accent: "#10b981",
  },
  {
    id: "espresso-copper",
    name: "浓缩咖啡",
    desc: "暖棕烘焙 · 古铜焦糖",
    bg: "#14110f",
    surface: "#1c1815",
    text: "#f5efe8",
    muted: "#827569",
    accent: "#ce8456",
  },
  {
    id: "plum-amethyst",
    name: "暮光紫晶",
    desc: "深邃暗夜 · 柔和紫晶",
    bg: "#110e17",
    surface: "#191522",
    text: "#f3effa",
    muted: "#7b7094",
    accent: "#9f7aea",
  },
  {
    id: "crimson-rose",
    name: "暗夜绯红",
    desc: "炭黑底色 · 雅致浆果红",
    bg: "#121012",
    surface: "#1a1619",
    text: "#f6eff2",
    muted: "#806f77",
    accent: "#e15b76",
  },
  {
    id: "warm-paper",
    name: "暖砂宣纸",
    desc: "护眼浅色 · 纸感暖米",
    bg: "#f5f1e8",
    surface: "#fcfaf5",
    text: "#1c1917",
    muted: "#878078",
    accent: "#c25e38",
  },
  {
    id: "mist-sage",
    name: "晨雾青瓷",
    desc: "清爽浅色 · 青瓷黛绿",
    bg: "#f1f4f2",
    surface: "#ffffff",
    text: "#131c18",
    muted: "#788a82",
    accent: "#0f766e",
  },
];

// Fallback catalog used only prior to /api/facets hydration; backend tool_registry.py is the source of truth.
const DEFAULT_TOOL_CATALOG = {
  tools: {
    codex: { label: "Codex", icon: "/icons/tools/codex.png", allow_remote_open: false },
    antigravity: { label: "Antigravity", icon: "/icons/tools/antigravity.png", allow_remote_open: false },
    "claude-magpie": { label: "Claude Magpie", icon: "/icons/tools/claude-magpie.png", allow_remote_open: false },
    "claude-desktop": { label: "Claude", icon: "/icons/tools/claude-desktop.png", allow_remote_open: false },
    "grok-bot": { label: "Grok Bot", icon: "/icons/tools/grok-bot.png", allow_remote_open: true },
    "grok-web": { label: "Grok 网页版", icon: "/icons/tools/grok-bot.png", allow_remote_open: true },
    cursor: { label: "Cursor", icon: "/icons/tools/cursor.png", allow_remote_open: false },
    gemini: { label: "Gemini", icon: "/icons/tools/gemini.png", allow_remote_open: true },
    "gemini-web": { label: "Gemini 网页版", icon: "/icons/tools/gemini.png", allow_remote_open: true },
    "chatgpt-web": { label: "ChatGPT 网页版", icon: "/icons/tools/chatgpt-web.png", allow_remote_open: true, local_collector: false },
    "web-link": { label: "外部会话链接", icon: "", allow_remote_open: true, local_collector: false },
  },
  indexable_tools: [
    { tool: "claude-magpie", label: "Claude Magpie", icon: "/icons/tools/claude-magpie.png" },
    { tool: "claude-desktop", label: "Claude", icon: "/icons/tools/claude-desktop.png" },
    { tool: "codex", label: "Codex", icon: "/icons/tools/codex.png" },
    { tool: "cursor", label: "Cursor", icon: "/icons/tools/cursor.png" },
    { tool: "gemini", label: "Gemini", icon: "/icons/tools/gemini.png" },
    { tool: "grok-bot", label: "Grok Bot", icon: "/icons/tools/grok-bot.png" },
    { tool: "antigravity", label: "Antigravity", icon: "/icons/tools/antigravity.png" },
  ],
  manual_link_options: [
    { value: "gemini-web", label: "Gemini 网页版" },
    { value: "grok-web", label: "Grok 网页版" },
    { value: "chatgpt-web", label: "ChatGPT 网页版" },
    { value: "cursor", label: "Cursor" },
    { value: "gemini", label: "Gemini 桌面端" },
    { value: "web-link", label: "其他链接" },
  ],
};

export const DEFAULT_WORKBENCH_TOOLS = [
  "claude-magpie",
  "claude-desktop",
  "codex",
  "cursor",
  "antigravity",
];

function loadCollapsedMachines() {
  try {
    const raw = localStorage.getItem("vibe_hub_wb_collapsed_machines");
    const parsed = raw ? JSON.parse(raw) : {};
    return parsed && typeof parsed === "object" ? parsed : {};
  } catch (_) {
    return {};
  }
}

export const state = {
  activeTab: "workbench",
  query: "",
  tools: [],
  machineId: "",
  onlyPr: false,
  facets: null,
  toolCatalog: DEFAULT_TOOL_CATALOG,
  disabledIndexTools: [],
  workbenchTools: [...DEFAULT_WORKBENCH_TOOLS],
  workbench: {
    snapshot: null,
    statusFilter: "all",
    selectedUid: "",
    collapsedMachines: loadCollapsedMachines(),
    expandedSubagents: {},
    sseConnected: false,
    loading: true,
    scrollTop: 0,
  },
  lan: {
    status: null,
    discovered: [],
    discovering: false,
    pairing: false,
    savingConfig: false,
  },
  searchScrollTop: 0,
  searchSummaryText: "正在读取索引…",
  syncConfig: {
    auto_sync_enabled: true,
    interval_sec: 90,
    icloud_bridge_interval_sec: 60,
    last_sync_at: 0,
    last_sync_elapsed_ms: 0,
  },
  isSyncing: false,
  indexConfigDirty: false,
  settingsTab: "index",
  items: [],
  resolvedPr: null,
  selectedIndex: 0,
  searchTimer: null,
  serverBaseUrl: "",
  serverVersion: "",
  updateInfo: null,
  changelogEntries: [],
  updateModalScope: "all",
  theme: document.documentElement.dataset.theme || "prism-aurora",
};

export function getServerBaseUrl() {
  if (state.serverBaseUrl) {
    return state.serverBaseUrl.replace(/\/+$/, "");
  }
  if (
    typeof window !== "undefined" &&
    window.location?.origin &&
    /^https?:\/\//i.test(window.location.origin)
  ) {
    return window.location.origin.replace(/\/+$/, "");
  }
  return "http://127.0.0.1:17380";
}

export function updateToolCatalog(catalog) {
  if (!catalog || typeof catalog !== "object") return;
  state.toolCatalog = {
    tools: {
      ...DEFAULT_TOOL_CATALOG.tools,
      ...(catalog.tools || {}),
    },
    indexable_tools:
      Array.isArray(catalog.indexable_tools) && catalog.indexable_tools.length
        ? catalog.indexable_tools
        : DEFAULT_TOOL_CATALOG.indexable_tools,
    manual_link_options:
      Array.isArray(catalog.manual_link_options) && catalog.manual_link_options.length
        ? catalog.manual_link_options
        : DEFAULT_TOOL_CATALOG.manual_link_options,
  };
}

export function getToolIcon(toolId) {
  return state.toolCatalog.tools?.[toolId]?.icon || "";
}

export function canOpenRemoteDirectly(item) {
  if (!item) return false;
  if (item.external_url) return true;
  return Boolean(state.toolCatalog.tools?.[item.tool]?.allow_remote_open);
}

export const els = {
  tabWorkbenchBtn: document.getElementById("tabWorkbenchBtn"),
  tabWorkbenchBadge: document.getElementById("tabWorkbenchBadge"),
  tabSearchBtn: document.getElementById("tabSearchBtn"),
  workbenchView: document.getElementById("workbenchView"),
  searchView: document.getElementById("searchView"),
  workbenchStatusFilters: document.getElementById("workbenchStatusFilters"),
  workbenchSyncChip: document.getElementById("workbenchSyncChip"),
  workbenchSyncLabel: document.getElementById("workbenchSyncLabel"),
  openWorkbenchToolsBtn: document.getElementById("openWorkbenchToolsBtn"),
  refreshWorkbenchBtn: document.getElementById("refreshWorkbenchBtn"),
  workbenchList: document.getElementById("workbenchList"),
  workbenchDetailPane: document.getElementById("workbenchDetailPane"),
  workbenchToolsModal: document.getElementById("workbenchToolsModal"),
  closeWorkbenchToolsModalBtn: document.getElementById("closeWorkbenchToolsModalBtn"),
  doneWorkbenchToolsModalBtn: document.getElementById("doneWorkbenchToolsModalBtn"),
  resetWorkbenchToolsBtn: document.getElementById("resetWorkbenchToolsBtn"),
  workbenchToolsCount: document.getElementById("workbenchToolsCount"),
  workbenchToolsGrid: document.getElementById("workbenchToolsGrid"),
  updateControl: document.getElementById("updateControl"),
  updateModal: document.getElementById("updateModal"),
  updateModalSubtitle: document.getElementById("updateModalSubtitle"),
  closeUpdateModalBtn: document.getElementById("closeUpdateModalBtn"),
  doneUpdateModalBtn: document.getElementById("doneUpdateModalBtn"),
  openReleasePageBtn: document.getElementById("openReleasePageBtn"),
  updateStatusCard: document.getElementById("updateStatusCard"),
  updateToggleAllNotesBtn: document.getElementById("updateToggleAllNotesBtn"),
  updateChangelogList: document.getElementById("updateChangelogList"),
  themeGrid: document.getElementById("themeGrid"),
  searchInput: document.getElementById("searchInput"),
  clearSearchBtn: document.getElementById("clearSearchBtn"),
  machineFilters: document.getElementById("machineFilters"),
  toolFilters: document.getElementById("toolFilters"),
  onlyPrCheckbox: document.getElementById("onlyPrCheckbox"),
  prTotalCount: document.getElementById("prTotalCount"),
  prBanner: document.getElementById("prBanner"),
  resultsList: document.getElementById("resultsList"),
  detailPane: document.getElementById("detailPane"),
  currentMachineIcon: document.getElementById("currentMachineIcon"),
  currentMachineName: document.getElementById("currentMachineName"),
  machineBadgeBtn: document.getElementById("machineBadgeBtn"),
  syncMeta: document.getElementById("syncMeta"),
  openSettingsModalBtn: document.getElementById("openSettingsModalBtn"),
  settingsSyncIndicator: document.getElementById("settingsSyncIndicator"),
  settingsModal: document.getElementById("settingsModal"),
  closeSettingsModalBtn: document.getElementById("closeSettingsModalBtn"),
  doneSettingsModalBtn: document.getElementById("doneSettingsModalBtn"),
  settingsTabs: document.getElementById("settingsTabs"),
  settingsIndexTabDot: document.getElementById("settingsIndexTabDot"),
  settingsLanTabDot: document.getElementById("settingsLanTabDot"),
  settingsPanelIndex: document.getElementById("settingsPanelIndex"),
  settingsPanelLan: document.getElementById("settingsPanelLan"),
  settingsPanelTheme: document.getElementById("settingsPanelTheme"),
  lanLocalOnlyBanner: document.getElementById("lanLocalOnlyBanner"),
  lanRunStatusBadge: document.getElementById("lanRunStatusBadge"),
  lanEnableToggle: document.getElementById("lanEnableToggle"),
  lanPortInput: document.getElementById("lanPortInput"),
  lanSavePortBtn: document.getElementById("lanSavePortBtn"),
  lanLocalAddrList: document.getElementById("lanLocalAddrList"),
  lanCodeDisplay: document.getElementById("lanCodeDisplay"),
  lanCodeDigits: document.getElementById("lanCodeDigits"),
  lanCodeCountdown: document.getElementById("lanCodeCountdown"),
  lanGenCodeBtn: document.getElementById("lanGenCodeBtn"),
  lanDiscoverBtn: document.getElementById("lanDiscoverBtn"),
  lanDiscoveredList: document.getElementById("lanDiscoveredList"),
  lanPairForm: document.getElementById("lanPairForm"),
  lanPairHost: document.getElementById("lanPairHost"),
  lanPairPort: document.getElementById("lanPairPort"),
  lanPairCode: document.getElementById("lanPairCode"),
  lanPairSubmitBtn: document.getElementById("lanPairSubmitBtn"),
  lanPeersCount: document.getElementById("lanPeersCount"),
  lanRefreshStatusBtn: document.getElementById("lanRefreshStatusBtn"),
  lanPeersList: document.getElementById("lanPeersList"),
  settingsCurrentThemeName: document.getElementById("settingsCurrentThemeName"),
  settingsSyncVisual: document.getElementById("settingsSyncVisual"),
  settingsAutoSyncBadge: document.getElementById("settingsAutoSyncBadge"),
  settingsSyncSummary: document.getElementById("settingsSyncSummary"),
  settingsIcloudStatus: document.getElementById("settingsIcloudStatus"),
  syncNowBtn: document.getElementById("syncNowBtn"),
  syncNowBtnLabel: document.getElementById("syncNowBtnLabel"),
  settingsPendingNotice: document.getElementById("settingsPendingNotice"),
  settingsEnabledCount: document.getElementById("settingsEnabledCount"),
  enableAllIndexToolsBtn: document.getElementById("enableAllIndexToolsBtn"),
  indexToolsGrid: document.getElementById("indexToolsGrid"),
  settingsFooterNote: document.getElementById("settingsFooterNote"),
  openLinkModalBtn: document.getElementById("openLinkModalBtn"),
  linkModal: document.getElementById("linkModal"),
  closeModalBtn: document.getElementById("closeModalBtn"),
  cancelModalBtn: document.getElementById("cancelModalBtn"),
  manualLinkForm: document.getElementById("manualLinkForm"),
  linkTargetUid: document.getElementById("linkTargetUid"),
  linkTargetHint: document.getElementById("linkTargetHint"),
  linkPrNumber: document.getElementById("linkPrNumber"),
  linkToolSelect: document.getElementById("linkToolSelect"),
  linkExternalUrl: document.getElementById("linkExternalUrl"),
  linkTitle: document.getElementById("linkTitle"),
  linkNote: document.getElementById("linkNote"),
  standaloneFields: document.getElementById("standaloneFields"),
  standaloneTitleField: document.getElementById("standaloneTitleField"),
  toast: document.getElementById("toast"),
};
