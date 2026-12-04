from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from hub import config as config_mod
from hub import dev_reload as dev_reload_mod
from hub import launcher as launcher_mod
from hub import live_monitor as live_mod
from hub import server as server_mod
from hub import storage as storage_mod


def _http_json(
    url: str,
    *,
    method: str = "GET",
    payload: dict | None = None,
    origin: str = "",
) -> tuple[int, dict]:
    headers: dict[str, str] = {}
    data: bytes | None = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if method != "GET":
        headers["X-Vibe-Hub"] = "1"
        if origin:
            headers["Origin"] = origin
    req = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except HTTPError as err:
        raw = err.read().decode("utf-8", errors="ignore")
        try:
            body = json.loads(raw)
        except Exception:
            body = {"raw": raw}
        return err.code, body


class TestPhase3CliAndNative(unittest.TestCase):
    def test_cli_host_terminal_detection_and_collection(self) -> None:
        procs = [
            (1, 0, "??", "/sbin/launchd"),
            # tmux chain
            (100, 1, "??", "/opt/homebrew/bin/tmux new-session -s dev"),
            (101, 100, "ttys001", "-zsh"),
            (102, 101, "ttys001", "/usr/local/bin/claude"),
            # iTerm2 chain
            (200, 1, "??", "/Applications/iTerm.app/Contents/MacOS/iTerm2"),
            (201, 200, "??", "/Applications/iTerm.app/Contents/MacOS/iTermServer-3.5.0"),
            (202, 201, "ttys004", "/bin/zsh -l"),
            (203, 202, "ttys004", "/opt/homebrew/bin/codex"),
            # Apple Terminal chain
            (300, 1, "??", "/System/Applications/Utilities/Terminal.app/Contents/MacOS/Terminal"),
            (301, 300, "ttys009", "login -pf alan"),
            (302, 301, "ttys009", "-zsh"),
            (303, 302, "ttys009", "claude --resume"),
            # Ghostty chain
            (400, 1, "??", "/Applications/Ghostty.app/Contents/MacOS/ghostty"),
            (401, 400, "ttys012", "/bin/zsh"),
            (402, 401, "ttys012", "gemini"),
            # Background desktop worker without TTY (must be ignored)
            (500, 1, "??", "/Applications/Claude.app/Contents/MacOS/claude --headless"),
            # Non-interactive version check (must be ignored)
            (501, 202, "ttys004", "claude --version"),
        ]
        cwds = {
            102: "/Users/dev/repo-tmux",
            203: "/Users/dev/repo-iterm",
            303: "/Users/dev/repo-terminal",
            402: "/Users/dev/repo-ghostty",
        }

        records = live_mod._collect_cli_terminal_live(
            ps_provider=lambda: procs,
            cwd_resolver=lambda pids: {p: cwds[p] for p in pids if p in cwds},
            machine_id="mac-local",
            machine_name="LocalMac",
            machine_type="macbook-pro",
            now_ms=1_700_000_000_000,
            disabled_tools=set(),
        )

        by_pid = {r["cli_pid"]: r for r in records}
        self.assertEqual(set(by_pid.keys()), {102, 203, 303, 402})

        self.assertEqual(by_pid[102]["cli_terminal"], "tmux")
        self.assertEqual(by_pid[102]["cli_tty"], "/dev/ttys001")
        self.assertIn("tmux", by_pid[102]["title"])

        self.assertEqual(by_pid[203]["cli_terminal"], "iTerm2")
        self.assertEqual(by_pid[203]["cli_tty"], "/dev/ttys004")
        self.assertIn("iTerm2", by_pid[203]["summary"])

        self.assertEqual(by_pid[303]["cli_terminal"], "Terminal")
        self.assertEqual(by_pid[303]["cli_tty"], "/dev/ttys009")

        self.assertEqual(by_pid[402]["cli_terminal"], "Ghostty")
        self.assertEqual(by_pid[402]["cli_tty"], "/dev/ttys012")

    def test_cli_terminal_switching_safety_and_routing(self) -> None:
        # 1. Invalid / injection TTY paths must be blocked before any subprocess call
        with mock.patch.object(launcher_mod.subprocess, "run") as mock_run:
            for bad_tty in ("", "/etc/passwd", "/dev/ttys1; rm -rf /", "/dev/ttys123456", "../ttys001"):
                res = launcher_mod.open_verified_session_locally(
                    {
                        "tool": "claude-desktop",
                        "session_id": "cli-bad",
                        "runtime_kind": "cli",
                        "cli_tty": bad_tty,
                        "cli_terminal": "iTerm2",
                    }
                )
                self.assertFalse(res["ok"])
                self.assertEqual(res["action"], "blocked")
            mock_run.assert_not_called()

        # 2. tmux pane switch + host iTerm2 client focus
        run_calls: list[list[str]] = []

        def fake_check_output(cmd, *args, **kwargs):
            if cmd[1] == "list-panes":
                return "/dev/ttys001\twork\t2\t%7\n"
            if cmd[1] == "list-clients":
                return "/dev/ttys099\tother\n"
            raise AssertionError(f"Unexpected check_output: {cmd}")

        def fake_run(cmd, *args, **kwargs):
            run_calls.append(list(cmd))
            if cmd[0] == "/usr/bin/osascript":
                return mock.Mock(returncode=0, stdout="FOUND\n", stderr="")
            return mock.Mock(returncode=0, stdout="", stderr="")

        with (
            mock.patch.object(launcher_mod, "_find_tmux_binary", return_value="/opt/homebrew/bin/tmux"),
            mock.patch.object(launcher_mod, "_is_terminal_running", side_effect=lambda name: name == "iTerm2"),
            mock.patch.object(launcher_mod.subprocess, "check_output", side_effect=fake_check_output),
            mock.patch.object(launcher_mod.subprocess, "run", side_effect=fake_run),
        ):
            res = launcher_mod.open_verified_session_locally(
                {
                    "tool": "claude-desktop",
                    "session_id": "cli-ttys001-102",
                    "runtime_kind": "cli",
                    "cli_tty": "/dev/ttys001",
                    "cli_terminal": "tmux",
                }
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["action"], "cli_tmux_switch")
            self.assertEqual(res["target"], "work:2.%7")
            self.assertIn(["/opt/homebrew/bin/tmux", "select-window", "-t", "work:2"], run_calls)
            self.assertIn(["/opt/homebrew/bin/tmux", "select-pane", "-t", "%7"], run_calls)
            self.assertIn(
                ["/opt/homebrew/bin/tmux", "switch-client", "-c", "/dev/ttys099", "-t", "work"],
                run_calls,
            )
            self.assertIn(["/usr/bin/osascript", "-", "/dev/ttys099"], run_calls)

        # 3. Direct iTerm2 TTY switch (parameterized stdin osascript)
        osascript_calls: list[tuple[list[str], str]] = []

        def fake_iterm_run(cmd, *args, **kwargs):
            osascript_calls.append((list(cmd), str(kwargs.get("input") or "")))
            return mock.Mock(returncode=0, stdout="FOUND\n", stderr="")

        with (
            mock.patch.object(launcher_mod, "_is_terminal_running", side_effect=lambda name: name == "iTerm2"),
            mock.patch.object(launcher_mod.subprocess, "run", side_effect=fake_iterm_run),
        ):
            res = launcher_mod.open_verified_session_locally(
                {
                    "tool": "codex",
                    "session_id": "cli-ttys004-203",
                    "runtime_kind": "cli",
                    "cli_tty": "ttys004",
                    "cli_terminal": "iTerm2",
                }
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["action"], "cli_iterm2_switch")
            self.assertEqual(res["target"], "/dev/ttys004")
            self.assertEqual(len(osascript_calls), 1)
            self.assertEqual(osascript_calls[0][0], ["/usr/bin/osascript", "-", "/dev/ttys004"])
            self.assertNotIn("/dev/ttys004", osascript_calls[0][1])

        # 4. Apple Terminal.app switch
        with (
            mock.patch.object(launcher_mod, "_is_terminal_running", side_effect=lambda name: name == "Terminal"),
            mock.patch.object(
                launcher_mod.subprocess,
                "run",
                return_value=mock.Mock(returncode=0, stdout="FOUND\n", stderr=""),
            ) as mock_term_run,
        ):
            res = launcher_mod.open_verified_session_locally(
                {
                    "tool": "claude-desktop",
                    "session_id": "cli-ttys009-303",
                    "runtime_kind": "cli",
                    "cli_tty": "/dev/ttys009",
                    "cli_terminal": "Terminal",
                }
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["action"], "cli_terminal_switch")
            mock_term_run.assert_called_once()
            self.assertEqual(
                mock_term_run.call_args.args[0],
                ["/usr/bin/osascript", "-", "/dev/ttys009"],
            )

        # 5. Ghostty app bundle activation fallback
        with mock.patch.object(launcher_mod, "_run_open", return_value=(True, "ok")) as mock_open:
            res = launcher_mod.open_verified_session_locally(
                {
                    "tool": "gemini",
                    "session_id": "cli-ttys012-402",
                    "runtime_kind": "cli",
                    "cli_tty": "/dev/ttys012",
                    "cli_terminal": "Ghostty",
                }
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["action"], "cli_activate_terminal")
            mock_open.assert_called_once_with(["/usr/bin/open", "-b", "com.mitchellh.ghostty"])

    def test_notification_preferences_validation_and_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = config_mod.HubPaths.from_state_dir(
                root / "state", icloud_root=root / "no-icloud"
            )
            store = storage_mod.SessionHubStore(local_only=True, paths=paths)
            live = live_mod.LiveMonitor(
                paths=paths,
                local_only=True,
                collector_paths=live_mod.LiveCollectorPaths.isolated(root / "empty_sources"),
                ps_provider=lambda: [],
                cwd_resolver=lambda pids: {},
            )
            httpd = server_mod.create_http_server(
                store=store,
                host="127.0.0.1",
                port=0,
                live_monitor=live,
            )
            port = httpd.server_address[1]
            origin = f"http://127.0.0.1:{port}"
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                status, prefs_body = _http_json(f"{origin}/api/preferences")
                self.assertEqual(status, 200)
                prefs = prefs_body["preferences"]
                self.assertTrue(prefs["notify_on_waiting"])
                self.assertFalse(prefs["notify_on_finished"])

                status_bad_w, _ = _http_json(
                    f"{origin}/api/preferences",
                    method="POST",
                    payload={"notify_on_waiting": "yes"},
                    origin=origin,
                )
                self.assertEqual(status_bad_w, 400)

                status_bad_f, _ = _http_json(
                    f"{origin}/api/preferences",
                    method="POST",
                    payload={"notify_on_finished": 1},
                    origin=origin,
                )
                self.assertEqual(status_bad_f, 400)

                status_ok, body_ok = _http_json(
                    f"{origin}/api/preferences",
                    method="POST",
                    payload={"notify_on_waiting": False, "notify_on_finished": True},
                    origin=origin,
                )
                self.assertEqual(status_ok, 200)
                self.assertFalse(body_ok["preferences"]["notify_on_waiting"])
                self.assertTrue(body_ok["preferences"]["notify_on_finished"])

                # Verify persisted to disk
                reloaded = config_mod.get_preferences(preferences_file=paths.preferences_file)
                self.assertFalse(reloaded["notify_on_waiting"])
                self.assertTrue(reloaded["notify_on_finished"])
            finally:
                httpd.shutdown()
                httpd.server_close()
                thread.join(timeout=2.0)

    def test_swift_status_bar_logic_and_notification_planner(self) -> None:
        if sys.platform != "darwin":
            self.skipTest("macOS-only Swift test")
        swiftc = shutil.which("swiftc")
        if not swiftc:
            self.skipTest("swiftc not available")

        driver_swift = r"""
import Foundation

func expect(_ cond: Bool, _ msg: String) {
    if !cond {
        fputs("FAIL: \(msg)\n", stderr)
        exit(1)
    }
}

func makeSession(
    uid: String,
    tool: String = "cursor",
    toolLabel: String = "Cursor",
    isLocal: Bool = true,
    status: LiveSessionStatus = .working,
    statusSinceMs: Int64 = 1000,
    updatedAtMs: Int64 = 1000,
    reason: String = "",
    runtimeKind: String = "desktop",
    cliTerminal: String = ""
) -> LiveSessionBrief {
    return LiveSessionBrief(
        uid: uid,
        sessionId: uid,
        tool: tool,
        toolLabel: toolLabel,
        machineId: isLocal ? "mac-local" : "mac-remote",
        machineName: isLocal ? "LocalMac" : "Mac Studio",
        isLocal: isLocal,
        canRemoteOpenLan: !isLocal,
        title: "Task \(uid)",
        status: status,
        attentionReason: reason,
        statusSinceMs: statusSinceMs,
        updatedAtMs: updatedAtMs,
        runtimeKind: runtimeKind,
        cliTerminal: cliTerminal,
        cliTty: cliTerminal.isEmpty ? "" : "/dev/ttys004",
        cwd: "/tmp"
    )
}

func makeSnap(
    waiting: Int = 0,
    unread: Int = 0,
    working: Int = 0,
    idleTools: Int = 4,
    sessions: [LiveSessionBrief] = []
) -> LiveSnapshotBrief {
    return LiveSnapshotBrief(
        waitingCount: waiting,
        unreadCount: unread,
        workingCount: working,
        idleToolsCount: idleTools,
        totalActive: waiting + unread + working,
        urgentWaiting: sessions.filter { $0.status == .waiting },
        machines: [],
        allSessions: sessions
    )
}

// 1. JSON snapshot parsing
let sampleJSON: [String: Any] = [
    "summary": [
        "waiting": 1,
        "unread": 2,
        "working": 1,
        "idle_tools": 3,
        "total_active": 4,
    ],
    "urgent_waiting": [
        [
            "uid": "mac-local:cursor:s1",
            "session_id": "s1",
            "tool": "cursor",
            "tool_label": "Cursor",
            "machine_id": "mac-local",
            "machine_name": "LocalMac",
            "is_local": true,
            "can_remote_open_lan": false,
            "title": "Confirm rate limit",
            "status": "waiting",
            "attention_reason": "Approve deployment?",
            "status_since": 2000,
            "updated_at": 2000,
            "runtime_kind": "desktop",
        ]
    ],
    "machines": [
        [
            "machine_id": "mac-local",
            "machine_name": "LocalMac",
            "is_local": true,
            "lan_connected": false,
            "can_remote_open_lan": false,
            "live_online": true,
            "tools": [
                [
                    "tool": "cursor",
                    "label": "Cursor",
                    "is_favorite": true,
                    "is_idle": false,
                    "sessions": [
                        [
                            "uid": "mac-local:cursor:s1",
                            "session_id": "s1",
                            "tool": "cursor",
                            "tool_label": "Cursor",
                            "title": "Confirm rate limit",
                            "status": "waiting",
                            "attention_reason": "Approve deployment?",
                            "project_name": "euka-work1",
                            "status_since": 2000,
                            "updated_at": 2000,
                        ]
                    ],
                ],
                [
                    "tool": "codex",
                    "label": "Codex",
                    "is_favorite": true,
                    "is_idle": true,
                    "sessions": [],
                ],
            ],
        ]
    ],
]
let parsed = parseLiveSnapshotBrief(from: sampleJSON)
expect(parsed != nil, "parseLiveSnapshotBrief should succeed")
expect(parsed!.waitingCount == 1 && parsed!.idleToolsCount == 3, "counts parsed")
expect(parsed!.machines.count == 1 && parsed!.machines[0].tools.count == 2, "machines/tools parsed")
expect(parsed!.allSessions.count == 1 && parsed!.allSessions[0].isLocal, "session deduped and inherited isLocal")
expect(parsed!.allSessions[0].projectName == "euka-work1", "project_name parsed for session card")

// 2. Single highest-priority badge presentation
let presWaiting = computeStatusBarPresentation(snapshot: makeSnap(waiting: 2, unread: 3, working: 1))
expect(presWaiting.tone == .waiting && presWaiting.badgeText == "2", "waiting has top priority")

let presUnread = computeStatusBarPresentation(snapshot: makeSnap(waiting: 0, unread: 3, working: 5))
expect(presUnread.tone == .unread && presUnread.badgeText == "3", "unread beats working")

let presWorking = computeStatusBarPresentation(snapshot: makeSnap(waiting: 0, unread: 0, working: 4))
expect(presWorking.tone == .working && presWorking.badgeText == "4", "working shown when no waiting/unread")

let presIdle = computeStatusBarPresentation(snapshot: makeSnap(waiting: 0, unread: 0, working: 0, idleTools: 5))
expect(presIdle.tone == .idle && presIdle.badgeText == "", "idle has empty badge text")

// 3. Restrained edge-triggered NotificationPlanner
var planner = NotificationPlanner(notifyOnWaiting: true, notifyOnFinished: false, finishedDebounceSec: 5.0)
let t0 = Date(timeIntervalSince1970: 1_700_000_000)

// Baseline poll must NOT emit even for already-waiting sessions
let existingWait = makeSession(uid: "u0", status: .waiting, statusSinceMs: 900, reason: "Existing")
let run1 = makeSession(uid: "u1", tool: "cursor", isLocal: true, status: .working, statusSinceMs: 1000)
let out0 = planner.evaluate(snapshot: makeSnap(waiting: 1, working: 1, sessions: [existingWait, run1]), now: t0, frontmostBundleId: nil)
expect(out0.isEmpty, "baseline poll must not emit notifications")

// New waiting edge for local Cursor while Cursor IS frontmost -> suppressed by DND!
let waitLocalSuppressed = makeSession(uid: "u1", tool: "cursor", isLocal: true, status: .waiting, statusSinceMs: 2000, reason: "Need confirm")
let out1 = planner.evaluate(
    snapshot: makeSnap(waiting: 2, sessions: [existingWait, waitLocalSuppressed]),
    now: t0.addingTimeInterval(3),
    frontmostBundleId: "com.todesktop.230313mzl4w4u92"
)
expect(out1.isEmpty, "local waiting session suppressed when target app is frontmost")

// Same waiting edge when user switches away later -> NOT re-emitted (already seen dedupKey)
let out1b = planner.evaluate(
    snapshot: makeSnap(waiting: 2, sessions: [existingWait, waitLocalSuppressed]),
    now: t0.addingTimeInterval(6),
    frontmostBundleId: "com.apple.Safari"
)
expect(out1b.isEmpty, "already-seen waiting edge must not re-fire")

// Brand-new waiting edge on REMOTE Mac while Cursor IS frontmost locally -> MUST NOT be suppressed!
let waitRemote = makeSession(uid: "r1", tool: "cursor", isLocal: false, status: .waiting, statusSinceMs: 3000, reason: "Remote plan")
let out2 = planner.evaluate(
    snapshot: makeSnap(waiting: 3, sessions: [existingWait, waitLocalSuppressed, waitRemote]),
    now: t0.addingTimeInterval(9),
    frontmostBundleId: "com.todesktop.230313mzl4w4u92"
)
expect(out2.count == 1 && out2[0].kind == .waiting && out2[0].subtitle.contains("[Mac Studio]"), "remote waiting alert fires even if local tool is frontmost")

// Local CLI waiting session suppressed when iTerm2 is frontmost
let waitCli = makeSession(uid: "cli1", tool: "codex", isLocal: true, status: .waiting, statusSinceMs: 4000, runtimeKind: "cli", cliTerminal: "iTerm2")
let outCli = planner.evaluate(
    snapshot: makeSnap(waiting: 1, sessions: [waitCli]),
    now: t0.addingTimeInterval(12),
    frontmostBundleId: "com.googlecode.iterm2"
)
expect(outCli.isEmpty, "local CLI session suppressed when host terminal iTerm2 is frontmost")

// 4. 5-second debounce for finished notifications
planner.notifyOnFinished = true
let finWork = makeSession(uid: "f1", tool: "codex", isLocal: true, status: .working, statusSinceMs: 5000, updatedAtMs: 5000)
let finCancel = makeSession(uid: "f2", tool: "codex", isLocal: true, status: .working, statusSinceMs: 5000, updatedAtMs: 5000)
_ = planner.evaluate(snapshot: makeSnap(working: 2, sessions: [finWork, finCancel]), now: t0.addingTimeInterval(20), frontmostBundleId: "com.apple.Safari")

// Both transition working -> unread at t=23
let finUnread1 = makeSession(uid: "f1", tool: "codex", isLocal: true, status: .unread, statusSinceMs: 6000, updatedAtMs: 6000)
let finUnread2 = makeSession(uid: "f2", tool: "codex", isLocal: true, status: .unread, statusSinceMs: 6000, updatedAtMs: 6000)
let outDebounceEarly = planner.evaluate(snapshot: makeSnap(unread: 2, sessions: [finUnread1, finUnread2]), now: t0.addingTimeInterval(23), frontmostBundleId: "com.apple.Safari")
expect(outDebounceEarly.isEmpty, "finished alert must wait for debounce window")

// At t=26 (3s elapsed), f2 resumes working (cancels f2 debounce); f1 still under 5s
let finResume2 = makeSession(uid: "f2", tool: "codex", isLocal: true, status: .working, statusSinceMs: 7000, updatedAtMs: 7000)
let outDebounceMid = planner.evaluate(snapshot: makeSnap(unread: 1, working: 1, sessions: [finUnread1, finResume2]), now: t0.addingTimeInterval(26), frontmostBundleId: "com.apple.Safari")
expect(outDebounceMid.isEmpty, "finished alert still debouncing at 3s")

// At t=29 (6s elapsed >= 5s), ONLY f1 emits finished alert!
let outDebounceFire = planner.evaluate(snapshot: makeSnap(unread: 1, working: 1, sessions: [finUnread1, finResume2]), now: t0.addingTimeInterval(29), frontmostBundleId: "com.apple.Safari")
expect(outDebounceFire.count == 1 && outDebounceFire[0].kind == .finished && outDebounceFire[0].session.uid == "f1", "only f1 should fire after 5s debounce")

// 5. Mute window suppresses alerts and does not replay stale waiting edges after unmute
planner.muteUntil = t0.addingTimeInterval(100)
let waitMuted = makeSession(uid: "m1", tool: "codex", isLocal: true, status: .waiting, statusSinceMs: 9000, reason: "Muted wait")
let outMuted = planner.evaluate(snapshot: makeSnap(waiting: 1, sessions: [waitMuted]), now: t0.addingTimeInterval(50), frontmostBundleId: "com.apple.Safari")
expect(outMuted.isEmpty, "muted planner must emit nothing")

let outAfterMute = planner.evaluate(snapshot: makeSnap(waiting: 1, sessions: [waitMuted]), now: t0.addingTimeInterval(120), frontmostBundleId: "com.apple.Safari")
expect(outAfterMute.isEmpty, "stale waiting edge seen during mute must not replay after unmute")

// 6. Compact island popover logic: machine symbols, session sorting, and bounded height
expect(machineSymbolName(for: "macbook-pro") == "laptopcomputer", "macbook-pro maps to laptopcomputer")
expect(machineSymbolName(for: "mac-studio") == "macstudio", "mac-studio maps to macstudio")
expect(machineSymbolName(for: "mac-mini") == "macmini", "mac-mini maps to macmini")
expect(statusLabelShort(for: .waiting) == "待确认", "waiting label matches")
expect(statusLabelShort(for: .unread) == "跑完未看", "unread label matches")
expect(statusLabelShort(for: .working) == "运行中", "working label matches")

let sWork = makeSession(uid: "u-work", status: .working, statusSinceMs: 5000, updatedAtMs: 5000)
let sWait = makeSession(uid: "u-wait", status: .waiting, statusSinceMs: 2000, updatedAtMs: 2000, reason: "Confirm schema?")
let sUnread = makeSession(uid: "u-unread", status: .unread, statusSinceMs: 4000, updatedAtMs: 4000)
let machineMix = LiveMachineBrief(
    machineId: "m-local",
    machineName: "MacBook Pro",
    isLocal: true,
    lanConnected: false,
    canRemoteOpenLan: false,
    liveOnline: true,
    tools: [
        LiveToolBrief(tool: "claude-magpie", label: "Claude Magpie", isFavorite: true, isIdle: false, sessions: [sWork, sWait, sUnread, sWait]),
        LiveToolBrief(tool: "codex", label: "Codex", isFavorite: true, isIdle: true, sessions: []),
    ],
    machineType: "macbook-pro"
)
let sortedSessions = sortedMachineActiveSessions(for: machineMix)
expect(sortedSessions.map { $0.uid } == ["u-wait", "u-unread", "u-work"], "active sessions deduplicated & sorted waiting > unread > working")

let hEmpty = computePopoverHeight(snapshot: nil)
expect(hEmpty >= 200.0 && hEmpty <= 260.0, "empty popover stays compact")
let hPopulated = computePopoverHeight(snapshot: LiveSnapshotBrief(
    waitingCount: 1, unreadCount: 1, workingCount: 1, idleToolsCount: 1, totalActive: 3,
    urgentWaiting: [sWait], machines: [machineMix], allSessions: [sWait, sUnread, sWork]
))
expect(hPopulated > hEmpty && hPopulated <= 540.0, "populated popover height scales within bounds")

// 7. Refresh coordinator: only manual button clicks while popover is open animate the refresh icon
var coord = SnapshotRefreshCoordinator()

// Opening popover forces backend refresh WITHOUT spinning the manual refresh button
let openPlan = coord.request(.popoverOpen, popoverShown: true)
expect(openPlan.shouldStartFetch && openPlan.forceBackendRefresh && !openPlan.shouldShowSpinner, "popover open forces refresh silently")
let openDone = coord.completeFetch(popoverShown: true)
expect(openDone.followUpTrigger == nil && !openDone.shouldFinishSpinner, "popover open completion does not toggle spinner")

// Lifecycle & session-action refreshes stay silent
let lifePlan = coord.request(.lifecycle, popoverShown: true)
expect(lifePlan.shouldStartFetch && lifePlan.forceBackendRefresh && !lifePlan.shouldShowSpinner, "lifecycle refresh stays silent")
_ = coord.completeFetch(popoverShown: true)

let actionPlan = coord.request(.sessionAction, popoverShown: true)
expect(actionPlan.shouldStartFetch && actionPlan.forceBackendRefresh && !actionPlan.shouldShowSpinner, "session action refresh stays silent")
_ = coord.completeFetch(popoverShown: true)

// Background poll does not force backend refresh or spin
let bgPlan = coord.request(.backgroundPoll, popoverShown: true)
expect(bgPlan.shouldStartFetch && !bgPlan.forceBackendRefresh && !bgPlan.shouldShowSpinner, "background poll stays silent and non-forced")

// Manual click while background poll is in flight shows spinner immediately and queues forced follow-up
let queuedManual = coord.request(.manualButton, popoverShown: true)
expect(!queuedManual.shouldStartFetch && queuedManual.shouldShowSpinner, "manual click during background poll starts spinner and queues follow-up")
let bgDoneWithFollowUp = coord.completeFetch(popoverShown: true)
expect(bgDoneWithFollowUp.followUpTrigger == .manualButton && !bgDoneWithFollowUp.shouldFinishSpinner, "background poll hands off to queued manual refresh")

let followUpStart = coord.request(.manualButton, popoverShown: true)
expect(followUpStart.shouldStartFetch && followUpStart.forceBackendRefresh && followUpStart.shouldShowSpinner, "queued manual refresh executes with spinner")
let manualDone = coord.completeFetch(popoverShown: true)
expect(manualDone.followUpTrigger == nil && manualDone.shouldFinishSpinner, "manual refresh finishes spinner on completion")

// Manual refresh while a silent session action is queued finishes spinner once manual request ends
let manualStart2 = coord.request(.manualButton, popoverShown: true)
expect(manualStart2.shouldStartFetch && manualStart2.shouldShowSpinner, "manual click starts spinner")
let queuedSilent = coord.request(.sessionAction, popoverShown: true)
expect(!queuedSilent.shouldStartFetch && !queuedSilent.shouldShowSpinner, "queued session action stays silent")
let manualDoneWithSilentFollowUp = coord.completeFetch(popoverShown: true)
expect(manualDoneWithSilentFollowUp.followUpTrigger == .popoverOpen && manualDoneWithSilentFollowUp.shouldFinishSpinner, "manual spinner stops before silent follow-up")
let silentFollowUpStart = coord.request(.popoverOpen, popoverShown: true)
expect(silentFollowUpStart.shouldStartFetch && !silentFollowUpStart.shouldShowSpinner, "silent follow-up runs without spinner")
_ = coord.completeFetch(popoverShown: true)

// Closing popover mid-manual-refresh clears spinner state cleanly
let manualStart3 = coord.request(.manualButton, popoverShown: true)
expect(manualStart3.shouldStartFetch && manualStart3.shouldShowSpinner, "manual refresh starts spinner before close")
coord.resetSpinnerForHiddenPopover()
let closedDone = coord.completeFetch(popoverShown: false)
expect(closedDone.followUpTrigger == nil && !closedDone.shouldFinishSpinner, "closed popover completion leaves spinner cleared")

// Manual trigger when popover is hidden never starts spinner
let hiddenManual = coord.request(.manualButton, popoverShown: false)
expect(hiddenManual.shouldStartFetch && hiddenManual.forceBackendRefresh && !hiddenManual.shouldShowSpinner, "hidden popover never spins")
_ = coord.completeFetch(popoverShown: false)

print("STATUS_BAR_LOGIC_TESTS_OK")
"""
        with tempfile.TemporaryDirectory() as tmp:
            driver_path = Path(tmp) / "main.swift"
            bin_path = Path(tmp) / "test_status_bar_logic"
            driver_path.write_text(driver_swift, encoding="utf-8")

            compile_res = subprocess.run(
                [
                    swiftc,
                    str(PROJECT_ROOT / "macos" / "StatusBarLogic.swift"),
                    str(driver_path),
                    "-o",
                    str(bin_path),
                ],
                capture_output=True,
                text=True,
                timeout=90,
            )
            self.assertEqual(
                compile_res.returncode,
                0,
                f"swiftc compile failed:\n{compile_res.stderr}",
            )

            run_res = subprocess.run(
                [str(bin_path)], capture_output=True, text=True, timeout=10
            )
            self.assertEqual(
                run_res.returncode,
                0,
                f"Swift StatusBarLogic tests failed:\n{run_res.stderr}\n{run_res.stdout}",
            )
            self.assertIn("STATUS_BAR_LOGIC_TESTS_OK", run_res.stdout)

    def test_swift_macos_app_full_typecheck_and_packaging_script(self) -> None:
        pkg_text = (PROJECT_ROOT / "scripts" / "package_macos.sh").read_text(
            encoding="utf-8"
        )
        self.assertIn("StatusBarLogic.swift", pkg_text)
        self.assertIn("StatusBarPopoverView.swift", pkg_text)
        self.assertIn("StatusBarController.swift", pkg_text)
        self.assertIn("-framework SwiftUI", pkg_text)
        self.assertIn("-framework UserNotifications", pkg_text)

        # Regression guard: restrained monochrome menu-bar digit (no red badge text)
        # and island-card popover (no glossy traffic-light emoji bullets).
        ctrl_text = (PROJECT_ROOT / "macos" / "StatusBarController.swift").read_text(
            encoding="utf-8"
        )
        pop_text = (PROJECT_ROOT / "macos" / "StatusBarPopoverView.swift").read_text(
            encoding="utf-8"
        )
        self.assertIn("NSPopover", ctrl_text)
        self.assertNotIn(".systemRed", ctrl_text)
        self.assertNotIn("repeatForever", pop_text)
        self.assertIn("pollSnapshotAsync(trigger: .popoverOpen)", ctrl_text)
        self.assertIn("refreshNow(userInitiated: true)", ctrl_text)
        for noisy_ball in ("🔴", "🟠", "🔵", "🟢"):
            self.assertNotIn(noisy_ball, ctrl_text)
            self.assertNotIn(noisy_ball, pop_text)

        if sys.platform != "darwin":
            self.skipTest("macOS AppKit/WebKit SDK required for full app typecheck")

        swiftc = shutil.which("swiftc")
        if not swiftc:
            self.skipTest("swiftc not available")

        res = subprocess.run(
            [
                swiftc,
                "-typecheck",
                str(PROJECT_ROOT / "macos" / "BackendUpgradeLogic.swift"),
                str(PROJECT_ROOT / "macos" / "AntigravityOpener.swift"),
                str(PROJECT_ROOT / "macos" / "StatusBarLogic.swift"),
                str(PROJECT_ROOT / "macos" / "StatusBarPopoverView.swift"),
                str(PROJECT_ROOT / "macos" / "StatusBarController.swift"),
                str(PROJECT_ROOT / "macos" / "AppUpdater.swift"),
                str(PROJECT_ROOT / "macos" / "VibeSessionHub.swift"),
                "-framework",
                "AppKit",
                "-framework",
                "SwiftUI",
                "-framework",
                "WebKit",
                "-framework",
                "ApplicationServices",
                "-framework",
                "Carbon",
                "-framework",
                "CoreServices",
                "-framework",
                "CryptoKit",
                "-framework",
                "UserNotifications",
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(
            res.returncode,
            0,
            f"Full macOS app swiftc -typecheck failed:\n{res.stderr}",
        )

    def test_dev_reloader_classification_syntax_guard_and_sse_endpoint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            static_dir = root / "static"
            py_dir = root / "hub"
            static_dir.mkdir(parents=True)
            py_dir.mkdir(parents=True)

            css_file = static_dir / "styles.css"
            js_file = static_dir / "app.js"
            py_file = py_dir / "sample.py"
            css_file.write_text("body { color: #111; }\n", encoding="utf-8")
            js_file.write_text("export const x = 1;\n", encoding="utf-8")
            py_file.write_text("VALUE = 1\n", encoding="utf-8")

            restarts: list[list[str]] = []
            reloader = dev_reload_mod.DevReloader(
                static_dir=static_dir,
                python_dir=py_dir,
                poll_interval_sec=0.1,
                on_backend_change=lambda paths: restarts.append(list(paths)),
            )

            # 1. CSS-only change -> kind="css"
            css_file.write_text("body { color: #222; background: #000; }\n", encoding="utf-8")
            ev_css = reloader.poll_once()
            self.assertIsNotNone(ev_css)
            self.assertEqual(ev_css["kind"], "css")
            self.assertEqual(ev_css["paths"], ["styles.css"])

            # 2. JS change -> kind="reload"
            js_file.write_text("export const x = 22;\n", encoding="utf-8")
            ev_js = reloader.poll_once()
            self.assertIsNotNone(ev_js)
            self.assertEqual(ev_js["kind"], "reload")
            self.assertEqual(ev_js["paths"], ["app.js"])

            # 3. Broken Python syntax -> kind="backend_error", does NOT restart
            py_file.write_text("def broken(:\n", encoding="utf-8")
            ev_err = reloader.poll_once()
            self.assertIsNotNone(ev_err)
            self.assertEqual(ev_err["kind"], "backend_error")
            self.assertEqual(restarts, [])

            # 4. Fixed Python syntax -> kind="backend_restarting" and invokes callback
            py_file.write_text("VALUE = 2\n", encoding="utf-8")
            ev_py = reloader.poll_once()
            self.assertIsNotNone(ev_py)
            self.assertEqual(ev_py["kind"], "backend_restarting")
            self.assertEqual(restarts, [["sample.py"]])

            # 5. HTTP server gating: prod returns dev_mode=False & 404 on /api/dev/events;
            #    dev returns dev_mode=True, boot_id, and SSE hello+change stream.
            paths = config_mod.HubPaths.from_state_dir(
                root / "state", icloud_root=root / "no-icloud"
            )
            store = storage_mod.SessionHubStore(local_only=True, paths=paths)
            live = live_mod.LiveMonitor(
                paths=paths,
                local_only=True,
                collector_paths=live_mod.LiveCollectorPaths.isolated(root / "empty_sources"),
                ps_provider=lambda: [],
                cwd_resolver=lambda pids: {},
            )

            prod_srv = server_mod.create_http_server(
                store=store, host="127.0.0.1", port=0, live_monitor=live
            )
            prod_port = prod_srv.server_address[1]
            prod_t = threading.Thread(target=prod_srv.serve_forever, daemon=True)
            prod_t.start()
            try:
                st_h, body_h = _http_json(f"http://127.0.0.1:{prod_port}/api/health")
                self.assertEqual(st_h, 200)
                self.assertFalse(body_h["dev_mode"])
                st_ev, _ = _http_json(f"http://127.0.0.1:{prod_port}/api/dev/events")
                self.assertEqual(st_ev, 404)
            finally:
                prod_srv.shutdown()
                prod_srv.server_close()
                prod_t.join(timeout=2.0)

            dev_reloader2 = dev_reload_mod.DevReloader(
                static_dir=static_dir, python_dir=py_dir, poll_interval_sec=0.1
            )
            dev_srv = server_mod.create_http_server(
                store=store,
                host="127.0.0.1",
                port=0,
                live_monitor=live,
                dev_reloader=dev_reloader2,
            )
            dev_port = dev_srv.server_address[1]
            dev_t = threading.Thread(target=dev_srv.serve_forever, daemon=True)
            dev_t.start()
            try:
                st_dh, body_dh = _http_json(f"http://127.0.0.1:{dev_port}/api/health")
                self.assertEqual(st_dh, 200)
                self.assertTrue(body_dh["dev_mode"])
                self.assertEqual(body_dh["boot_id"], dev_reloader2.boot_id)

                received_lines: list[str] = []

                def _trigger_css() -> None:
                    css_file.write_text("body { color: #333; margin: 1px; }\n", encoding="utf-8")
                    dev_reloader2.poll_once()

                with urlopen(f"http://127.0.0.1:{dev_port}/api/dev/events", timeout=5) as resp:
                    # Read hello event lines
                    for _ in range(3):
                        line = resp.readline().decode("utf-8", errors="ignore").strip()
                        received_lines.append(line)
                    t_trig = threading.Timer(0.05, _trigger_css)
                    t_trig.start()
                    try:
                        for _ in range(4):
                            line = resp.readline().decode("utf-8", errors="ignore").strip()
                            received_lines.append(line)
                    finally:
                        t_trig.join(timeout=1.0)

                joined = "\n".join(received_lines)
                self.assertIn("event: hello", joined)
                self.assertIn(dev_reloader2.boot_id, joined)
                self.assertIn("event: change", joined)
                self.assertIn('"kind": "css"', joined)
            finally:
                dev_srv.shutdown()
                dev_srv.server_close()
                dev_t.join(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
