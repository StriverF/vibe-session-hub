import AppKit
import Foundation
import SwiftUI

final class StatusBarAssetCache {
    static let shared = StatusBarAssetCache()

    private var iconCache: [String: NSImage] = [:]
    private var missingKeys = Set<String>()
    private var logoImage: NSImage?
    private var logoResolved = false
    private let searchRoots: [URL]

    private init() {
        var roots: [URL] = []
        let fm = FileManager.default
        if let resURL = Bundle.main.resourceURL {
            let rootPointer = resURL.appendingPathComponent("project_root.txt")
            if let projectRoot = try? String(contentsOf: rootPointer, encoding: .utf8)
                .trimmingCharacters(in: .whitespacesAndNewlines),
               !projectRoot.isEmpty {
                let devStatic = URL(fileURLWithPath: projectRoot).appendingPathComponent("static")
                if fm.fileExists(atPath: devStatic.path) {
                    roots.append(devStatic)
                }
            }
            let bundledStatic = resURL.appendingPathComponent("app/static")
            if fm.fileExists(atPath: bundledStatic.path) {
                roots.append(bundledStatic)
            }
        }
        let cwdStatic = URL(fileURLWithPath: fm.currentDirectoryPath).appendingPathComponent("static")
        if fm.fileExists(atPath: cwdStatic.path) {
            roots.append(cwdStatic)
        }
        self.searchRoots = roots
    }

    func appLogo() -> NSImage? {
        if logoResolved { return logoImage }
        logoResolved = true
        for root in searchRoots {
            let candidate = root.appendingPathComponent("icons/logo.png")
            if let img = NSImage(contentsOf: candidate) {
                logoImage = img
                return img
            }
        }
        return nil
    }

    func toolIcon(for toolId: String) -> NSImage? {
        let key = toolId.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard !key.isEmpty else { return nil }
        if let cached = iconCache[key] { return cached }
        if missingKeys.contains(key) { return nil }

        let filenameCandidates: [String]
        switch key {
        case "claude", "claude-code":
            filenameCandidates = ["claude-desktop.png", "claude-magpie.png"]
        default:
            filenameCandidates = ["\(key).png"]
        }

        for root in searchRoots {
            let toolsDir = root.appendingPathComponent("icons/tools")
            for name in filenameCandidates {
                let url = toolsDir.appendingPathComponent(name)
                if let img = NSImage(contentsOf: url) {
                    iconCache[key] = img
                    return img
                }
            }
        }
        missingKeys.insert(key)
        return nil
    }
}

final class StatusBarPopoverModel: ObservableObject {
    @Published var snapshot: LiveSnapshotBrief?
    @Published var nowMs: Int64 = Int64(Date().timeIntervalSince1970 * 1000)
    @Published var isRefreshing: Bool = false
    @Published var notifyOnWaiting: Bool = true
    @Published var notifyOnFinished: Bool = false
    @Published var muteUntil: Date?

    var onOpenSession: (LiveSessionBrief) -> Void = { _ in }
    var onMarkSessionDone: (LiveSessionBrief) -> Void = { _ in }
    var onOpenIdleTool: (_ machineId: String, _ isLocal: Bool, _ canRemoteOpenLan: Bool, _ tool: String) -> Void = { _, _, _, _ in }
    var onRefresh: () -> Void = {}
    var onShowNotificationMenu: () -> Void = {}
    var onOpenMainWindow: () -> Void = {}
    var onQuitApp: () -> Void = {}

    var muteMinutesRemaining: Int? {
        guard let until = muteUntil else { return nil }
        let remaining = until.timeIntervalSinceNow
        guard remaining > 0 else { return nil }
        return max(1, Int(ceil(remaining / 60.0)))
    }
}

private func resolvedSymbolName(_ preferred: String, fallback: String = "desktopcomputer") -> String {
    if NSImage(systemSymbolName: preferred, accessibilityDescription: nil) != nil {
        return preferred
    }
    return fallback
}

private func compactIdleToolName(tool: String, label: String) -> String {
    switch tool.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() {
    case "claude-magpie", "claude-desktop":
        return "Claude"
    case "chatgpt-web":
        return "ChatGPT"
    default:
        return label
    }
}

