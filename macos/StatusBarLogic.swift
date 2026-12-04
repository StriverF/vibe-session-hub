import Foundation

enum LiveSessionStatus: String, Equatable {
    case waiting
    case unread
    case working
    case idle
}

struct LiveSessionBrief: Equatable, Identifiable {
    let uid: String
    let sessionId: String
    let tool: String
    let toolLabel: String
    let machineId: String
    let machineName: String
    let isLocal: Bool
    let canRemoteOpenLan: Bool
    let title: String
    let status: LiveSessionStatus
    let attentionReason: String
    let statusSinceMs: Int64
    let updatedAtMs: Int64
    let runtimeKind: String
    let cliTerminal: String
    let cliTty: String
    let cwd: String
    let projectName: String
    let summary: String

    var id: String { uid }

    init(
        uid: String,
        sessionId: String,
        tool: String,
        toolLabel: String,
        machineId: String,
        machineName: String,
        isLocal: Bool,
        canRemoteOpenLan: Bool,
        title: String,
        status: LiveSessionStatus,
        attentionReason: String,
        statusSinceMs: Int64,
        updatedAtMs: Int64,
        runtimeKind: String,
        cliTerminal: String,
        cliTty: String,
        cwd: String,
        summary: String = "",
        projectName: String = ""
    ) {
        self.uid = uid
        self.sessionId = sessionId
        self.tool = tool
        self.toolLabel = toolLabel
        self.machineId = machineId
        self.machineName = machineName
        self.isLocal = isLocal
        self.canRemoteOpenLan = canRemoteOpenLan
        self.title = title
        self.status = status
        self.attentionReason = attentionReason
        self.statusSinceMs = statusSinceMs
        self.updatedAtMs = updatedAtMs
        self.runtimeKind = runtimeKind
        self.cliTerminal = cliTerminal
        self.cliTty = cliTty
        self.cwd = cwd
        self.projectName = projectName
        self.summary = summary
    }
}

struct LiveToolBrief: Equatable, Identifiable {
    let tool: String
    let label: String
    let isFavorite: Bool
    let isIdle: Bool
    let sessions: [LiveSessionBrief]

    var id: String { tool }
}

struct LiveMachineBrief: Equatable, Identifiable {
    let machineId: String
    let machineName: String
    let isLocal: Bool
    let lanConnected: Bool
    let canRemoteOpenLan: Bool
    let liveOnline: Bool
    let tools: [LiveToolBrief]
    let machineType: String

    var id: String { machineId }

    init(
        machineId: String,
        machineName: String,
        isLocal: Bool,
        lanConnected: Bool,
        canRemoteOpenLan: Bool,
        liveOnline: Bool,
        tools: [LiveToolBrief],
        machineType: String = "mac"
    ) {
        self.machineId = machineId
        self.machineName = machineName
        self.isLocal = isLocal
        self.lanConnected = lanConnected
        self.canRemoteOpenLan = canRemoteOpenLan
        self.liveOnline = liveOnline
        self.tools = tools
        self.machineType = machineType
    }
}

struct LiveSnapshotBrief: Equatable {
    let waitingCount: Int
    let unreadCount: Int
    let workingCount: Int
    let idleToolsCount: Int
    let totalActive: Int
    let urgentWaiting: [LiveSessionBrief]
    let machines: [LiveMachineBrief]
    let allSessions: [LiveSessionBrief]
}

enum StatusBarBadgeTone: String, Equatable {
    case waiting
    case unread
    case working
    case idle
}

struct StatusBarBadgePresentation: Equatable {
    let tone: StatusBarBadgeTone
    let badgeText: String
    let tooltip: String
}

enum NotificationEventKind: String, Equatable {
    case waiting
    case finished
}

struct PlannedNotification: Equatable {
    let identifier: String
    let kind: NotificationEventKind
    let title: String
    let subtitle: String
    let body: String
    let session: LiveSessionBrief
}

private func int64Value(_ raw: Any?) -> Int64 {
    if let n = raw as? Int64 { return n }
    if let n = raw as? Int { return Int64(n) }
    if let n = raw as? NSNumber { return n.int64Value }
    if let s = raw as? String, let n = Int64(s) { return n }
    return 0
}

private func intValue(_ raw: Any?) -> Int {
    if let n = raw as? Int { return n }
    if let n = raw as? NSNumber { return n.intValue }
    if let s = raw as? String, let n = Int(s) { return n }
    return 0
}

