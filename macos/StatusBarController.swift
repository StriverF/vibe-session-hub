import AppKit
import Foundation
import UserNotifications

private final class StatusMenuPayload: NSObject {
    enum Kind {
        case openSession(LiveSessionBrief)
        case openIdleTool(machineId: String, isLocal: Bool, canRemoteOpenLan: Bool, tool: String, label: String)
    }

    let kind: Kind

    init(_ kind: Kind) {
        self.kind = kind
        super.init()
    }
}

final class StatusBarController: NSObject, NSMenuDelegate, UNUserNotificationCenterDelegate {
    private let hubPort: Int
    private let onShowMainWindow: () -> Void
    private let onQuitApp: () -> Void
    private let onOpenLocalAntigravity: (_ sessionId: String, _ title: String, _ cwd: String) -> Void

    private var statusItem: NSStatusItem?
    private let statusMenu = NSMenu()
    private var pollTimer: Timer?
    private var latestSnapshot: LiveSnapshotBrief?
    private var planner = NotificationPlanner(
        notifyOnWaiting: true,
        notifyOnFinished: false,
        finishedDebounceSec: 5.0
    )
    private var notificationCenterConfigured = false
    private var hasRequestedNotificationAuth = false
    private var isFetchingSnapshot = false
    private var isStopped = false

    private static var supportsUserNotifications: Bool {
        Bundle.main.bundleURL.pathExtension.lowercased() == "app"
            && !(Bundle.main.bundleIdentifier ?? "").isEmpty
    }

    init(
        hubPort: Int,
        onShowMainWindow: @escaping () -> Void,
        onQuitApp: @escaping () -> Void,
        onOpenLocalAntigravity: @escaping (_ sessionId: String, _ title: String, _ cwd: String) -> Void
    ) {
        self.hubPort = hubPort
        self.onShowMainWindow = onShowMainWindow
        self.onQuitApp = onQuitApp
        self.onOpenLocalAntigravity = onOpenLocalAntigravity
        super.init()
    }

    private func endpointURL(_ pathWithQuery: String) -> URL {
        return URL(string: "http://127.0.0.1:\(hubPort)\(pathWithQuery)")!
    }

    func start() {
        isStopped = false
        setupStatusItem()
        configureNotificationCenterIfSupported()
        fetchPreferencesAsync()
        pollSnapshotAsync()

        pollTimer?.invalidate()
        let timer = Timer(timeInterval: 3.0, repeats: true) { [weak self] _ in
            self?.pollSnapshotAsync()
        }
        RunLoop.main.add(timer, forMode: .common)
        pollTimer = timer
    }

    func stop() {
        isStopped = true
        pollTimer?.invalidate()
        pollTimer = nil
        if let item = statusItem {
            NSStatusBar.system.removeStatusItem(item)
            statusItem = nil
        }
    }

    func refreshNow() {
        fetchPreferencesAsync()
        pollSnapshotAsync()
    }

    private func setupStatusItem() {
        let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        statusMenu.delegate = self
        statusMenu.autoenablesItems = false
        item.menu = statusMenu
        statusItem = item
        applyStatusBarPresentation(computeStatusBarPresentation(snapshot: nil))
    }

    private func configureNotificationCenterIfSupported() {
        guard Self.supportsUserNotifications, !notificationCenterConfigured else { return }
        notificationCenterConfigured = true
        let center = UNUserNotificationCenter.current()
        center.delegate = self
    }

    private func ensureNotificationAuthorizationIfNeeded() {
        guard Self.supportsUserNotifications,
              !hasRequestedNotificationAuth,
              (planner.notifyOnWaiting || planner.notifyOnFinished) else {
            return
        }
        hasRequestedNotificationAuth = true
        let center = UNUserNotificationCenter.current()
        center.getNotificationSettings { settings in
            guard settings.authorizationStatus == .notDetermined else { return }
            center.requestAuthorization(options: [.alert, .sound]) { _, err in
                if let err = err {
                    NSLog("VibeSessionHub: notification authorization error: %@", err.localizedDescription)
                }
            }
        }
    }