private func mutedDotColor(for status: LiveSessionStatus) -> Color {
    switch status {
    case .waiting:
        return Color(red: 0.85, green: 0.45, blue: 0.50)
    case .unread:
        return Color(red: 0.80, green: 0.62, blue: 0.35)
    case .working:
        return Color(red: 0.46, green: 0.67, blue: 0.85)
    case .idle:
        return Color.secondary.opacity(0.6)
    }
}

struct StatusBarPopoverView: View {
    @ObservedObject var model: StatusBarPopoverModel
    @Environment(\.colorScheme) private var colorScheme
    @State private var collapsedMachineIds: Set<String> = []

    private var dividerColor: Color {
        Color.primary.opacity(colorScheme == .dark ? 0.09 : 0.08)
    }

    var body: some View {
        VStack(spacing: 0) {
            headerBar
            dividerColor.frame(height: 0.75)
            contentArea
            dividerColor.frame(height: 0.75)
            footerBar
        }
        .frame(width: 404)
        .background(Color.clear)
    }

    // MARK: - Header

    private var headerBar: some View {
        HStack(spacing: 8) {
            if let logo = StatusBarAssetCache.shared.appLogo() {
                Image(nsImage: logo)
                    .resizable()
                    .interpolation(.high)
                    .aspectRatio(contentMode: .fit)
                    .frame(width: 17, height: 17)
                    .clipShape(RoundedRectangle(cornerRadius: 4, style: .continuous))
            } else {
                Image(systemName: "square.stack.3d.up.fill")
                    .font(.system(size: 13, weight: .semibold))
                    .foregroundColor(.primary.opacity(0.85))
            }

            VStack(alignment: .leading, spacing: 1) {
                Text("工作台")
                    .font(.system(size: 12.5, weight: .semibold))
                    .foregroundColor(.primary)

                Text(headerSubtitle)
                    .font(.system(size: 10.5, weight: .regular))
                    .foregroundColor(.secondary)
                    .monospacedDigit()
                    .lineLimit(1)
            }

            Spacer(minLength: 8)

            HStack(spacing: 4) {
                PopoverIconButton(
                    systemName: "arrow.clockwise",
                    tooltip: "立即刷新状态",
                    isSpinning: model.isRefreshing,
                    action: { model.onRefresh() }
                )

                notificationMenuButton

                PopoverIconButton(
                    systemName: "macwindow",
                    tooltip: "打开主工作台窗口",
                    action: { model.onOpenMainWindow() }
                )
            }
        }
        .padding(.horizontal, 12)
        .padding(.vertical, 9)
    }

    private var headerSubtitle: String {
        guard let snap = model.snapshot else {
            return "正在连接本地服务…"
        }
        var parts: [String] = []
        if snap.waitingCount > 0 { parts.append("\(snap.waitingCount) 待确认") }
        if snap.unreadCount > 0 { parts.append("\(snap.unreadCount) 未看") }
        if snap.workingCount > 0 { parts.append("\(snap.workingCount) 运行中") }
        if parts.isEmpty {
            return snap.idleToolsCount > 0
                ? "全部空闲 · \(snap.idleToolsCount) 个常用工具待命"
                : "全部空闲"
        }
        if snap.idleToolsCount > 0 {
            parts.append("\(snap.idleToolsCount) 空闲")
        }
        return parts.joined(separator: " · ")
    }

    private var notificationMenuButton: some View {
        let isMuted = model.muteMinutesRemaining != nil
        return PopoverIconButton(
            systemName: isMuted ? "bell.slash" : "bell",
            tooltip: isMuted ? "系统通知已静音（点击调整）" : "通知设置",
            action: { model.onShowNotificationMenu() }
        )
    }

    // MARK: - Content