private func boolValue(_ raw: Any?, default defaultVal: Bool = false) -> Bool {
    if let b = raw as? Bool { return b }
    if let n = raw as? NSNumber { return n.boolValue }
    return defaultVal
}

private func stringValue(_ raw: Any?, default defaultVal: String = "") -> String {
    if let s = raw as? String { return s }
    return defaultVal
}

func parseLiveSessionBrief(
    from dict: [String: Any],
    fallbackMachineId: String = "",
    fallbackMachineName: String = "",
    fallbackIsLocal: Bool = false,
    fallbackCanRemoteLan: Bool = false
) -> LiveSessionBrief? {
    let uid = stringValue(dict["uid"]).trimmingCharacters(in: .whitespacesAndNewlines)
    guard !uid.isEmpty else { return nil }
    let statusRaw = stringValue(dict["status"], default: "idle").lowercased()
    let status = LiveSessionStatus(rawValue: statusRaw) ?? .idle
    let tool = stringValue(dict["tool"])
    let toolLabel = stringValue(dict["tool_label"], default: tool)
    let sessionId = stringValue(dict["session_id"])
    let machineId = stringValue(dict["machine_id"], default: fallbackMachineId)
    let machineName = stringValue(dict["machine_name"], default: fallbackMachineName)
    let isLocal = boolValue(dict["is_local"], default: fallbackIsLocal)
    let canRemoteLan = boolValue(dict["can_remote_open_lan"], default: fallbackCanRemoteLan)
    let title = stringValue(dict["title"], default: sessionId.isEmpty ? uid : sessionId)
    let attentionReason = stringValue(dict["attention_reason"])
    let summary = stringValue(dict["summary"])
    let updatedAtMs = int64Value(dict["updated_at"])
    let statusSinceMs = int64Value(dict["status_since"])
    let runtimeKind = stringValue(dict["runtime_kind"], default: "desktop")
    let cliTerminal = stringValue(dict["cli_terminal"])
    let cliTty = stringValue(dict["cli_tty"])
    let cwd = stringValue(dict["cwd"])
    let projectName = stringValue(dict["project_name"]).trimmingCharacters(in: .whitespacesAndNewlines)

    return LiveSessionBrief(
        uid: uid,
        sessionId: sessionId,
        tool: tool,
        toolLabel: toolLabel,
        machineId: machineId,
        machineName: machineName,
        isLocal: isLocal,
        canRemoteOpenLan: canRemoteLan,
        title: title,
        status: status,
        attentionReason: attentionReason,
        statusSinceMs: statusSinceMs > 0 ? statusSinceMs : updatedAtMs,
        updatedAtMs: updatedAtMs,
        runtimeKind: runtimeKind,
        cliTerminal: cliTerminal,
        cliTty: cliTty,
        cwd: cwd,
        summary: summary,
        projectName: projectName
    )
}