    private func makeStatusBarSymbolImage() -> NSImage? {
        let cfg = NSImage.SymbolConfiguration(pointSize: 13.0, weight: .medium)
        let image = NSImage(systemSymbolName: "square.stack.3d.up.fill", accessibilityDescription: "Vibe Session Hub")
            ?? NSImage(systemSymbolName: "circle.grid.2x2.fill", accessibilityDescription: "Vibe Session Hub")
        let configured = image?.withSymbolConfiguration(cfg) ?? image
        configured?.isTemplate = true
        return configured
    }

    private func applyStatusBarPresentation(_ presentation: StatusBarBadgePresentation) {
        guard let button = statusItem?.button else { return }
        button.image = makeStatusBarSymbolImage()
        button.toolTip = presentation.tooltip

        if presentation.badgeText.isEmpty {
            button.imagePosition = .imageOnly
            button.attributedTitle = NSAttributedString(string: "")
            return
        }

        let badgeColor: NSColor
        switch presentation.tone {
        case .waiting:
            badgeColor = .systemRed
        case .unread:
            badgeColor = .systemOrange
        case .working:
            badgeColor = .systemBlue
        case .idle:
            badgeColor = .secondaryLabelColor
        }

        button.imagePosition = .imageLeading
        let attrs: [NSAttributedString.Key: Any] = [
            .font: NSFont.monospacedDigitSystemFont(ofSize: 11.5, weight: .semibold),
            .foregroundColor: badgeColor,
        ]
        button.attributedTitle = NSAttributedString(string: " \(presentation.badgeText)", attributes: attrs)
    }

    // MARK: - Loopback Snapshot & Preferences Sync

    private func fetchPreferencesAsync() {
        guard !isStopped else { return }
        var req = URLRequest(
            url: endpointURL("/api/preferences"),
            cachePolicy: .reloadIgnoringLocalAndRemoteCacheData,
            timeoutInterval: 2.0
        )
        req.httpMethod = "GET"
        URLSession.shared.dataTask(with: req) { [weak self] data, resp, _ in
            guard let self = self,
                  !self.isStopped,
                  let httpResp = resp as? HTTPURLResponse,
                  httpResp.statusCode == 200,
                  let data = data,
                  let json = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else {
                return
            }
            let prefsDict = (json["preferences"] as? [String: Any]) ?? json
            let notifyWaiting = (prefsDict["notify_on_waiting"] as? Bool) ?? true
            let notifyFinished = (prefsDict["notify_on_finished"] as? Bool) ?? false
            DispatchQueue.main.async { [weak self] in
                guard let self = self, !self.isStopped else { return }
                self.planner.notifyOnWaiting = notifyWaiting
                self.planner.notifyOnFinished = notifyFinished
                self.ensureNotificationAuthorizationIfNeeded()
            }
        }.resume()
    }

    private func persistNotificationPreferences(notifyWaiting: Bool, notifyFinished: Bool) {
        let payload: [String: Any] = [
            "notify_on_waiting": notifyWaiting,
            "notify_on_finished": notifyFinished,
        ]
        postLocalJSON(path: "/api/preferences", body: payload, completion: nil)
    }

    private func pollSnapshotAsync() {
        guard !isStopped, !isFetchingSnapshot else { return }
        isFetchingSnapshot = true

        var req = URLRequest(
            url: endpointURL("/api/live/snapshot"),
            cachePolicy: .reloadIgnoringLocalAndRemoteCacheData,
            timeoutInterval: 2.5
        )
        req.httpMethod = "GET"

        URLSession.shared.dataTask(with: req) { [weak self] data, resp, _ in
            defer {
                DispatchQueue.main.async {
                    self?.isFetchingSnapshot = false
                }
            }
            guard let self = self,
                  !self.isStopped,
                  let httpResp = resp as? HTTPURLResponse,
                  httpResp.statusCode == 200,
                  let data = data,
                  let json = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
                  let parsed = parseLiveSnapshotBrief(from: json) else {
                return
            }

            DispatchQueue.main.async { [weak self] in
                guard let self = self, !self.isStopped else { return }
                self.latestSnapshot = parsed
                self.applyStatusBarPresentation(computeStatusBarPresentation(snapshot: parsed))

                let frontmostBundle = NSWorkspace.shared.frontmostApplication?.bundleIdentifier
                let notifications = self.planner.evaluate(
                    snapshot: parsed,
                    now: Date(),
                    frontmostBundleId: frontmostBundle
                )
                for notif in notifications {
                    self.deliverSystemNotification(notif)
                }
            }
        }.resume()
    }