    @ViewBuilder
    private var contentArea: some View {
        if let snap = model.snapshot {
            if snap.machines.isEmpty {
                emptyStateView(title: "暂无活跃设备", subtitle: "打开主工作台可配置监控工具与跨机同步")
            } else {
                ScrollView(.vertical, showsIndicators: true) {
                    LazyVStack(spacing: 10) {
                        ForEach(snap.machines) { machine in
                            MachineIslandCardView(
                                machine: machine,
                                nowMs: model.nowMs,
                                isCollapsed: collapsedMachineIds.contains(machine.machineId),
                                onToggleCollapse: {
                                    if collapsedMachineIds.contains(machine.machineId) {
                                        collapsedMachineIds.remove(machine.machineId)
                                    } else {
                                        collapsedMachineIds.insert(machine.machineId)
                                    }
                                },
                                onOpenSession: { model.onOpenSession($0) },
                                onMarkSessionDone: { model.onMarkSessionDone($0) },
                                onOpenIdleTool: { tool in
                                    model.onOpenIdleTool(
                                        machine.machineId,
                                        machine.isLocal,
                                        machine.canRemoteOpenLan,
                                        tool
                                    )
                                },
                                onOpenMainWindow: { model.onOpenMainWindow() }
                            )
                        }
                    }
                    .padding(.horizontal, 10)
                    .padding(.vertical, 10)
                }
            }
        } else {
            emptyStateView(title: "正在连接本地服务…", subtitle: "稍后将自动显示各设备的活跃 Agent 会话")
        }
    }

    private func emptyStateView(title: String, subtitle: String) -> some View {
        VStack(spacing: 5) {
            Text(title)
                .font(.system(size: 12.5, weight: .medium))
                .foregroundColor(.primary.opacity(0.85))
            Text(subtitle)
                .font(.system(size: 11))
                .foregroundColor(.secondary)
                .multilineTextAlignment(.center)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .padding(.vertical, 28)
        .padding(.horizontal, 16)
    }

    // MARK: - Footer

    private var footerBar: some View {
        HStack {
            FooterTextButton(
                title: "打开完整工作台",
                systemName: "arrow.up.forward.app",
                emphasized: true,
                action: { model.onOpenMainWindow() }
            )
            Spacer()
            FooterTextButton(
                title: "退出",
                systemName: nil,
                emphasized: false,
                action: { model.onQuitApp() }
            )
        }
        .padding(.horizontal, 10)
        .padding(.vertical, 6)
    }
}

// MARK: - Machine Island Container

private struct MachineIslandCardView: View {
    let machine: LiveMachineBrief
    let nowMs: Int64
    let isCollapsed: Bool
    let onToggleCollapse: () -> Void
    let onOpenSession: (LiveSessionBrief) -> Void
    let onMarkSessionDone: (LiveSessionBrief) -> Void
    let onOpenIdleTool: (String) -> Void
    let onOpenMainWindow: () -> Void

    @Environment(\.colorScheme) private var colorScheme
    @State private var isHeaderHovered = false

    private var activeSessions: [LiveSessionBrief] {
        sortedMachineActiveSessions(for: machine)
    }

    private var idleTools: [LiveToolBrief] {
        machine.tools.filter { $0.isIdle && $0.isFavorite }
    }

    private var islandFill: Color {
        colorScheme == .dark
            ? Color.white.opacity(0.045)
            : Color.white.opacity(0.68)
    }

    private var islandBorder: Color {
        Color.primary.opacity(colorScheme == .dark ? 0.095 : 0.085)
    }

    private var presenceText: String {
        if machine.isLocal { return "本机" }
        if machine.lanConnected { return "直连" }
        if machine.liveOnline { return "iCloud" }
        return "离线"
    }