func parseLiveSnapshotBrief(from json: [String: Any]) -> LiveSnapshotBrief? {
    guard let summary = json["summary"] as? [String: Any] else {
        return nil
    }
    let waitingCount = intValue(summary["waiting"])
    let unreadCount = intValue(summary["unread"])
    let workingCount = intValue(summary["working"])
    let idleToolsCount = intValue(summary["idle_tools"])
    let totalActive = intValue(summary["total_active"])

    var machines: [LiveMachineBrief] = []
    var allSessions: [LiveSessionBrief] = []
    var seenUids = Set<String>()

    if let rawMachines = json["machines"] as? [[String: Any]] {
        for m in rawMachines {
            let mid = stringValue(m["machine_id"])
            let mname = stringValue(m["machine_name"], default: mid)
            let mtype = stringValue(m["machine_type"], default: "mac")
            let isLocal = boolValue(m["is_local"])
            let lanConnected = boolValue(m["lan_connected"])
            let canRemoteLan = boolValue(m["can_remote_open_lan"])
            let liveOnline = boolValue(m["live_online"])

            var tools: [LiveToolBrief] = []
            if let rawTools = m["tools"] as? [[String: Any]] {
                for t in rawTools {
                    let toolId = stringValue(t["tool"])
                    let label = stringValue(t["label"], default: toolId)
                    let isFavorite = boolValue(t["is_favorite"])
                    let isIdle = boolValue(t["is_idle"])
                    var toolSessions: [LiveSessionBrief] = []
                    if let rawSessions = t["sessions"] as? [[String: Any]] {
                        for s in rawSessions {
                            if let parsed = parseLiveSessionBrief(
                                from: s,
                                fallbackMachineId: mid,
                                fallbackMachineName: mname,
                                fallbackIsLocal: isLocal,
                                fallbackCanRemoteLan: canRemoteLan
                            ) {
                                toolSessions.append(parsed)
                                if seenUids.insert(parsed.uid).inserted {
                                    allSessions.append(parsed)
                                }
                            }
                        }
                    }
                    tools.append(
                        LiveToolBrief(
                            tool: toolId,
                            label: label,
                            isFavorite: isFavorite,
                            isIdle: isIdle,
                            sessions: toolSessions
                        )
                    )
                }
            }

            machines.append(
                LiveMachineBrief(
                    machineId: mid,
                    machineName: mname,
                    isLocal: isLocal,
                    lanConnected: lanConnected,
                    canRemoteOpenLan: canRemoteLan,
                    liveOnline: liveOnline,
                    tools: tools,
                    machineType: mtype
                )
            )
        }
    }

    var urgentWaiting: [LiveSessionBrief] = []
    if let rawUrgent = json["urgent_waiting"] as? [[String: Any]] {
        for u in rawUrgent {
            if let parsed = parseLiveSessionBrief(from: u) {
                urgentWaiting.append(parsed)
                if seenUids.insert(parsed.uid).inserted {
                    allSessions.append(parsed)
                }
            }
        }
    }

    return LiveSnapshotBrief(
        waitingCount: waitingCount,
        unreadCount: unreadCount,
        workingCount: workingCount,
        idleToolsCount: idleToolsCount,
        totalActive: totalActive,
        urgentWaiting: urgentWaiting,
        machines: machines,
        allSessions: allSessions
    )
}

func computeStatusBarPresentation(snapshot: LiveSnapshotBrief?) -> StatusBarBadgePresentation {
    guard let snap = snapshot else {
        return StatusBarBadgePresentation(
            tone: .idle,
            badgeText: "",
            tooltip: "Vibe Session Hub · 正在连接本地服务…"
        )
    }

    var summaryParts: [String] = []
    if snap.waitingCount > 0 { summaryParts.append("\(snap.waitingCount) 待确认") }
    if snap.unreadCount > 0 { summaryParts.append("\(snap.unreadCount) 跑完未看") }
    if snap.workingCount > 0 { summaryParts.append("\(snap.workingCount) 运行中") }
    if snap.idleToolsCount > 0 { summaryParts.append("\(snap.idleToolsCount) 空闲") }
    let detail = summaryParts.isEmpty ? "全部空闲" : summaryParts.joined(separator: " · ")

    if snap.waitingCount > 0 {
        return StatusBarBadgePresentation(
            tone: .waiting,
            badgeText: "\(snap.waitingCount)",
            tooltip: "Vibe Session Hub · \(detail)"
        )
    }
    if snap.unreadCount > 0 {
        return StatusBarBadgePresentation(
            tone: .unread,
            badgeText: "\(snap.unreadCount)",
            tooltip: "Vibe Session Hub · \(detail)"
        )
    }
    if snap.workingCount > 0 {
        return StatusBarBadgePresentation(
            tone: .working,
            badgeText: "\(snap.workingCount)",
            tooltip: "Vibe Session Hub · \(detail)"
        )
    }
    return StatusBarBadgePresentation(
        tone: .idle,
        badgeText: "",
        tooltip: "Vibe Session Hub · 全部空闲（\(snap.idleToolsCount) 个常用工具可用）"
    )
}

func toolBundleIdentifier(for tool: String) -> String? {
    switch tool.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() {
    case "claude-desktop", "claude-magpie":
        return "com.anthropic.claudefordesktop"
    case "codex":
        return "com.openai.codex"
    case "cursor":
        return "com.todesktop.230313mzl4w4u92"
    case "antigravity":
        return "com.google.antigravity"
    case "gemini":
        return "com.google.GeminiMacOS"
    case "grok-bot":
        return "com.anysphere.sand"
    default:
        return nil
    }
}

func terminalBundleIdentifier(for terminalName: String) -> String? {
    switch terminalName.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() {
    case "iterm2", "iterm":
        return "com.googlecode.iterm2"
    case "terminal":
        return "com.apple.Terminal"
    case "ghostty":
        return "com.mitchellh.ghostty"
    case "warp":
        return "dev.warp.Warp-Stable"
    case "wezterm":
        return "com.github.wez.wezterm"
    case "kitty":
        return "net.kovidgoyal.kitty"
    case "alacritty":
        return "org.alacritty"
    default:
        return nil
    }
}