    private func postLocalJSON(
        path: String,
        body: [String: Any],
        completion: (([String: Any]?) -> Void)?
    ) {
        guard let bodyData = try? JSONSerialization.data(withJSONObject: body, options: []) else {
            completion?(nil)
            return
        }
        var req = URLRequest(
            url: endpointURL(path),
            cachePolicy: .reloadIgnoringLocalAndRemoteCacheData,
            timeoutInterval: 6.0
        )
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.setValue("1", forHTTPHeaderField: "X-Vibe-Hub")
        req.setValue("http://127.0.0.1:\(hubPort)", forHTTPHeaderField: "Origin")
        req.httpBody = bodyData

        URLSession.shared.dataTask(with: req) { data, _, _ in
            guard let completion = completion else { return }
            let json = data.flatMap { (try? JSONSerialization.jsonObject(with: $0)) as? [String: Any] }
            DispatchQueue.main.async {
                completion(json)
            }
        }.resume()
    }

    // MARK: - Native Notifications

    private func deliverSystemNotification(_ planned: PlannedNotification) {
        guard Self.supportsUserNotifications else { return }
        ensureNotificationAuthorizationIfNeeded()

        let content = UNMutableNotificationContent()
        content.title = planned.title
        content.subtitle = planned.subtitle
        content.body = planned.body
        content.sound = .default
        content.userInfo = [
            "uid": planned.session.uid,
            "session_id": planned.session.sessionId,
            "tool": planned.session.tool,
            "tool_label": planned.session.toolLabel,
            "machine_id": planned.session.machineId,
            "machine_name": planned.session.machineName,
            "is_local": planned.session.isLocal,
            "can_remote_open_lan": planned.session.canRemoteOpenLan,
            "title": planned.session.title,
            "runtime_kind": planned.session.runtimeKind,
            "cli_terminal": planned.session.cliTerminal,
            "cli_tty": planned.session.cliTty,
            "cwd": planned.session.cwd,
            "updated_at": planned.session.updatedAtMs,
        ]

        let request = UNNotificationRequest(
            identifier: planned.identifier,
            content: content,
            trigger: nil
        )
        UNUserNotificationCenter.current().add(request) { err in
            if let err = err {
                NSLog("VibeSessionHub: failed to schedule notification: %@", err.localizedDescription)
            }
        }
    }