    private var machineCountsText: String {
        let waiting = activeSessions.filter { $0.status == .waiting }.count
        let unread = activeSessions.filter { $0.status == .unread }.count
        let working = activeSessions.filter { $0.status == .working }.count
        var parts: [String] = []
        if waiting > 0 { parts.append("\(waiting) 待确认") }
        if unread > 0 { parts.append("\(unread) 未看") }
        if working > 0 { parts.append("\(working) 运行中") }
        if parts.isEmpty {
            return idleTools.isEmpty ? "空闲" : "\(idleTools.count) 空闲"
        }
        return parts.joined(separator: " · ")
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            // Island Header
            Button(action: onToggleCollapse) {
                HStack(spacing: 6) {
                    Image(systemName: isCollapsed ? "chevron.right" : "chevron.down")
                        .font(.system(size: 9, weight: .semibold))
                        .foregroundColor(.secondary.opacity(0.75))
                        .frame(width: 10)

                    Image(systemName: resolvedSymbolName(machineSymbolName(for: machine.machineType)))
                        .font(.system(size: 11.5, weight: .medium))
                        .foregroundColor(.secondary)

                    Text(machine.machineName)
                        .font(.system(size: 12, weight: .semibold))
                        .foregroundColor(.primary)
                        .lineLimit(1)

                    HStack(spacing: 3) {
                        if machine.lanConnected {
                            Image(systemName: "bolt.fill")
                                .font(.system(size: 8, weight: .semibold))
                        }
                        Text(presenceText)
                            .font(.system(size: 9.5, weight: .medium))
                    }
                    .foregroundColor(.secondary)
                    .padding(.horizontal, 6)
                    .padding(.vertical, 2)
                    .background(
                        Capsule()
                            .fill(Color.primary.opacity(colorScheme == .dark ? 0.07 : 0.06))
                    )

                    Spacer(minLength: 6)

                    Text(machineCountsText)
                        .font(.system(size: 10.5, weight: .regular))
                        .foregroundColor(.secondary)
                        .monospacedDigit()
                        .lineLimit(1)
                }
                .padding(.horizontal, 10)
                .padding(.vertical, 8)
                .background(isHeaderHovered ? Color.primary.opacity(0.035) : Color.clear)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .onHover { isHeaderHovered = $0 }

            if !isCollapsed {
                Color.primary.opacity(colorScheme == .dark ? 0.065 : 0.06)
                    .frame(height: 0.75)

                VStack(alignment: .leading, spacing: 6) {
                    if !activeSessions.isEmpty {
                        ForEach(Array(activeSessions.prefix(8))) { session in
                            MiniSessionCardView(
                                session: session,
                                nowMs: nowMs,
                                onOpen: { onOpenSession(session) },
                                onMarkDone: { onMarkSessionDone(session) }
                            )
                        }

                        if activeSessions.count > 8 {
                            Button(action: onOpenMainWindow) {
                                HStack {
                                    Text("还有 \(activeSessions.count - 8) 个活跃会话，在完整工作台查看")
                                        .font(.system(size: 10.5))
                                        .foregroundColor(.secondary)
                                    Spacer()
                                    Image(systemName: "arrow.up.right")
                                        .font(.system(size: 9.5))
                                        .foregroundColor(.secondary)
                                }
                                .padding(.horizontal, 8)
                                .padding(.vertical, 5)
                            }
                            .buttonStyle(.plain)
                        }
                    } else if idleTools.isEmpty {
                        Text("当前暂无活跃会话")
                            .font(.system(size: 11))
                            .foregroundColor(.secondary.opacity(0.8))
                            .frame(maxWidth: .infinity, alignment: .center)
                            .padding(.vertical, 8)
                    }

                    if !idleTools.isEmpty {
                        if !activeSessions.isEmpty {
                            Color.primary.opacity(colorScheme == .dark ? 0.06 : 0.055)
                                .frame(height: 0.75)
                                .padding(.vertical, 2)
                        }
                        IdleToolsRowView(
                            tools: idleTools,
                            isInteractive: machine.isLocal || machine.canRemoteOpenLan,
                            isLocal: machine.isLocal,
                            machineName: machine.machineName,
                            onOpenTool: onOpenIdleTool
                        )
                    }
                }
                .padding(.horizontal, 9)
                .padding(.vertical, 8)
            }
        }
        .background(
            RoundedRectangle(cornerRadius: 12.5, style: .continuous)
                .fill(islandFill)
        )
        .overlay(
            RoundedRectangle(cornerRadius: 12.5, style: .continuous)
                .strokeBorder(islandBorder, lineWidth: 0.75)
        )
        .clipShape(RoundedRectangle(cornerRadius: 12.5, style: .continuous))
    }
}

// MARK: - Mini Session Island Card

private struct MiniSessionCardView: View {
    let session: LiveSessionBrief
    let nowMs: Int64
    let onOpen: () -> Void
    let onMarkDone: () -> Void

    @Environment(\.colorScheme) private var colorScheme
    @State private var isHovered = false
    @State private var isDoneHovered = false

    private var toolDisplayLabel: String {
        if session.runtimeKind == "cli" {
            return session.cliTerminal.isEmpty ? "\(session.toolLabel) · CLI" : "\(session.cliTerminal) · \(session.toolLabel)"
        }
        return session.toolLabel
    }