func truncateMenuLabel(_ text: String, maxChars: Int = 36) -> String {
    let cleaned = text
        .replacingOccurrences(of: "\n", with: " ")
        .replacingOccurrences(of: "\r", with: " ")
        .trimmingCharacters(in: .whitespacesAndNewlines)
    guard maxChars > 1, cleaned.count > maxChars else {
        return cleaned
    }
    return String(cleaned.prefix(maxChars - 1)) + "…"
}

func formatElapsedShort(sinceMs: Int64, nowMs: Int64) -> String {
    guard sinceMs > 0, nowMs >= sinceMs else { return "" }
    let diffSec = (nowMs - sinceMs) / 1000
    if diffSec < 60 { return "刚刚" }
    let mins = diffSec / 60
    if mins < 60 { return "\(mins)m" }
    let hours = mins / 60
    if hours < 24 { return "\(hours)h" }
    return "\(hours / 24)d"
}

func statusPriorityRank(_ status: LiveSessionStatus) -> Int {
    switch status {
    case .waiting: return 0
    case .unread: return 1
    case .working: return 2
    case .idle: return 3
    }
}

func statusLabelShort(for status: LiveSessionStatus) -> String {
    switch status {
    case .waiting: return "待确认"
    case .unread: return "跑完未看"
    case .working: return "运行中"
    case .idle: return "空闲"
    }
}

func machineSymbolName(for machineType: String) -> String {
    switch machineType.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() {
    case "macbook-pro", "macbook-air", "macbook", "laptop":
        return "laptopcomputer"
    case "mac-studio":
        return "macstudio"
    case "mac-mini":
        return "macmini"
    case "mac-pro":
        return "macpro.gen3"
    default:
        return "desktopcomputer"
    }
}

func sortedMachineActiveSessions(for machine: LiveMachineBrief) -> [LiveSessionBrief] {
    var seen = Set<String>()
    var flat: [LiveSessionBrief] = []
    for tool in machine.tools {
        for session in tool.sessions where session.status != .idle {
            if seen.insert(session.uid).inserted {
                flat.append(session)
            }
        }
    }
    return flat.sorted { a, b in
        let ra = statusPriorityRank(a.status)
        let rb = statusPriorityRank(b.status)
        if ra != rb { return ra < rb }
        if a.statusSinceMs != b.statusSinceMs { return a.statusSinceMs > b.statusSinceMs }
        return a.updatedAtMs > b.updatedAtMs
    }
}

func computePopoverHeight(
    snapshot: LiveSnapshotBrief?,
    minHeight: Double = 220.0,
    maxHeight: Double = 540.0
) -> Double {
    guard let snap = snapshot, !snap.machines.isEmpty else {
        return minHeight
    }
    var height: Double = 46.0 + 38.0 + 20.0 // header + footer + vertical padding
    for (idx, machine) in snap.machines.enumerated() {
        if idx > 0 { height += 10.0 }
        let active = sortedMachineActiveSessions(for: machine)
        let idleTools = machine.tools.filter { $0.isIdle && $0.isFavorite }
        height += 36.0 // island header + inner padding
        if active.isEmpty {
            height += idleTools.isEmpty ? 34.0 : 8.0
        } else {
            let shown = min(active.count, 8)
            for s in active.prefix(shown) {
                let hasBrief = !s.attentionReason.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
                    || !s.summary.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
                height += hasBrief ? 68.0 : 50.0
            }
            height += Double(max(0, shown - 1)) * 6.0
            if active.count > shown {
                height += 24.0
            }
        }
        if !idleTools.isEmpty {
            let rows = max(1, Int(ceil(Double(idleTools.count) / 3.0)))
            height += 12.0 + Double(rows) * 28.0
        }
    }
    return min(maxHeight, max(minHeight, height))
}

enum SnapshotRefreshTrigger: Equatable {
    case backgroundPoll
    case popoverOpen
    case lifecycle
    case sessionAction
    case manualButton

    var forceBackendRefresh: Bool {
        switch self {
        case .backgroundPoll:
            return false
        case .popoverOpen, .lifecycle, .sessionAction, .manualButton:
            return true
        }
    }