    func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        willPresent notification: UNNotification,
        withCompletionHandler completionHandler: @escaping (UNNotificationPresentationOptions) -> Void
    ) {
        completionHandler([.banner, .sound])
    }

    func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        didReceive response: UNNotificationResponse,
        withCompletionHandler completionHandler: @escaping () -> Void
    ) {
        defer { completionHandler() }
        let info = response.notification.request.content.userInfo
        guard let uid = info["uid"] as? String, !uid.isEmpty else {
            DispatchQueue.main.async { [weak self] in
                self?.onShowMainWindow()
            }
            return
        }

        let session = LiveSessionBrief(
            uid: uid,
            sessionId: (info["session_id"] as? String) ?? "",
            tool: (info["tool"] as? String) ?? "",
            toolLabel: (info["tool_label"] as? String) ?? "",
            machineId: (info["machine_id"] as? String) ?? "",
            machineName: (info["machine_name"] as? String) ?? "",
            isLocal: (info["is_local"] as? Bool) ?? false,
            canRemoteOpenLan: (info["can_remote_open_lan"] as? Bool) ?? false,
            title: (info["title"] as? String) ?? "",
            status: .waiting,
            attentionReason: "",
            statusSinceMs: 0,
            updatedAtMs: (info["updated_at"] as? NSNumber)?.int64Value ?? 0,
            runtimeKind: (info["runtime_kind"] as? String) ?? "desktop",
            cliTerminal: (info["cli_terminal"] as? String) ?? "",
            cliTty: (info["cli_tty"] as? String) ?? "",
            cwd: (info["cwd"] as? String) ?? ""
        )

        DispatchQueue.main.async { [weak self] in
            self?.openSessionFromMenuOrNotification(session)
        }
    }

    // MARK: - Dynamic NSMenu

    func menuNeedsUpdate(_ menu: NSMenu) {
        menu.removeAllItems()
        fetchPreferencesAsync()
        pollSnapshotAsync()

        let nowMs = Int64(Date().timeIntervalSince1970 * 1000)

        guard let snap = latestSnapshot else {
            let loadingItem = NSMenuItem(title: "Vibe Session Hub · 正在连接本地服务…", action: nil, keyEquivalent: "")
            loadingItem.isEnabled = false
            menu.addItem(loadingItem)
            menu.addItem(NSMenuItem.separator())
            appendFooterItems(to: menu)
            return
        }

        // 1. Summary header
        var headerParts: [String] = []
        if snap.waitingCount > 0 { headerParts.append("\(snap.waitingCount) 待确认") }
        if snap.unreadCount > 0 { headerParts.append("\(snap.unreadCount) 跑完未看") }
        if snap.workingCount > 0 { headerParts.append("\(snap.workingCount) 运行中") }
        headerParts.append("\(snap.idleToolsCount) 空闲")
        let summaryTitle = snap.totalActive > 0
            ? "工作台 · \(headerParts.joined(separator: " · "))"
            : "工作台 · 全部空闲（\(snap.idleToolsCount) 个常用工具待命）"
        let headerItem = NSMenuItem(title: summaryTitle, action: nil, keyEquivalent: "")
        headerItem.isEnabled = false
        menu.addItem(headerItem)
        menu.addItem(NSMenuItem.separator())

        // 2. Urgent waiting section
        if !snap.urgentWaiting.isEmpty {
            let urgentHeader = NSMenuItem(
                title: "待你确认（\(snap.urgentWaiting.count)）",
                action: nil,
                keyEquivalent: ""
            )
            urgentHeader.isEnabled = false
            menu.addItem(urgentHeader)

            for session in snap.urgentWaiting.prefix(6) {
                let item = makeSessionMenuItem(session, nowMs: nowMs, includeMachineName: !session.isLocal)
                menu.addItem(item)
            }
            menu.addItem(NSMenuItem.separator())
        }

        // 3. Per-machine sections
        for machine in snap.machines {
            let presence: String
            if machine.isLocal {
                presence = "本机"
            } else if machine.lanConnected {
                presence = "⚡ 局域网直连"
            } else if machine.liveOnline {
                presence = "iCloud"
            } else {
                presence = "离线"
            }

            let machineHeader = NSMenuItem(
                title: "\(machine.machineName) · \(presence)",
                action: nil,
                keyEquivalent: ""
            )
            machineHeader.isEnabled = false
            menu.addItem(machineHeader)

            let activeSessions = machine.tools
                .flatMap { $0.sessions }
                .sorted { a, b in
                    func rank(_ st: LiveSessionStatus) -> Int {
                        switch st {
                        case .waiting: return 0
                        case .unread: return 1
                        case .working: return 2
                        case .idle: return 3
                        }
                    }
                    let ra = rank(a.status)
                    let rb = rank(b.status)
                    if ra != rb { return ra < rb }
                    return a.updatedAtMs > b.updatedAtMs
                }

            for session in activeSessions.prefix(6) {
                menu.addItem(makeSessionMenuItem(session, nowMs: nowMs, includeMachineName: false))
            }

            if activeSessions.count > 6 {
                let moreItem = NSMenuItem(
                    title: "  还有 \(activeSessions.count - 6) 个活跃会话，点击下方打开工作台查看",
                    action: nil,
                    keyEquivalent: ""
                )
                moreItem.isEnabled = false
                menu.addItem(moreItem)
            }

            let idleTools = machine.tools.filter { $0.isIdle && $0.isFavorite }
            if !idleTools.isEmpty {
                if machine.isLocal || machine.canRemoteOpenLan {
                    let idleParent = NSMenuItem(
                        title: "  🟢 空闲可用工具（\(idleTools.count)）",
                        action: nil,
                        keyEquivalent: ""
                    )
                    let idleSubmenu = NSMenu()
                    idleSubmenu.autoenablesItems = false
                    for tool in idleTools {
                        let title = machine.isLocal
                            ? "打开 \(tool.label)"
                            : "⚡ 在 \(machine.machineName) 打开 \(tool.label)"
                        let toolItem = NSMenuItem(
                            title: title,
                            action: #selector(handleMenuAction(_:)),
                            keyEquivalent: ""
                        )
                        toolItem.target = self
                        toolItem.representedObject = StatusMenuPayload(
                            .openIdleTool(
                                machineId: machine.machineId,
                                isLocal: machine.isLocal,
                                canRemoteOpenLan: machine.canRemoteOpenLan,
                                tool: tool.tool,
                                label: tool.label
                            )
                        )
                        idleSubmenu.addItem(toolItem)
                    }
                    idleParent.submenu = idleSubmenu
                    menu.addItem(idleParent)
                } else {
                    let names = idleTools.prefix(3).map { $0.label }.joined(separator: "、")
                    let suffix = idleTools.count > 3 ? " 等" : ""
                    let idleHint = NSMenuItem(
                        title: "  🟢 \(idleTools.count) 个工具空闲（\(names)\(suffix)）",
                        action: nil,
                        keyEquivalent: ""
                    )
                    idleHint.isEnabled = false
                    menu.addItem(idleHint)
                }
            } else if activeSessions.isEmpty {
                let emptyHint = NSMenuItem(title: "  暂无活跃会话", action: nil, keyEquivalent: "")
                emptyHint.isEnabled = false
                menu.addItem(emptyHint)
            }

            menu.addItem(NSMenuItem.separator())
        }

        appendFooterItems(to: menu)
    }

    private func makeSessionMenuItem(
        _ session: LiveSessionBrief,
        nowMs: Int64,
        includeMachineName: Bool
    ) -> NSMenuItem {
        let dot: String
        switch session.status {
        case .waiting: dot = "🔴"
        case .unread: dot = "🟠"
        case .working: dot = "🔵"
        case .idle: dot = "⚪"
        }

        let hostTag = session.runtimeKind == "cli"
            ? (session.cliTerminal.isEmpty ? "CLI" : session.cliTerminal)
            : session.toolLabel
        let elapsed = formatElapsedShort(sinceMs: session.statusSinceMs, nowMs: nowMs)
        let titleCore = truncateMenuLabel(session.title, maxChars: 30)
        var parts = ["  \(dot) [\(hostTag)] \(titleCore)"]
        if includeMachineName && !session.machineName.isEmpty {
            parts.append("· \(session.machineName)")
        }
        if !elapsed.isEmpty {
            parts.append("(\(elapsed))")
        }

        let item = NSMenuItem(
            title: parts.joined(separator: " "),
            action: #selector(handleMenuAction(_:)),
            keyEquivalent: ""
        )
        item.target = self
        item.representedObject = StatusMenuPayload(.openSession(session))
        if !session.attentionReason.isEmpty {
            item.toolTip = session.attentionReason
        } else if !session.isLocal && !session.canRemoteOpenLan {
            item.toolTip = "点击复制跨机打开链接并切回工作台"
        } else if !session.isLocal && session.canRemoteOpenLan {
            item.toolTip = "点击通过局域网直连在「\(session.machineName)」上直接打开"
        }
        return item
    }

    private func appendFooterItems(to menu: NSMenu) {
        let openAppItem = NSMenuItem(
            title: "打开 Vibe Session Hub 工作台",
            action: #selector(openMainWindowAction),
            keyEquivalent: ""
        )
        openAppItem.target = self
        menu.addItem(openAppItem)

        let notifyParent = NSMenuItem(title: "通知设置", action: nil, keyEquivalent: "")
        let notifySubmenu = NSMenu()
        notifySubmenu.autoenablesItems = false

        let waitingItem = NSMenuItem(
            title: "待确认时发送系统通知",
            action: #selector(toggleNotifyOnWaiting),
            keyEquivalent: ""
        )
        waitingItem.target = self
        waitingItem.state = planner.notifyOnWaiting ? .on : .off
        notifySubmenu.addItem(waitingItem)

        let finishedItem = NSMenuItem(
            title: "任务跑完时发送系统通知",
            action: #selector(toggleNotifyOnFinished),
            keyEquivalent: ""
        )
        finishedItem.target = self
        finishedItem.state = planner.notifyOnFinished ? .on : .off
        notifySubmenu.addItem(finishedItem)

        notifySubmenu.addItem(NSMenuItem.separator())

        let now = Date()
        if let until = planner.muteUntil, until > now {
            let minsLeft = max(1, Int(ceil(until.timeIntervalSince(now) / 60.0)))
            let unmuteItem = NSMenuItem(
                title: "取消静音（剩余约 \(minsLeft) 分钟）",
                action: #selector(toggleMuteOneHour),
                keyEquivalent: ""
            )
            unmuteItem.target = self
            unmuteItem.state = .on
            notifySubmenu.addItem(unmuteItem)
        } else {
            let muteItem = NSMenuItem(
                title: "静音 1 小时",
                action: #selector(toggleMuteOneHour),
                keyEquivalent: ""
            )
            muteItem.target = self
            notifySubmenu.addItem(muteItem)
        }

        notifyParent.submenu = notifySubmenu
        menu.addItem(notifyParent)

        menu.addItem(NSMenuItem.separator())

        let quitItem = NSMenuItem(
            title: "退出 Vibe Session Hub",
            action: #selector(quitAppAction),
            keyEquivalent: "q"
        )
        quitItem.target = self
        menu.addItem(quitItem)
    }

    // MARK: - Actions

    @objc private func openMainWindowAction() {
        onShowMainWindow()
    }

    @objc private func quitAppAction() {
        onQuitApp()
    }

    @objc private func toggleNotifyOnWaiting() {
        planner.notifyOnWaiting.toggle()
        if planner.notifyOnWaiting {
            ensureNotificationAuthorizationIfNeeded()
        }
        persistNotificationPreferences(
            notifyWaiting: planner.notifyOnWaiting,
            notifyFinished: planner.notifyOnFinished
        )
    }

    @objc private func toggleNotifyOnFinished() {
        planner.notifyOnFinished.toggle()
        if planner.notifyOnFinished {
            ensureNotificationAuthorizationIfNeeded()
        }
        persistNotificationPreferences(
            notifyWaiting: planner.notifyOnWaiting,
            notifyFinished: planner.notifyOnFinished
        )
    }

    @objc private func toggleMuteOneHour() {
        let now = Date()
        if planner.isMuted(at: now) {
            planner.muteUntil = nil
        } else {
            planner.muteUntil = now.addingTimeInterval(3600)
        }
    }

    @objc private func handleMenuAction(_ sender: NSMenuItem) {
        guard let payload = sender.representedObject as? StatusMenuPayload else { return }
        switch payload.kind {
        case .openSession(let session):
            openSessionFromMenuOrNotification(session)
        case .openIdleTool(let machineId, let isLocal, let canRemoteOpenLan, let tool, _):
            if isLocal {
                postLocalJSON(path: "/api/live/open-tool", body: ["tool": tool], completion: nil)
            } else if canRemoteOpenLan {
                postLocalJSON(
                    path: "/api/lan/remote-open",
                    body: [
                        "machine_id": machineId,
                        "tool": tool,
                        "action": "open_tool",
                    ],
                    completion: nil
                )
            }
        }
    }

    private func openSessionFromMenuOrNotification(_ session: LiveSessionBrief) {
        if session.isLocal {
            if session.tool == "antigravity" && session.runtimeKind != "cli" {
                onOpenLocalAntigravity(session.sessionId, session.title, session.cwd)
                postLocalJSON(
                    path: "/api/live/ack",
                    body: [
                        "uid": session.uid,
                        "updated_at": session.updatedAtMs,
                    ],
                    completion: { [weak self] _ in
                        self?.pollSnapshotAsync()
                    }
                )
                return
            }

            postLocalJSON(
                path: "/api/open",
                body: [
                    "uid": session.uid,
                    "defer_native_ui": false,
                ],
                completion: { [weak self] _ in
                    self?.pollSnapshotAsync()
                }
            )
            return
        }

        if session.canRemoteOpenLan {
            postLocalJSON(
                path: "/api/lan/remote-open",
                body: [
                    "machine_id": session.machineId,
                    "uid": session.uid,
                    "action": "open_session",
                ],
                completion: { [weak self] _ in
                    self?.pollSnapshotAsync()
                }
            )
            return
        }

        // Remote non-LAN fallback: copy cross-Mac jump URL and surface main window
        var comps = URLComponents()
        comps.scheme = "http"
        comps.host = "127.0.0.1"
        comps.port = hubPort
        comps.path = "/jump"
        comps.queryItems = [
            URLQueryItem(name: "uid", value: session.uid),
            URLQueryItem(name: "tool", value: session.tool),
            URLQueryItem(name: "id", value: session.sessionId),
        ]
        if let jumpStr = comps.url?.absoluteString {
            NSPasteboard.general.clearContents()
            NSPasteboard.general.setString(jumpStr, forType: .string)
        }
        onShowMainWindow()
    }
}