    private var briefText: String {
        let reason = session.attentionReason.trimmingCharacters(in: .whitespacesAndNewlines)
        if !reason.isEmpty { return reason }
        return session.summary.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    private var cardBackground: Color {
        if colorScheme == .dark {
            return isHovered ? Color.white.opacity(0.085) : Color.black.opacity(0.28)
        }
        return isHovered ? Color.white.opacity(0.98) : Color.white.opacity(0.84)
    }

    private var cardBorder: Color {
        if isHovered {
            return Color.primary.opacity(colorScheme == .dark ? 0.20 : 0.18)
        }
        return Color.primary.opacity(colorScheme == .dark ? 0.08 : 0.075)
    }

    private var tooltipText: String {
        var lines: [String] = [session.title]
        if !session.projectName.isEmpty {
            lines.append("环境 / 项目：\(session.projectName)")
        }
        if !briefText.isEmpty {
            lines.append(briefText)
        }
        if !session.isLocal {
            lines.append(
                session.canRemoteOpenLan
                    ? "点击通过局域网直连在「\(session.machineName)」上直接打开"
                    : "点击复制跨机打开链接并切回主工作台"
            )
        }
        return lines.joined(separator: "\n")
    }

    var body: some View {
        let elapsed = formatElapsedShort(sinceMs: session.statusSinceMs, nowMs: nowMs)
        let statusText = elapsed.isEmpty
            ? statusLabelShort(for: session.status)
            : "\(statusLabelShort(for: session.status)) · \(elapsed)"

        VStack(alignment: .leading, spacing: 4) {
            // Top Row: Tool icon + Tool name + Project/environment pill + Restrained status micro-pill + hover actions
            HStack(spacing: 6) {
                ToolGlyphView(toolId: session.tool, isCli: session.runtimeKind == "cli", size: 13.5)

                Text(toolDisplayLabel)
                    .font(.system(size: 10.5, weight: .medium))
                    .foregroundColor(.secondary)
                    .lineLimit(1)

                if !session.projectName.isEmpty {
                    HStack(spacing: 3) {
                        Image(systemName: "folder")
                            .font(.system(size: 8.5, weight: .medium))
                        Text(session.projectName)
                            .font(.system(size: 9.5, weight: .medium))
                            .lineLimit(1)
                            .truncationMode(.tail)
                    }
                    .foregroundColor(.secondary.opacity(0.92))
                    .padding(.horizontal, 5)
                    .padding(.vertical, 1.5)
                    .background(
                        RoundedRectangle(cornerRadius: 4.5, style: .continuous)
                            .fill(Color.primary.opacity(colorScheme == .dark ? 0.075 : 0.055))
                    )
                    .layoutPriority(-1)
                }

                Spacer(minLength: 4)

                if isHovered {
                    Button(action: onMarkDone) {
                        Image(systemName: "checkmark")
                            .font(.system(size: 9, weight: .semibold))
                            .foregroundColor(isDoneHovered ? .primary : .secondary)
                            .frame(width: 19, height: 19)
                            .background(
                                RoundedRectangle(cornerRadius: 5, style: .continuous)
                                    .fill(Color.primary.opacity(isDoneHovered ? 0.14 : 0.07))
                            )
                    }
                    .buttonStyle(.plain)
                    .onHover { isDoneHovered = $0 }
                    .help("标记已完成")
                }

                HStack(spacing: 4.5) {
                    Circle()
                        .fill(mutedDotColor(for: session.status))
                        .frame(width: 5, height: 5)

                    Text(statusText)
                        .font(.system(size: 10, weight: .medium))
                        .foregroundColor(
                            session.status == .waiting
                                ? .primary.opacity(0.88)
                                : .secondary
                        )
                        .monospacedDigit()
                }
                .padding(.horizontal, 6.5)
                .padding(.vertical, 2.5)
                .background(
                    Capsule()
                        .fill(Color.primary.opacity(colorScheme == .dark ? 0.06 : 0.05))
                )
                .overlay(
                    Capsule()
                        .strokeBorder(Color.primary.opacity(colorScheme == .dark ? 0.075 : 0.065), lineWidth: 0.5)
                )

                if isHovered {
                    Image(systemName: "arrow.up.right")
                        .font(.system(size: 9.5, weight: .semibold))
                        .foregroundColor(.secondary)
                }
            }

            // Title
            Text(session.title)
                .font(.system(size: 12.5, weight: .medium))
                .foregroundColor(.primary)
                .lineLimit(1)
                .truncationMode(.tail)

            // Compact 1-line brief / reason
            if !briefText.isEmpty {
                Text(briefText)
                    .font(.system(size: 11, weight: .regular))
                    .foregroundColor(.secondary)
                    .lineLimit(1)
                    .truncationMode(.tail)
            }
        }
        .padding(.horizontal, 9.5)
        .padding(.vertical, 8)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(
            RoundedRectangle(cornerRadius: 9.5, style: .continuous)
                .fill(cardBackground)
        )
        .overlay(
            RoundedRectangle(cornerRadius: 9.5, style: .continuous)
                .strokeBorder(cardBorder, lineWidth: 0.75)
        )
        .contentShape(RoundedRectangle(cornerRadius: 9.5, style: .continuous))
        .onTapGesture(perform: onOpen)
        .onHover { hovering in
            withAnimation(.easeOut(duration: 0.12)) {
                isHovered = hovering
            }
        }
        .help(tooltipText)
    }
}

// MARK: - Idle Tools Compact Strip

private struct IdleToolsRowView: View {
    let tools: [LiveToolBrief]
    let isInteractive: Bool
    let isLocal: Bool
    let machineName: String
    let onOpenTool: (String) -> Void

