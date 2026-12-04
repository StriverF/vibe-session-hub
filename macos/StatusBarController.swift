import AppKit
import Foundation
import SwiftUI
import UserNotifications

final class StatusBarController: NSObject, NSPopoverDelegate, UNUserNotificationCenterDelegate {
    private let hubPort: Int
    private let onShowMainWindow: () -> Void
    private let onQuitApp: () -> Void
    private let onOpenLocalAntigravity: (_ sessionId: String, _ title: String, _ cwd: String) -> Void

    private let popoverWidth: CGFloat = 404.0
    private var statusItem: NSStatusItem?
    private let popover = NSPopover()
    private let popoverModel = StatusBarPopoverModel()
    private var hostingController: NSHostingController<StatusBarPopoverView>?
    private var outsideClickMonitor: Any?
    private var escapeKeyMonitor: Any?

    private var pollTimer: Timer?
    private var latestSnapshot: LiveSnapshotBrief?
    private var planner = NotificationPlanner(
        notifyOnWaiting: true,
        notifyOnFinished: false,
        finishedDebounceSec: 5.0
    )
    private var notificationCenterConfigured = false
    private var hasRequestedNotificationAuth = false
    private var refreshCoordinator = SnapshotRefreshCoordinator()
    private var manualRefreshStartedAt: Date?
    private var manualRefreshStopWorkItem: DispatchWorkItem?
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
        wirePopoverCallbacks()
    }

    private func endpointURL(_ pathWithQuery: String) -> URL {
        return URL(string: "http://127.0.0.1:\(hubPort)\(pathWithQuery)")!
    }

    func start() {
        isStopped = false
        setupPopover()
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
        stopManualRefreshSpinnerImmediately()
        closePopover()
        pollTimer?.invalidate()
        pollTimer = nil
        if let item = statusItem {
            NSStatusBar.system.removeStatusItem(item)
            statusItem = nil
        }
    }

    func refreshNow(userInitiated: Bool = false) {
        fetchPreferencesAsync()
        pollSnapshotAsync(trigger: userInitiated ? .manualButton : .lifecycle)
    }

    // MARK: - Popover & Status Item Setup

    private func wirePopoverCallbacks() {
        popoverModel.onOpenSession = { [weak self] session in
            self?.closePopover()
            self?.openSessionFromMenuOrNotification(session)
        }
        popoverModel.onMarkSessionDone = { [weak self] session in
            self?.markSessionDoneFromPopover(session)
        }
        popoverModel.onOpenIdleTool = { [weak self] machineId, isLocal, canRemoteOpenLan, tool in
            self?.closePopover()
            self?.openIdleTool(
                machineId: machineId,
                isLocal: isLocal,
                canRemoteOpenLan: canRemoteOpenLan,
                tool: tool
            )
        }
        popoverModel.onRefresh = { [weak self] in
            self?.refreshNow(userInitiated: true)
        }
        popoverModel.onShowNotificationMenu = { [weak self] in
            self?.showNotificationSettingsMenu()
        }
        popoverModel.onOpenMainWindow = { [weak self] in
            self?.closePopover()
            self?.onShowMainWindow()
        }
        popoverModel.onQuitApp = { [weak self] in
            self?.closePopover()
            self?.onQuitApp()
        }
    }

    private func setupPopover() {
        let controller = NSHostingController(rootView: StatusBarPopoverView(model: popoverModel))
        controller.view.wantsLayer = true
        self.hostingController = controller

        popover.behavior = .transient
        popover.animates = true
        popover.delegate = self
        popover.contentViewController = controller
        popover.contentSize = NSSize(
            width: popoverWidth,
            height: CGFloat(computePopoverHeight(snapshot: latestSnapshot))
        )
    }

    private func setupStatusItem() {
        let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        if let button = item.button {
            button.target = self
            button.action = #selector(handleStatusBarButtonClick(_:))
            button.sendAction(on: [.leftMouseUp, .rightMouseUp])
        }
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
        button.contentTintColor = nil

        if presentation.badgeText.isEmpty {
            button.imagePosition = .imageOnly
            button.attributedTitle = NSAttributedString(string: "")
            return
        }

        // Restrained monochrome menu-bar digit matching native macOS template tint (no red/colored badge text).
        button.imagePosition = .imageLeading
        let attrs: [NSAttributedString.Key: Any] = [
            .font: NSFont.monospacedDigitSystemFont(ofSize: 11.5, weight: .medium),
        ]
        button.attributedTitle = NSAttributedString(string: " \(presentation.badgeText)", attributes: attrs)
    }

    // MARK: - Popover Presentation & Dismissal

    @objc private func handleStatusBarButtonClick(_ sender: NSStatusBarButton) {
        if let event = NSApp.currentEvent,
           event.type == .rightMouseUp
            || (event.type == .leftMouseUp && event.modifierFlags.contains(.control)) {
            closePopover()
            showQuickContextMenu(for: sender)
            return
        }
        togglePopover()
    }

    private func togglePopover() {
        if popover.isShown {
            closePopover()
        } else {
            showPopover()
        }
    }

    private func showPopover() {
        guard let button = statusItem?.button else { return }
        syncModelNotificationState()
        popoverModel.nowMs = Int64(Date().timeIntervalSince1970 * 1000)
        updatePopoverSize()

        popover.show(relativeTo: button.bounds, of: button, preferredEdge: .minY)
        popover.contentViewController?.view.window?.makeKey()
        installDismissMonitors()

        fetchPreferencesAsync()
        pollSnapshotAsync(trigger: .popoverOpen)
    }

    private func closePopover() {
        removeDismissMonitors()
        stopManualRefreshSpinnerImmediately()
        if popover.isShown {
            popover.performClose(nil)
        }
    }

    func popoverDidClose(_ notification: Notification) {
        removeDismissMonitors()
        stopManualRefreshSpinnerImmediately()
    }

    private func updatePopoverSize() {
        let targetHeight = CGFloat(computePopoverHeight(snapshot: latestSnapshot))
        let newSize = NSSize(width: popoverWidth, height: targetHeight)
        if abs(popover.contentSize.height - newSize.height) > 2.0
            || abs(popover.contentSize.width - newSize.width) > 1.0 {
            popover.contentSize = newSize
        }
    }

    private func installDismissMonitors() {
        removeDismissMonitors()
        outsideClickMonitor = NSEvent.addGlobalMonitorForEvents(
            matching: [.leftMouseDown, .rightMouseDown]
        ) { [weak self] _ in
            guard let self = self, self.popover.isShown else { return }
            self.closePopover()
        }
        escapeKeyMonitor = NSEvent.addLocalMonitorForEvents(matching: .keyDown) { [weak self] event in
            if event.keyCode == 53, let self = self, self.popover.isShown {
                self.closePopover()
                return nil
            }
            return event
        }
    }

    private func removeDismissMonitors() {
        if let monitor = outsideClickMonitor {
            NSEvent.removeMonitor(monitor)
            outsideClickMonitor = nil
        }
        if let monitor = escapeKeyMonitor {
            NSEvent.removeMonitor(monitor)
            escapeKeyMonitor = nil
        }
    }

    private func showQuickContextMenu(for button: NSStatusBarButton) {
        let menu = NSMenu()
        menu.autoenablesItems = false

        let openItem = NSMenuItem(
            title: "打开 Vibe Session Hub 工作台",
            action: #selector(openMainWindowAction),
            keyEquivalent: ""
        )
        openItem.target = self
        menu.addItem(openItem)

        let refreshItem = NSMenuItem(
            title: "立即刷新状态",
            action: #selector(refreshNowAction),
            keyEquivalent: ""
        )
        refreshItem.target = self
        menu.addItem(refreshItem)

        menu.addItem(NSMenuItem.separator())

        let waitingItem = NSMenuItem(
            title: "待确认时发送系统通知",
            action: #selector(toggleNotifyOnWaiting),
            keyEquivalent: ""
        )
        waitingItem.target = self
        waitingItem.state = planner.notifyOnWaiting ? .on : .off
        menu.addItem(waitingItem)

        let finishedItem = NSMenuItem(
            title: "任务跑完时发送系统通知",
            action: #selector(toggleNotifyOnFinished),
            keyEquivalent: ""
        )
        finishedItem.target = self
        finishedItem.state = planner.notifyOnFinished ? .on : .off
        menu.addItem(finishedItem)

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
            menu.addItem(unmuteItem)
        } else {
            let muteItem = NSMenuItem(
                title: "静音 1 小时",
                action: #selector(toggleMuteOneHour),
                keyEquivalent: ""
            )
            muteItem.target = self
            menu.addItem(muteItem)
        }

        menu.addItem(NSMenuItem.separator())

        let quitItem = NSMenuItem(
            title: "退出 Vibe Session Hub",
            action: #selector(quitAppAction),
            keyEquivalent: "q"
        )
        quitItem.target = self
        menu.addItem(quitItem)

        statusItem?.menu = menu
        button.performClick(nil)
        statusItem?.menu = nil
    }

    private func showNotificationSettingsMenu() {
        let menu = NSMenu()
        menu.autoenablesItems = false

        let waitingItem = NSMenuItem(
            title: "待确认时发送系统通知",
            action: #selector(toggleNotifyOnWaiting),
            keyEquivalent: ""
        )
        waitingItem.target = self
        waitingItem.state = planner.notifyOnWaiting ? .on : .off
        menu.addItem(waitingItem)

        let finishedItem = NSMenuItem(
            title: "任务跑完时发送系统通知",
            action: #selector(toggleNotifyOnFinished),
            keyEquivalent: ""
        )
        finishedItem.target = self
        finishedItem.state = planner.notifyOnFinished ? .on : .off
        menu.addItem(finishedItem)

        menu.addItem(NSMenuItem.separator())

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
            menu.addItem(unmuteItem)
        } else {
            let muteItem = NSMenuItem(
                title: "静音 1 小时",
                action: #selector(toggleMuteOneHour),
                keyEquivalent: ""
            )
            muteItem.target = self
            menu.addItem(muteItem)
        }

        menu.popUp(positioning: nil, at: NSEvent.mouseLocation, in: nil)
    }

    private func syncModelNotificationState() {
        popoverModel.notifyOnWaiting = planner.notifyOnWaiting
        popoverModel.notifyOnFinished = planner.notifyOnFinished
        popoverModel.muteUntil = planner.muteUntil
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
                self.syncModelNotificationState()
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

    private func beginManualRefreshSpinner() {
        guard popover.isShown else { return }
        manualRefreshStopWorkItem?.cancel()
        manualRefreshStopWorkItem = nil
        manualRefreshStartedAt = Date()
        popoverModel.isRefreshing = true
    }

    private func finishManualRefreshSpinnerIfNeeded() {
        guard popoverModel.isRefreshing else { return }
        let minVisibleDuration: TimeInterval = 0.25
        let elapsed = manualRefreshStartedAt.map { Date().timeIntervalSince($0) } ?? minVisibleDuration
        let remaining = minVisibleDuration - elapsed
        manualRefreshStopWorkItem?.cancel()
        if remaining <= 0.01 || !popover.isShown {
            manualRefreshStopWorkItem = nil
            manualRefreshStartedAt = nil
            popoverModel.isRefreshing = false
            return
        }
        let work = DispatchWorkItem { [weak self] in
            guard let self = self else { return }
            self.manualRefreshStopWorkItem = nil
            self.manualRefreshStartedAt = nil
            self.popoverModel.isRefreshing = false
        }
        manualRefreshStopWorkItem = work
        DispatchQueue.main.asyncAfter(deadline: .now() + remaining, execute: work)
    }

    private func stopManualRefreshSpinnerImmediately() {
        manualRefreshStopWorkItem?.cancel()
        manualRefreshStopWorkItem = nil
        manualRefreshStartedAt = nil
        refreshCoordinator.resetSpinnerForHiddenPopover()
        popoverModel.isRefreshing = false
    }

    private func pollSnapshotAsync(trigger: SnapshotRefreshTrigger = .backgroundPoll) {
        if !Thread.isMainThread {
            DispatchQueue.main.async { [weak self] in
                self?.pollSnapshotAsync(trigger: trigger)
            }
            return
        }
        guard !isStopped else { return }

        let plan = refreshCoordinator.request(trigger, popoverShown: popover.isShown)
        if plan.shouldShowSpinner {
            beginManualRefreshSpinner()
        }
        guard plan.shouldStartFetch else { return }

        let path = plan.forceBackendRefresh ? "/api/live/snapshot?refresh=1" : "/api/live/snapshot"
        var req = URLRequest(
            url: endpointURL(path),
            cachePolicy: .reloadIgnoringLocalAndRemoteCacheData,
            timeoutInterval: 2.5
        )
        req.httpMethod = "GET"

        URLSession.shared.dataTask(with: req) { [weak self] data, resp, _ in
            defer {
                DispatchQueue.main.async { [weak self] in
                    guard let self = self else { return }
                    let completion = self.refreshCoordinator.completeFetch(
                        popoverShown: self.popover.isShown
                    )
                    if completion.shouldFinishSpinner {
                        self.finishManualRefreshSpinnerIfNeeded()
                    }
                    if let followUp = completion.followUpTrigger, !self.isStopped {
                        self.pollSnapshotAsync(trigger: followUp)
                    }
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
                self.popoverModel.snapshot = parsed
                self.popoverModel.nowMs = Int64(Date().timeIntervalSince1970 * 1000)
                if self.popover.isShown {
                    self.updatePopoverSize()
                }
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

    // MARK: - Actions

    @objc private func openMainWindowAction() {
        onShowMainWindow()
    }

    @objc private func refreshNowAction() {
        refreshNow()
    }

    @objc private func quitAppAction() {
        onQuitApp()
    }

    @objc private func toggleNotifyOnWaiting() {
        planner.notifyOnWaiting.toggle()
        syncModelNotificationState()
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
        syncModelNotificationState()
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
        syncModelNotificationState()
    }

    private func markSessionDoneFromPopover(_ session: LiveSessionBrief) {
        postLocalJSON(
            path: "/api/live/done",
            body: [
                "uid": session.uid,
                "updated_at": session.updatedAtMs,
                "undo": false,
            ],
            completion: { [weak self] _ in
                self?.pollSnapshotAsync(trigger: .sessionAction)
            }
        )
    }

    private func openIdleTool(
        machineId: String,
        isLocal: Bool,
        canRemoteOpenLan: Bool,
        tool: String
    ) {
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