    var shouldAnimateButton: Bool {
        self == .manualButton
    }
}

struct SnapshotRefreshStartPlan: Equatable {
    let shouldStartFetch: Bool
    let forceBackendRefresh: Bool
    let shouldShowSpinner: Bool
}

struct SnapshotRefreshCompletionPlan: Equatable {
    let followUpTrigger: SnapshotRefreshTrigger?
    let shouldFinishSpinner: Bool
}

struct SnapshotRefreshCoordinator {
    private(set) var isFetching: Bool = false
    private(set) var activeShowsSpinner: Bool = false
    private var pendingForceRefresh: Bool = false
    private var pendingManualSpinner: Bool = false

    mutating func request(_ trigger: SnapshotRefreshTrigger, popoverShown: Bool) -> SnapshotRefreshStartPlan {
        let wantsSpinner = trigger.shouldAnimateButton && popoverShown
        if isFetching {
            if trigger.forceBackendRefresh {
                pendingForceRefresh = true
            }
            if wantsSpinner {
                pendingManualSpinner = true
                activeShowsSpinner = true
            }
            return SnapshotRefreshStartPlan(
                shouldStartFetch: false,
                forceBackendRefresh: false,
                shouldShowSpinner: wantsSpinner
            )
        }

        isFetching = true
        activeShowsSpinner = wantsSpinner
        return SnapshotRefreshStartPlan(
            shouldStartFetch: true,
            forceBackendRefresh: trigger.forceBackendRefresh,
            shouldShowSpinner: wantsSpinner
        )
    }

    mutating func completeFetch(popoverShown: Bool) -> SnapshotRefreshCompletionPlan {
        isFetching = false
        let hadSpinner = activeShowsSpinner
        let needsFollowUpForce = pendingForceRefresh
        let needsFollowUpSpinner = pendingManualSpinner && popoverShown
        pendingForceRefresh = false
        pendingManualSpinner = false
        activeShowsSpinner = false

        if needsFollowUpForce {
            let followUp: SnapshotRefreshTrigger = needsFollowUpSpinner ? .manualButton : .popoverOpen
            return SnapshotRefreshCompletionPlan(
                followUpTrigger: followUp,
                shouldFinishSpinner: hadSpinner && !needsFollowUpSpinner
            )
        }

        return SnapshotRefreshCompletionPlan(
            followUpTrigger: nil,
            shouldFinishSpinner: hadSpinner
        )
    }

    mutating func resetSpinnerForHiddenPopover() {
        pendingManualSpinner = false
        activeShowsSpinner = false
    }
}

struct NotificationPlanner {
    var notifyOnWaiting: Bool
    var notifyOnFinished: Bool
    var finishedDebounceSec: TimeInterval
    var muteUntil: Date?

    private var hasSeededBaseline: Bool = false
    private var previousSessions: [String: LiveSessionBrief] = [:]
    private var notifiedWaitingKeys: Set<String> = []
    private var pendingFinished: [String: (session: LiveSessionBrief, detectedAt: Date)] = [:]

    init(
        notifyOnWaiting: Bool = true,
        notifyOnFinished: Bool = false,
        finishedDebounceSec: TimeInterval = 5.0,
        muteUntil: Date? = nil
    ) {
        self.notifyOnWaiting = notifyOnWaiting
        self.notifyOnFinished = notifyOnFinished
        self.finishedDebounceSec = finishedDebounceSec
        self.muteUntil = muteUntil
    }

    func isMuted(at now: Date) -> Bool {
        guard let until = muteUntil else { return false }
        return now < until
    }

    private func shouldSuppressForFrontmost(
        session: LiveSessionBrief,
        frontmostBundleId: String?
    ) -> Bool {
        // Only suppress when the user is already focused on the target tool/terminal on THIS Mac.
        guard session.isLocal,
              let frontmost = frontmostBundleId?.trimmingCharacters(in: .whitespacesAndNewlines),
              !frontmost.isEmpty else {
            return false
        }
        let targetBundle: String?
        if session.runtimeKind == "cli" {
            targetBundle = terminalBundleIdentifier(for: session.cliTerminal)
        } else {
            targetBundle = toolBundleIdentifier(for: session.tool)
        }
        guard let expected = targetBundle else { return false }
        return frontmost.caseInsensitiveCompare(expected) == .orderedSame
    }