    private var columns: [GridItem] {
        let count = min(max(tools.count, 3), 4)
        return Array(repeating: GridItem(.flexible(), spacing: 6), count: count)
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 5) {
            Text("空闲可用")
                .font(.system(size: 10, weight: .medium))
                .foregroundColor(.secondary.opacity(0.8))
                .padding(.horizontal, 1)

            LazyVGrid(columns: columns, alignment: .leading, spacing: 6) {
                ForEach(tools) { tool in
                    IdleToolChipView(
                        tool: tool,
                        isInteractive: isInteractive,
                        tooltip: isInteractive
                            ? (isLocal ? "打开 \(tool.label)" : "在「\(machineName)」上直接打开 \(tool.label)")
                            : "\(tool.label) 当前空闲（开启局域网直连后可一键远程打开）",
                        onTap: { onOpenTool(tool.tool) }
                    )
                }
            }
        }
    }
}

private struct IdleToolChipView: View {
    let tool: LiveToolBrief
    let isInteractive: Bool
    let tooltip: String
    let onTap: () -> Void

    @Environment(\.colorScheme) private var colorScheme
    @State private var isHovered = false

    var body: some View {
        let chip = HStack(spacing: 5) {
            ToolGlyphView(toolId: tool.tool, isCli: false, size: 12.5)
            Text(compactIdleToolName(tool: tool.tool, label: tool.label))
                .font(.system(size: 11, weight: .medium))
                .foregroundColor(
                    isInteractive
                        ? (isHovered ? .primary : .primary.opacity(0.84))
                        : .secondary
                )
                .lineLimit(1)
            Spacer(minLength: 0)
            if isInteractive && isHovered {
                Image(systemName: "arrow.up.right")
                    .font(.system(size: 8.5, weight: .semibold))
                    .foregroundColor(.secondary)
            }
        }
        .padding(.horizontal, 8)
        .padding(.vertical, 5)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(
            RoundedRectangle(cornerRadius: 7.5, style: .continuous)
                .fill(
                    Color.primary.opacity(
                        isInteractive && isHovered
                            ? (colorScheme == .dark ? 0.11 : 0.085)
                            : (colorScheme == .dark ? 0.045 : 0.04)
                    )
                )
        )
        .overlay(
            RoundedRectangle(cornerRadius: 7.5, style: .continuous)
                .strokeBorder(
                    Color.primary.opacity(isInteractive && isHovered ? 0.18 : 0.075),
                    lineWidth: 0.65
                )
        )

        if isInteractive {
            Button(action: onTap) {
                chip
            }
            .buttonStyle(.plain)
            .onHover { isHovered = $0 }
            .help(tooltip)
        } else {
            chip
                .opacity(0.82)
                .help(tooltip)
        }
    }
}

// MARK: - Shared Mini Chrome Controls

private struct ToolGlyphView: View {
    let toolId: String
    let isCli: Bool
    let size: CGFloat

    var body: some View {
        if let img = StatusBarAssetCache.shared.toolIcon(for: toolId) {
            Image(nsImage: img)
                .resizable()
                .interpolation(.high)
                .aspectRatio(contentMode: .fit)
                .frame(width: size, height: size)
                .clipShape(RoundedRectangle(cornerRadius: size * 0.24, style: .continuous))
        } else {
            Image(systemName: isCli ? "terminal.fill" : "sparkles")
                .font(.system(size: size * 0.82, weight: .medium))
                .foregroundColor(.secondary)
                .frame(width: size, height: size)
        }
    }
}

private final class IconSpinDriver: ObservableObject {
    static let turnDuration: Double = 0.65

    @Published private(set) var rotationDegrees: Double = 0
    private var wantsSpin = false
    private var isAnimatingTurn = false
    private var turnCompletionWorkItem: DispatchWorkItem?

    deinit {
        turnCompletionWorkItem?.cancel()
    }

    func setSpinning(_ spinning: Bool) {
        wantsSpin = spinning
        if spinning && !isAnimatingTurn {
            startNextTurn()
        }
    }

    func stopImmediately() {
        wantsSpin = false
        turnCompletionWorkItem?.cancel()
        turnCompletionWorkItem = nil
        isAnimatingTurn = false
    }

    private func startNextTurn() {
        turnCompletionWorkItem?.cancel()
        isAnimatingTurn = true
        rotationDegrees += 360

        let work = DispatchWorkItem { [weak self] in
            guard let self = self else { return }
            self.turnCompletionWorkItem = nil
            if self.wantsSpin {
                self.startNextTurn()
            } else {
                self.isAnimatingTurn = false
            }
        }
        turnCompletionWorkItem = work
        DispatchQueue.main.asyncAfter(deadline: .now() + Self.turnDuration, execute: work)
    }
}

private struct PopoverIconButton: View {
    let systemName: String
    let tooltip: String
    var isSpinning: Bool = false
    let action: () -> Void

    @State private var isHovered = false
    @StateObject private var spinDriver = IconSpinDriver()

    var body: some View {
        Button(action: action) {
            Image(systemName: systemName)
                .font(.system(size: 11.5, weight: .medium))
                .foregroundColor(isHovered ? .primary : .secondary)
                .rotationEffect(.degrees(spinDriver.rotationDegrees))
                .animation(.linear(duration: IconSpinDriver.turnDuration), value: spinDriver.rotationDegrees)
                .frame(width: 24, height: 24)
                .background(
                    RoundedRectangle(cornerRadius: 6, style: .continuous)
                        .fill(Color.primary.opacity(isHovered ? 0.10 : 0.0))
                )
        }
        .buttonStyle(.plain)
        .onHover { isHovered = $0 }
        .onAppear {
            if isSpinning {
                spinDriver.setSpinning(true)
            }
        }
        .onChange(of: isSpinning) { spinning in
            spinDriver.setSpinning(spinning)
        }
        .onDisappear {
            spinDriver.stopImmediately()
        }
        .help(tooltip)
    }
}

private struct FooterTextButton: View {
    let title: String
    let systemName: String?
    let emphasized: Bool
    let action: () -> Void

    @State private var isHovered = false

    var body: some View {
        Button(action: action) {
            HStack(spacing: 5) {
                if let sym = systemName {
                    Image(systemName: sym)
                        .font(.system(size: 11, weight: .medium))
                }
                Text(title)
                    .font(.system(size: 11.5, weight: emphasized ? .medium : .regular))
            }
            .foregroundColor(
                emphasized
                    ? (isHovered ? .primary : .primary.opacity(0.86))
                    : (isHovered ? .primary : .secondary)
            )
            .padding(.horizontal, 8)
            .padding(.vertical, 4.5)
            .background(
                RoundedRectangle(cornerRadius: 6.5, style: .continuous)
                    .fill(Color.primary.opacity(isHovered ? 0.09 : 0.0))
            )
        }
        .buttonStyle(.plain)
        .onHover { isHovered = $0 }
    }
}