    mutating func evaluate(
        snapshot: LiveSnapshotBrief,
        now: Date = Date(),
        frontmostBundleId: String? = nil
    ) -> [PlannedNotification] {
        var currentByUid: [String: LiveSessionBrief] = [:]
        for s in snapshot.allSessions {
            currentByUid[s.uid] = s
        }

        // First snapshot after launch establishes baseline without replaying historical alerts.
        if !hasSeededBaseline {
            hasSeededBaseline = true
            previousSessions = currentByUid
            for s in snapshot.allSessions where s.status == .waiting {
                notifiedWaitingKeys.insert("\(s.uid):\(s.statusSinceMs)")
            }
            return []
        }

        if isMuted(at: now) {
            for s in snapshot.allSessions where s.status == .waiting {
                notifiedWaitingKeys.insert("\(s.uid):\(s.statusSinceMs)")
            }
            pendingFinished.removeAll()
            previousSessions = currentByUid
            return []
        }

        var emitted: [PlannedNotification] = []

        // 1. Edge-triggered waiting alerts (immediate)
        for session in snapshot.allSessions where session.status == .waiting {
            pendingFinished.removeValue(forKey: session.uid)
            let dedupKey = "\(session.uid):\(session.statusSinceMs)"
            let prev = previousSessions[session.uid]
            let isNewWaitingEdge = (prev == nil)
                || (prev?.status != .waiting)
                || (prev?.statusSinceMs != session.statusSinceMs)

            if isNewWaitingEdge && !notifiedWaitingKeys.contains(dedupKey) {
                notifiedWaitingKeys.insert(dedupKey)
                if notifyOnWaiting && !shouldSuppressForFrontmost(session: session, frontmostBundleId: frontmostBundleId) {
                    let subtitle = session.isLocal
                        ? truncateMenuLabel(session.title, maxChars: 64)
                        : "[\(session.machineName)] \(truncateMenuLabel(session.title, maxChars: 54))"
                    let body = session.attentionReason.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
                        ? "需要你的确认或决策才能继续"
                        : truncateMenuLabel(session.attentionReason, maxChars: 120)
                    emitted.append(
                        PlannedNotification(
                            identifier: "wait:\(dedupKey)",
                            kind: .waiting,
                            title: "等待确认 · \(session.toolLabel)",
                            subtitle: subtitle,
                            body: body,
                            session: session
                        )
                    )
                }
            }
        }

        // 2. Edge-triggered working -> unread finished alerts with debounce
        for (uid, prev) in previousSessions where prev.status == .working {
            if let cur = currentByUid[uid], cur.status == .unread {
                if pendingFinished[uid] == nil {
                    pendingFinished[uid] = (cur, now)
                }
            }
        }

        var pendingKeysToRemove: [String] = []
        for (uid, pending) in pendingFinished {
            guard let cur = currentByUid[uid] else {
                // Already read/cleared or marked done before debounce elapsed
                pendingKeysToRemove.append(uid)
                continue
            }
            if cur.status == .working || cur.status == .waiting {
                // Agent resumed working or needs confirmation; cancel finished alert
                pendingKeysToRemove.append(uid)
                continue
            }
            if now.timeIntervalSince(pending.detectedAt) >= finishedDebounceSec {
                pendingKeysToRemove.append(uid)
                if notifyOnFinished && !shouldSuppressForFrontmost(session: cur, frontmostBundleId: frontmostBundleId) {
                    let subtitle = cur.isLocal
                        ? truncateMenuLabel(cur.title, maxChars: 64)
                        : "[\(cur.machineName)] \(truncateMenuLabel(cur.title, maxChars: 54))"
                    emitted.append(
                        PlannedNotification(
                            identifier: "done:\(cur.uid):\(cur.updatedAtMs)",
                            kind: .finished,
                            title: "任务已完成 · \(cur.toolLabel)",
                            subtitle: subtitle,
                            body: "点击直接回到该会话查看结果",
                            session: cur
                        )
                    )
                }
            }
        }
        for key in pendingKeysToRemove {
            pendingFinished.removeValue(forKey: key)
        }

        if notifiedWaitingKeys.count > 500 {
            let activeWaitingKeys = Set(
                snapshot.allSessions
                    .filter { $0.status == .waiting }
                    .map { "\($0.uid):\($0.statusSinceMs)" }
            )
            notifiedWaitingKeys = activeWaitingKeys
        }

        previousSessions = currentByUid
        return emitted
    }
}
