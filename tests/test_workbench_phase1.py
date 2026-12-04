from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import hub.config as config_mod
import hub.live_monitor as live_mod
import hub.server as server_mod
import hub.storage as storage_mod


def _post_json(
    url: str,
    payload: dict,
    *,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict]:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req_headers = {
        "Content-Type": "application/json",
        "X-Vibe-Hub": "1",
    }
    if headers:
        req_headers.update(headers)
    req = Request(url, data=raw, headers=req_headers, method="POST")
    try:
        with urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def _get_json(url: str) -> tuple[int, dict]:
    with urlopen(url, timeout=5) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def _make_empty_collector_paths(base: Path) -> live_mod.LiveCollectorPaths:
    return live_mod.LiveCollectorPaths(
        claude_magpie_sessions_root=base / "claude_magpie_sessions",
        claude_magpie_projects_root=base / "claude_magpie_projects",
        claude_desktop_sessions_root=base / "claude_desktop_sessions",
        claude_desktop_projects_root=base / "claude_desktop_projects",
        codex_state_db=base / "codex/state_5.sqlite",
        codex_hist_db=base / "codex/thread_history_1.sqlite",
        codex_global_state=base / "codex/.codex-global-state.json",
        codex_locks_dir=base / "codex/thread-writer-locks",
        cursor_gs_db=base / "cursor/state.vscdb",
        antigravity_dbs=(base / "antigravity/conversation_summaries.db",),
        antigravity_presence_dir=base / "antigravity/presence",
    )


def _find_tool(snapshot: dict, machine_id: str, tool_id: str) -> dict | None:
    for m in snapshot.get("machines") or []:
        if m.get("machine_id") != machine_id:
            continue
        for t in m.get("tools") or []:
            if t.get("tool") == tool_id:
                return t
    return None


class TestWorkbenchPhase1(unittest.TestCase):
    def test_preferences_workbench_tools_validation_and_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            prefs_file = Path(tmp) / "preferences.json"
            initial = config_mod.get_preferences(preferences_file=prefs_file)
            self.assertEqual(
                initial["workbench_tools"], list(config_mod.DEFAULT_WORKBENCH_TOOLS)
            )

            updated = config_mod.update_preferences(
                workbench_tools=[
                    "cursor",
                    "invalid-tool",
                    "codex",
                    "cursor",
                    "gemini-web",
                    "antigravity",
                ],
                preferences_file=prefs_file,
            )
            self.assertEqual(
                updated["workbench_tools"], ["cursor", "codex", "antigravity"]
            )

            # Updating theme alone preserves workbench_tools
            after_theme = config_mod.update_preferences(
                theme="forest-sage", preferences_file=prefs_file
            )
            self.assertEqual(
                after_theme["workbench_tools"], ["cursor", "codex", "antigravity"]
            )
            self.assertEqual(after_theme["theme"], "forest-sage")

            # Explicit empty list is preserved (distinct from absent key)
            cleared = config_mod.update_preferences(
                workbench_tools=[], preferences_file=prefs_file
            )
            self.assertEqual(cleared["workbench_tools"], [])
            reloaded = config_mod.get_preferences(preferences_file=prefs_file)
            self.assertEqual(reloaded["workbench_tools"], [])

    def test_claude_live_states_subagent_rollup_and_zombie_recycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = config_mod.HubPaths.from_state_dir(
                root / "state", icloud_root=root / "no-icloud"
            )
            cp = _make_empty_collector_paths(root / "clients")
            cp.claude_magpie_sessions_root.mkdir(parents=True)
            proj_dir = cp.claude_magpie_projects_root / "-Users-dev-repo"
            proj_dir.mkdir(parents=True)

            now_ms = 1_800_000_000_000

            # 1. Actively working via JSONL tool_use tail
            (cp.claude_magpie_sessions_root / "local_run.json").write_text(
                json.dumps(
                    {
                        "sessionId": "local_run",
                        "cliSessionId": "cli-run",
                        "title": "Build active workbench",
                        "latestUserFrameAt": now_ms - 60_000,
                        "lastTurnEdgeAt": now_ms - 60_000,
                        "lastActivityAt": now_ms - 10_000,
                        "lastFocusedAt": now_ms - 5_000,
                        "isArchived": False,
                    }
                ),
                encoding="utf-8",
            )
            (proj_dir / "cli-run.jsonl").write_text(
                "\n".join(
                    [
                        json.dumps(
                            {
                                "type": "user",
                                "message": {"content": "Implement Phase 1"},
                                "timestamp": now_ms - 60_000,
                            }
                        ),
                        json.dumps(
                            {
                                "type": "assistant",
                                "message": {
                                    "stop_reason": "tool_use",
                                    "content": [{"type": "tool_use", "name": "Edit"}],
                                },
                                "timestamp": now_ms - 5_000,
                            }
                        ),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            # 2. Waiting for user decision via turnWrapUp.needsUser
            (cp.claude_magpie_sessions_root / "local_wait.json").write_text(
                json.dumps(
                    {
                        "sessionId": "local_wait",
                        "title": "Schema migration question",
                        "latestUserFrameAt": now_ms - 300_000,
                        "lastTurnEdgeAt": now_ms - 120_000,
                        "lastActivityAt": now_ms - 120_000,
                        "lastFocusedAt": now_ms - 200_000,
                        "turnWrapUp": {
                            "description": "Waiting on user",
                            "needsUser": "Should we keep backward-compat table?",
                        },
                        "isArchived": False,
                    }
                ),
                encoding="utf-8",
            )

            # 3. Finished unread (lastTurnEdgeAt > lastFocusedAt)
            (cp.claude_magpie_sessions_root / "local_unread.json").write_text(
                json.dumps(
                    {
                        "sessionId": "local_unread",
                        "title": "Fix search highlighting",
                        "latestUserFrameAt": now_ms - 400_000,
                        "lastTurnEdgeAt": now_ms - 180_000,
                        "lastActivityAt": now_ms - 180_000,
                        "lastFocusedAt": now_ms - 350_000,
                        "postTurnSummary": {
                            "status_category": "review_ready",
                            "status_detail": "All tests pass.",
                        },
                        "isArchived": False,
                    }
                ),
                encoding="utf-8",
            )

            # 4. Concluded & already focused (should NOT appear)
            (cp.claude_magpie_sessions_root / "local_done.json").write_text(
                json.dumps(
                    {
                        "sessionId": "local_done",
                        "title": "Already read session",
                        "latestUserFrameAt": now_ms - 500_000,
                        "lastTurnEdgeAt": now_ms - 450_000,
                        "lastActivityAt": now_ms - 450_000,
                        "lastFocusedAt": now_ms - 400_000,
                        "postTurnSummary": {"status_category": "completed"},
                        "isArchived": False,
                    }
                ),
                encoding="utf-8",
            )

            # 5. Zombie working (> 15 min silent -> recycled to idle!)
            (cp.claude_magpie_sessions_root / "local_zombie.json").write_text(
                json.dumps(
                    {
                        "sessionId": "local_zombie",
                        "title": "Crashed run",
                        "latestUserFrameAt": now_ms - 2_000_000,
                        "lastTurnEdgeAt": now_ms - 2_500_000,
                        "lastActivityAt": now_ms - 2_000_000,
                        "lastFocusedAt": now_ms - 1_900_000,
                        "isArchived": False,
                    }
                ),
                encoding="utf-8",
            )

            # 6. Idle parent with an active working subagent -> rolls up to working!
            (cp.claude_magpie_sessions_root / "local_parent.json").write_text(
                json.dumps(
                    {
                        "sessionId": "local_parent",
                        "cliSessionId": "cli-parent",
                        "title": "Parent orchestrator",
                        "latestUserFrameAt": now_ms - 500_000,
                        "lastTurnEdgeAt": now_ms - 400_000,
                        "lastActivityAt": now_ms - 400_000,
                        "lastFocusedAt": now_ms - 350_000,
                        "isArchived": False,
                    }
                ),
                encoding="utf-8",
            )
            (proj_dir / "cli-parent.jsonl").write_text(
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {"stop_reason": "end_turn", "content": "Spawned worker"},
                        "timestamp": now_ms - 400_000,
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            sub_dir = proj_dir / "cli-parent" / "subagents"
            sub_dir.mkdir(parents=True)
            sub_file = sub_dir / "agent-worker-1.jsonl"
            sub_file.write_text(
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {
                            "stop_reason": "tool_use",
                            "content": [{"type": "tool_use", "name": "Bash"}],
                        },
                        "timestamp": now_ms - 10_000,
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            # Align subagent file mtime to synthetic clock
            os_ts = (now_ms - 10_000) / 1000.0
            import os

            os.utime(sub_file, (os_ts, os_ts))
            os.utime(proj_dir / "cli-run.jsonl", (os_ts, os_ts))

            mon = live_mod.LiveMonitor(
                paths=paths,
                local_only=True,
                collector_paths=cp,
                now_ms_fn=lambda: now_ms,
                ps_provider=lambda: [],
            )
            snap = mon.refresh(sync_icloud=False)
            mid = snap["machines"][0]["machine_id"]
            cm_tool = _find_tool(snap, mid, "claude-magpie")
            self.assertIsNotNone(cm_tool)
            assert cm_tool is not None
            self.assertFalse(cm_tool["is_idle"])

            # Verify strict priority order: waiting > unread > working
            ordered = [(s["session_id"], s["status"]) for s in cm_tool["sessions"]]
            self.assertEqual(ordered[0], ("local_wait", "waiting"))
            self.assertEqual(ordered[1], ("local_unread", "unread"))
            working_ids = {sid for sid, st in ordered[2:] if st == "working"}
            self.assertEqual(working_ids, {"local_run", "local_parent"})
            # Concluded and zombie sessions must NOT be present
            all_ids = {sid for sid, _ in ordered}
            self.assertNotIn("local_done", all_ids)
            self.assertNotIn("local_zombie", all_ids)

            parent_sess = next(
                s for s in cm_tool["sessions"] if s["session_id"] == "local_parent"
            )
            self.assertEqual(parent_sess["active_subagent_count"], 1)
            self.assertEqual(len(parent_sess["subagents"]), 1)

            # Unused favorite tools MUST remain visible as idle-ready
            cursor_tool = _find_tool(snap, mid, "cursor")
            self.assertIsNotNone(cursor_tool)
            assert cursor_tool is not None
            self.assertTrue(cursor_tool["is_idle"])
            self.assertTrue(cursor_tool["is_favorite"])

    def test_codex_cursor_antigravity_and_cli_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = config_mod.HubPaths.from_state_dir(
                root / "state", icloud_root=root / "no-icloud"
            )
            cp = _make_empty_collector_paths(root / "clients")
            now_ms = 1_800_000_000_000

            # --- Codex fixture ---
            cp.codex_state_db.parent.mkdir(parents=True)
            con = sqlite3.connect(str(cp.codex_state_db))
            con.execute(
                """
                CREATE TABLE threads (
                    id TEXT PRIMARY KEY, title TEXT, name TEXT, cwd TEXT,
                    git_branch TEXT, first_user_message TEXT, preview TEXT,
                    created_at_ms INTEGER, updated_at_ms INTEGER,
                    created_at TEXT, updated_at TEXT, archived INTEGER,
                    rollout_path TEXT, source TEXT, thread_source TEXT,
                    attached_thread_parent_id TEXT, agent_nickname TEXT
                )
                """
            )
            con.execute(
                "CREATE TABLE thread_read_receipts (thread_id TEXT, first_unread_turn TEXT)"
            )
            con.execute(
                "CREATE TABLE thread_spawn_edges (parent_thread_id TEXT, child_thread_id TEXT)"
            )
            con.execute(
                """
                INSERT INTO threads VALUES
                ('t-unread', 'Codex unread', '', '/tmp/proj', 'feat/x', 'Prompt 1', 'Done!', ?, ?, '', '', 0, '', 'vscode', 'user', '', ''),
                ('t-done', 'Codex already read', '', '/tmp/proj', 'main', 'Prompt 2', 'Read!', ?, ?, '', '', 0, '', 'vscode', 'user', '', ''),
                ('t-sub', 'Sub worker', '', '/tmp/proj', 'main', '', 'Working...', ?, ?, '', '', 0, '', 'vscode', 'subagent', 't-done', 'Pasteur')
                """,
                (
                    now_ms - 60_000,
                    now_ms - 60_000,
                    now_ms - 90_000,
                    now_ms - 90_000,
                    now_ms - 10_000,
                    now_ms - 10_000,
                ),
            )
            con.execute(
                "INSERT INTO thread_read_receipts VALUES ('t-unread', 'turn-9'), ('t-done', NULL)"
            )
            con.execute("INSERT INTO thread_spawn_edges VALUES ('t-done', 't-sub')")
            con.commit()
            con.close()

            hcon = sqlite3.connect(str(cp.codex_hist_db))
            hcon.execute(
                "CREATE TABLE thread_turns (thread_id TEXT, rollout_ordinal INTEGER, status TEXT, started_at INTEGER, completed_at INTEGER)"
            )
            hcon.execute(
                "INSERT INTO thread_turns VALUES ('t-unread', 1, 'completed', ?, ?), ('t-done', 1, 'completed', ?, ?), ('t-sub', 1, 'in_progress', ?, NULL)",
                (
                    now_ms - 80_000,
                    now_ms - 60_000,
                    now_ms - 100_000,
                    now_ms - 90_000,
                    now_ms - 10_000,
                ),
            )
            hcon.commit()
            hcon.close()

            # --- Cursor fixture ---
            cp.cursor_gs_db.parent.mkdir(parents=True)
            ccon = sqlite3.connect(str(cp.cursor_gs_db))
            ccon.execute(
                "CREATE TABLE composerHeaders (composerId TEXT, createdAt INTEGER, lastUpdatedAt INTEGER, isArchived INTEGER, isSubagent INTEGER, value TEXT)"
            )
            ccon.execute("CREATE TABLE cursorDiskKV (key TEXT, value TEXT)")
            ccon.execute(
                "INSERT INTO composerHeaders VALUES (?, ?, ?, 0, 0, ?)",
                (
                    "cur-wait",
                    now_ms - 120_000,
                    now_ms - 30_000,
                    json.dumps(
                        {
                            "name": "Refactor auth",
                            "hasBlockingPendingActions": True,
                            "hasPendingPlan": False,
                            "hasUnreadMessages": False,
                            "lastUpdatedAt": now_ms - 30_000,
                        }
                    ),
                ),
            )
            ccon.execute(
                "INSERT INTO composerHeaders VALUES (?, ?, ?, 0, 0, ?)",
                (
                    "cur-done",
                    now_ms - 120_000,
                    now_ms - 30_000,
                    json.dumps(
                        {
                            "name": "Completed chat",
                            "hasBlockingPendingActions": False,
                            "hasPendingPlan": False,
                            "hasUnreadMessages": False,
                            "lastUpdatedAt": now_ms - 30_000,
                        }
                    ),
                ),
            )
            ccon.execute(
                "INSERT INTO cursorDiskKV VALUES ('composerData:cur-done', ?)",
                (json.dumps({"status": "completed", "generatingBubbleIds": []}),),
            )
            ccon.commit()
            ccon.close()

            # --- Antigravity fixture (verify CASCADE_RUN_STATUS_IDLE is NOT misclassified as working!) ---
            ag_db = cp.antigravity_dbs[0]
            ag_db.parent.mkdir(parents=True)
            acon = sqlite3.connect(str(ag_db))
            acon.execute(
                """
                CREATE TABLE conversation_summaries (
                    conversation_id TEXT, title TEXT, preview TEXT,
                    workspace_uris TEXT, last_modified_time TEXT, status TEXT,
                    not_fully_idle INTEGER, killed INTEGER,
                    last_user_input_time TEXT, parent_conversation_id TEXT,
                    agent_name TEXT
                )
                """
            )
            acon.execute(
                """
                INSERT INTO conversation_summaries VALUES
                ('ag-idle', 'Idle AG', 'Done', '[]', ?, 'CASCADE_RUN_STATUS_IDLE', 0, 0, ?, '', ''),
                ('ag-run', 'Running AG', 'Working...', '[]', ?, 'CASCADE_RUN_STATUS_RUNNING', 1, 0, ?, '', '')
                """,
                (
                    str(now_ms - 30_000),
                    str(now_ms - 60_000),
                    str(now_ms - 10_000),
                    str(now_ms - 20_000),
                ),
            )
            acon.commit()
            acon.close()

            # --- CLI process fixture ---
            fake_ps = [
                (9001, 1, "??", "/Applications/Claude.app/Contents/MacOS/Claude"),
                (9002, 500, "ttys004", "claude --resume abc"),
            ]

            mon = live_mod.LiveMonitor(
                paths=paths,
                local_only=True,
                collector_paths=cp,
                now_ms_fn=lambda: now_ms,
                ps_provider=lambda: fake_ps,
                cwd_resolver=lambda pids: {9002: "/Users/dev/demo-cli"},
            )
            snap = mon.refresh(sync_icloud=False)
            mid = snap["machines"][0]["machine_id"]

            # Codex: t-unread is unread, t-done rolled up to working via active subagent t-sub!
            codex_tool = _find_tool(snap, mid, "codex")
            assert codex_tool is not None
            codex_map = {s["session_id"]: s for s in codex_tool["sessions"]}
            self.assertEqual(codex_map["t-unread"]["status"], "unread")
            self.assertEqual(codex_map["t-done"]["status"], "working")
            self.assertEqual(codex_map["t-done"]["active_subagent_count"], 1)
            self.assertNotIn("t-sub", codex_map)

            # Cursor: cur-wait is waiting(permission), cur-done is excluded
            cursor_tool = _find_tool(snap, mid, "cursor")
            assert cursor_tool is not None
            self.assertEqual(len(cursor_tool["sessions"]), 1)
            self.assertEqual(cursor_tool["sessions"][0]["session_id"], "cur-wait")
            self.assertEqual(cursor_tool["sessions"][0]["status"], "waiting")
            self.assertEqual(cursor_tool["sessions"][0]["attention_type"], "permission")

            # Antigravity: ag-idle excluded, ag-run is working
            ag_tool = _find_tool(snap, mid, "antigravity")
            assert ag_tool is not None
            self.assertEqual([s["session_id"] for s in ag_tool["sessions"]], ["ag-run"])
            self.assertEqual(ag_tool["sessions"][0]["status"], "working")

            # Edge transition: ag-run transitions RUNNING -> IDLE => becomes unread!
            acon = sqlite3.connect(str(ag_db))
            acon.execute(
                "UPDATE conversation_summaries SET status = 'CASCADE_RUN_STATUS_IDLE', not_fully_idle = 0, last_modified_time = ? WHERE conversation_id = 'ag-run'",
                (str(now_ms + 5_000),),
            )
            acon.commit()
            acon.close()
            snap2 = mon.refresh(sync_icloud=False)
            ag_tool2 = _find_tool(snap2, mid, "antigravity")
            assert ag_tool2 is not None
            self.assertEqual(ag_tool2["sessions"][0]["status"], "unread")

            # Auto-clear unread when user sends new input in Antigravity!
            acon = sqlite3.connect(str(ag_db))
            acon.execute(
                "UPDATE conversation_summaries SET last_user_input_time = ? WHERE conversation_id = 'ag-run'",
                (str(now_ms + 15_000),),
            )
            acon.commit()
            acon.close()
            snap3 = mon.refresh(sync_icloud=False)
            ag_tool3 = _find_tool(snap3, mid, "antigravity")
            assert ag_tool3 is not None
            self.assertTrue(ag_tool3["is_idle"])

            # CLI: real TTY process appeared under claude-desktop, ?? desktop process ignored
            cd_tool = _find_tool(snap, mid, "claude-desktop")
            assert cd_tool is not None
            self.assertEqual(len(cd_tool["sessions"]), 1)
            self.assertEqual(cd_tool["sessions"][0]["runtime_kind"], "cli")
            self.assertEqual(cd_tool["sessions"][0]["cli_tty"], "/dev/ttys004")

    def test_antigravity_native_views_only_ack_the_matching_finished_turn(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db = root / "summaries.db"
            annotations = root / "annotations"
            annotations.mkdir()
            viewed = annotations / "first.pbtxt"
            base = 1_800_000_000_000
            prev, unread = {}, {}

            def poll(delta):
                rows = live_mod._collect_antigravity_live(
                    db_paths=(db,), presence_dir=root / "presence", edge_prev=prev,
                    edge_unread=unread, machine_id="m", machine_name="Mac", machine_type="mac",
                    now_ms=base + delta, stale_working_ms=60_000,
                    unread_window_ms=90_000, waiting_window_ms=90_000,
                )
                return {r["session_id"]: "unread" if r["has_unread"] else r["raw_status"] for r in rows}

            with closing(sqlite3.connect(db)) as con:
                con.execute("CREATE TABLE conversation_summaries (conversation_id, title, preview, "
                            "workspace_uris, last_modified_time, status, killed)")
                con.executemany("INSERT INTO conversation_summaries VALUES (?, '', '', '[]', ?, 'RUNNING', 0)",
                                [(cid, base) for cid in ("first", "second")])
                con.commit()
                self.assertEqual(poll(0), {"first": "working", "second": "working"})
                con.execute("UPDATE conversation_summaries SET status='IDLE', last_modified_time=?", (base + 800,))
                con.commit()
                # Native view after completion, before the monitor's next poll.
                viewed.write_text('title:"Example" last_user_view_time:{seconds:1800000000 nanos:850000000}')
                self.assertEqual(poll(1500), {"second": "unread"})
                con.execute("UPDATE conversation_summaries SET status='RUNNING', last_modified_time=? "
                            "WHERE conversation_id='first'", (base + 2000,))
                con.commit()
                self.assertEqual(poll(2100)["first"], "working")
                con.execute("UPDATE conversation_summaries SET status='IDLE', last_modified_time=? "
                            "WHERE conversation_id='first'", (base + 3000,))
                con.commit()
                self.assertEqual(poll(3100)["first"], "unread")  # Old receipt cannot hide a new result.
                viewed.write_text('title:"last_user_view_time:{seconds:1800000010}" last_user_view_time:{')
                self.assertEqual(poll(3200)["first"], "unread")  # Partial write / marker inside title.
                viewed.write_text('last_user_view_time: {\n seconds: 1800000004\n}')
                self.assertEqual(poll(4100), {"second": "unread"})  # No Hub open or new input.
                viewed.unlink()
                self.assertEqual(poll(4200), {"second": "unread"})  # No resurrection.

    def test_mark_done_auto_revive_and_cross_machine_icloud_hot_shard_sync(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            icloud_root = root / "icloud"
            icloud_root.mkdir(parents=True)
            icloud_sync = icloud_root / "VibeSessionHub"

            now_holder = [1_800_000_000_000]
            paths_a = config_mod.HubPaths.from_state_dir(
                root / "state_a",
                icloud_root=icloud_root,
                icloud_sync_root=icloud_sync,
            )
            cp_a = _make_empty_collector_paths(root / "clients_a")
            cp_a.claude_magpie_sessions_root.mkdir(parents=True)
            sess_file = cp_a.claude_magpie_sessions_root / "local_a1.json"
            sess_file.write_text(
                json.dumps(
                    {
                        "sessionId": "local_a1",
                        "title": "Task on Mac A",
                        "latestUserFrameAt": now_holder[0] - 200_000,
                        "lastTurnEdgeAt": now_holder[0] - 50_000,
                        "lastActivityAt": now_holder[0] - 50_000,
                        "lastFocusedAt": now_holder[0] - 180_000,
                        "isArchived": False,
                    }
                ),
                encoding="utf-8",
            )

            # Seed remote Machine B live shard in iCloud
            live_cloud = icloud_sync / "live"
            live_cloud.mkdir(parents=True, exist_ok=True)
            remote_uid = "mac-remote-b:codex:b-sess-1"
            (live_cloud / "mac-remote-b.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "machine_id": "mac-remote-b",
                        "machine_name": "Mac Studio",
                        "machine_type": "mac-studio",
                        "updated_at": now_holder[0] - 10_000,
                        "favorite_tools": ["codex", "cursor"],
                        "sessions": [
                            {
                                "uid": remote_uid,
                                "session_id": "b-sess-1",
                                "tool": "codex",
                                "tool_label": "Codex",
                                "machine_id": "mac-remote-b",
                                "machine_name": "Mac Studio",
                                "machine_type": "mac-studio",
                                "title": "Remote waiting decision",
                                "raw_status": "waiting",
                                "has_unread": False,
                                "attention_type": "decision",
                                "attention_reason": "Approve rollout?",
                                "status_since": now_holder[0] - 60_000,
                                "updated_at": now_holder[0] - 60_000,
                                "created_at": now_holder[0] - 120_000,
                                "cwd": "/Users/dev/app",
                                "branches": ["feat/rollout"],
                                "prs": [],
                                "first_prompt": "",
                                "summary": "Ready for rollout",
                                "deep_link": "codex://threads/b-sess-1",
                                "external_url": "",
                                "runtime_kind": "desktop",
                                "cli_tty": "",
                                "cli_pid": None,
                                "subagents": [],
                            }
                        ],
                        "done_marks": {},
                        "read_acks": {},
                    }
                ),
                encoding="utf-8",
            )

            mon_a = live_mod.LiveMonitor(
                paths=paths_a,
                local_only=False,
                collector_paths=cp_a,
                now_ms_fn=lambda: now_holder[0],
                ps_provider=lambda: [],
            )
            snap = mon_a.refresh(sync_icloud=True, force_icloud=True)
            self.assertEqual(len(snap["machines"]), 2)
            mid_a = snap["machines"][0]["machine_id"]
            self.assertEqual(snap["machines"][1]["machine_id"], "mac-remote-b")
            self.assertEqual(snap["summary"]["waiting"], 1)
            self.assertEqual(snap["summary"]["unread"], 1)

            # Remote machine's idle favorite tool (cursor) is shown as idle-ready
            remote_cursor = _find_tool(snap, "mac-remote-b", "cursor")
            assert remote_cursor is not None
            self.assertTrue(remote_cursor["is_idle"])

            # Mark local session done -> tool immediately becomes idle
            local_uid = f"{mid_a}:claude-magpie:local_a1"
            snap_done = mon_a.mark_done(local_uid)
            cm_after = _find_tool(snap_done, mid_a, "claude-magpie")
            assert cm_after is not None
            self.assertTrue(cm_after["is_idle"])

            # Undo restores it
            snap_undo = mon_a.mark_done(local_uid, undo=True)
            cm_undo = _find_tool(snap_undo, mid_a, "claude-magpie")
            assert cm_undo is not None
            self.assertFalse(cm_undo["is_idle"])

            # Mark done again, then simulate a NEW turn -> auto-revives!
            mon_a.mark_done(local_uid)
            now_holder[0] += 30_000
            sess_file.write_text(
                json.dumps(
                    {
                        "sessionId": "local_a1",
                        "title": "Task on Mac A",
                        "latestUserFrameAt": now_holder[0] - 5_000,
                        "lastTurnEdgeAt": now_holder[0] - 2_000,
                        "lastActivityAt": now_holder[0] - 2_000,
                        "lastFocusedAt": now_holder[0] - 180_000,
                        "isArchived": False,
                    }
                ),
                encoding="utf-8",
            )
            snap_revived = mon_a.refresh(sync_icloud=True)
            cm_rev = _find_tool(snap_revived, mid_a, "claude-magpie")
            assert cm_rev is not None
            self.assertEqual(len(cm_rev["sessions"]), 1)

            # Marking remote session done writes ONLY into Mac A's shard (per-device ownership!)
            remote_before_bytes = (live_cloud / "mac-remote-b.json").read_bytes()
            snap_remote_done = mon_a.mark_done(remote_uid)
            self.assertEqual(snap_remote_done["summary"]["waiting"], 0)
            self.assertEqual(
                (live_cloud / "mac-remote-b.json").read_bytes(), remote_before_bytes
            )
            own_cloud_shard = json.loads(
                (live_cloud / f"{mid_a}.json").read_text(encoding="utf-8")
            )
            self.assertIn(remote_uid, own_cloud_shard["done_marks"])

    def test_http_live_endpoints_sse_stream_and_security(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = config_mod.HubPaths.from_state_dir(
                root / "state", icloud_root=root / "no-icloud"
            )
            cp = _make_empty_collector_paths(root / "clients")
            cp.claude_magpie_sessions_root.mkdir(parents=True)
            now_ms = 1_800_000_000_000
            (cp.claude_magpie_sessions_root / "local_http.json").write_text(
                json.dumps(
                    {
                        "sessionId": "local_http",
                        "title": "Live HTTP test session",
                        "latestUserFrameAt": now_ms - 100_000,
                        "lastTurnEdgeAt": now_ms - 20_000,
                        "lastActivityAt": now_ms - 20_000,
                        "lastFocusedAt": now_ms - 90_000,
                        "isArchived": False,
                    }
                ),
                encoding="utf-8",
            )

            store = storage_mod.SessionHubStore(local_only=True, paths=paths)
            mon = live_mod.LiveMonitor(
                paths=paths,
                local_only=True,
                collector_paths=cp,
                now_ms_fn=lambda: now_ms,
                ps_provider=lambda: [],
            )
            server = server_mod.create_http_server(
                store, host="127.0.0.1", port=0, live_monitor=mon
            )
            port = server.server_port
            base = f"http://127.0.0.1:{port}"
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()

            try:
                # 1. GET /api/live/snapshot
                status, snap = _get_json(f"{base}/api/live/snapshot")
                self.assertEqual(status, 200)
                self.assertTrue(snap["ok"])
                self.assertEqual(snap["summary"]["unread"], 1)
                mid = snap["machines"][0]["machine_id"]
                live_uid = f"{mid}:claude-magpie:local_http"

                # 2. Security: POST without X-Vibe-Hub or with bad Origin rejected (403)
                req_bad = Request(
                    f"{base}/api/live/done",
                    data=json.dumps({"uid": live_uid}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(HTTPError) as ctx:
                    urlopen(req_bad, timeout=5)
                self.assertEqual(ctx.exception.code, 403)

                st_origin, _ = _post_json(
                    f"{base}/api/live/open-tool",
                    {"tool": "cursor"},
                    headers={"Origin": "https://evil.example"},
                )
                self.assertEqual(st_origin, 403)

                # 3. POST /api/live/open-tool rejects unapproved tool (400) and calls launcher for valid tool
                st_invalid, body_invalid = _post_json(
                    f"{base}/api/live/open-tool", {"tool": "rm -rf /"}
                )
                self.assertEqual(st_invalid, 400)
                self.assertFalse(body_invalid["ok"])

                with mock.patch.object(
                    server_mod,
                    "open_tool_app_locally",
                    return_value={"ok": True, "message": "已打开 Cursor", "action": "open_app"},
                ) as mock_open_tool:
                    st_valid, body_valid = _post_json(
                        f"{base}/api/live/open-tool", {"tool": "cursor"}
                    )
                    self.assertEqual(st_valid, 200)
                    self.assertTrue(body_valid["ok"])
                    mock_open_tool.assert_called_once_with("cursor")

                # 4. SSE /api/live/stream delivers initial event + live update when /api/live/done fires
                received_revs: list[int] = []
                sse_ready = threading.Event()

                def _read_sse() -> None:
                    with urlopen(f"{base}/api/live/stream", timeout=8) as resp:
                        for raw_line in resp:
                            line = raw_line.decode("utf-8", errors="ignore").strip()
                            if line.startswith("data:"):
                                obj = json.loads(line[5:].strip())
                                received_revs.append(int(obj["revision"]))
                                sse_ready.set()
                                if len(received_revs) >= 2:
                                    break

                sse_thread = threading.Thread(target=_read_sse, daemon=True)
                sse_thread.start()
                self.assertTrue(sse_ready.wait(timeout=4.0))

                st_done, done_body = _post_json(
                    f"{base}/api/live/done", {"uid": live_uid}
                )
                self.assertEqual(st_done, 200)
                self.assertEqual(done_body["snapshot"]["summary"]["unread"], 0)
                sse_thread.join(timeout=4.0)
                self.assertGreaterEqual(len(received_revs), 2)
                self.assertGreater(received_revs[1], received_revs[0])

                # 5. Undo done, then POST /api/open opens live session even before full index sync AND clears unread!
                _post_json(f"{base}/api/live/done", {"uid": live_uid, "undo": True})
                with mock.patch.object(
                    server_mod,
                    "open_verified_session_locally",
                    return_value={"ok": True, "message": "opened", "action": "deep_link_pid"},
                ) as mock_open:
                    st_open, open_body = _post_json(f"{base}/api/open", {"uid": live_uid})
                    self.assertEqual(st_open, 200)
                    self.assertTrue(open_body["ok"])
                    mock_open.assert_called_once()

                _, snap_after_open = _get_json(f"{base}/api/live/snapshot?refresh=1")
                self.assertEqual(snap_after_open["summary"]["unread"], 0)

                # 6. POST /api/preferences updates workbench_tools and reflects immediately in live snapshot
                st_pref, pref_body = _post_json(
                    f"{base}/api/preferences",
                    {"workbench_tools": ["codex", "antigravity"]},
                )
                self.assertEqual(st_pref, 200)
                self.assertEqual(
                    pref_body["preferences"]["workbench_tools"],
                    ["codex", "antigravity"],
                )
                _, snap_pref = _get_json(f"{base}/api/live/snapshot")
                self.assertEqual(snap_pref["favorite_tools"], ["codex", "antigravity"])
                self.assertEqual(
                    [t["tool"] for t in snap_pref["machines"][0]["tools"]],
                    ["codex", "antigravity"],
                )
            finally:
                server.request_shutdown(delay_sec=0.0)
                t.join(timeout=5)
                server.server_close()
                store.close()

    def test_codex_wal_uncheckpointed_live_session_visibility(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            now_ms = 1_800_000_000_000
            paths = config_mod.HubPaths.from_state_dir(
                root / "state", icloud_root=root / "no-icloud"
            )
            cp = _make_empty_collector_paths(root / "clients")
            cp.codex_state_db.parent.mkdir(parents=True, exist_ok=True)

            # Open writer connections in WAL mode with autocheckpoint disabled so live writes
            # stay exclusively inside the -wal files (matching active Codex desktop behavior).
            scon = sqlite3.connect(str(cp.codex_state_db))
            hcon = sqlite3.connect(str(cp.codex_hist_db))
            try:
                scon.execute("PRAGMA journal_mode=WAL")
                scon.execute("PRAGMA wal_autocheckpoint=0")
                scon.execute(
                    """
                    CREATE TABLE threads (
                        id TEXT PRIMARY KEY,
                        title TEXT,
                        name TEXT,
                        cwd TEXT,
                        git_branch TEXT,
                        first_user_message TEXT,
                        preview TEXT,
                        created_at_ms INTEGER,
                        updated_at_ms INTEGER,
                        created_at INTEGER,
                        updated_at INTEGER,
                        archived INTEGER,
                        rollout_path TEXT
                    )
                    """
                )
                scon.commit()
                scon.execute("PRAGMA wal_checkpoint(TRUNCATE)")

                hcon.execute("PRAGMA journal_mode=WAL")
                hcon.execute("PRAGMA wal_autocheckpoint=0")
                hcon.execute(
                    """
                    CREATE TABLE thread_turns (
                        thread_id TEXT,
                        turn_id TEXT,
                        rollout_ordinal INTEGER,
                        status TEXT,
                        started_at INTEGER,
                        completed_at INTEGER
                    )
                    """
                )
                hcon.execute(
                    """
                    CREATE TABLE thread_items (
                        thread_id TEXT,
                        turn_id TEXT,
                        item_id TEXT,
                        rollout_ordinal INTEGER,
                        created_at_ms INTEGER,
                        item_json TEXT,
                        item_type TEXT
                    )
                    """
                )
                hcon.commit()
                hcon.execute("PRAGMA wal_checkpoint(TRUNCATE)")

                # Insert a brand-new live thread into -wal ONLY (without checkpointing!)
                now_sec = now_ms // 1000
                scon.execute(
                    """
                    INSERT INTO threads VALUES (
                        'cx-wal-live',
                        '[$pr-review](/Users/dev/.codex/skills/pr-review/SKILL.md) Review PR #7001',
                        '',
                        '/Users/dev/app',
                        'feat/wal',
                        'Review PR #7001',
                        '',
                        NULL,
                        NULL,
                        ?,
                        ?,
                        0,
                        ''
                    )
                    """,
                    (now_sec - 10, now_sec - 2),
                )
                scon.commit()

                hcon.execute(
                    "INSERT INTO thread_turns VALUES ('cx-wal-live', 'turn-1', 1, 'inProgress', ?, NULL)",
                    (now_sec - 10,),
                )
                hcon.execute(
                    "INSERT INTO thread_items VALUES ('cx-wal-live', 'turn-1', 'u-1', 2, ?, '{\"type\":\"userMessage\"}', 'userMessage')",
                    (now_ms - 10_000,),
                )
                hcon.commit()

                # Confirm -wal exists and holds the uncheckpointed frames
                self.assertTrue(Path(f"{cp.codex_state_db}-wal").exists())
                self.assertGreater(Path(f"{cp.codex_state_db}-wal").stat().st_size, 0)

                mon = live_mod.LiveMonitor(
                    paths=paths,
                    local_only=True,
                    collector_paths=cp,
                    now_ms_fn=lambda: now_ms,
                    ps_provider=lambda: [],
                    cwd_resolver=lambda pids: {},
                )
                snap = mon.refresh(sync_icloud=False)
                mid = snap["machines"][0]["machine_id"]
                cx_tool = _find_tool(snap, mid, "codex")
                assert cx_tool is not None
                self.assertEqual([s["session_id"] for s in cx_tool["sessions"]], ["cx-wal-live"])
                self.assertEqual(cx_tool["sessions"][0]["status"], "working")
                self.assertEqual(cx_tool["sessions"][0]["title"], "$pr-review Review PR #7001")

                # 2. Codex emits async user question while turn is STILL inProgress -> MUST switch to waiting!
                q_json = json.dumps(
                    {
                        "type": "agentMessage",
                        "id": "call_async_q1",
                        "delivery": "async",
                        "questions": [
                            {"title": "对于历史邀请如何处理？", "options": ["方案A", "方案B"]}
                        ],
                    },
                    ensure_ascii=False,
                )
                hcon.execute(
                    "INSERT INTO thread_items VALUES ('cx-wal-live', 'turn-1', 'call_async_q1', 10, ?, ?, 'agentMessage')",
                    (now_ms - 1_000, q_json),
                )
                hcon.commit()

                snap_wait = mon.refresh(sync_icloud=False)
                cx_wait = _find_tool(snap_wait, mid, "codex")
                assert cx_wait is not None
                self.assertEqual(cx_wait["sessions"][0]["status"], "waiting")
                self.assertIn("对于历史邀请如何处理", cx_wait["sessions"][0]["attention_reason"])
                self.assertEqual(snap_wait["summary"]["waiting"], 1)

                # 3. User replies to the async question -> flips cleanly back to working!
                hcon.execute(
                    "INSERT INTO thread_items VALUES ('cx-wal-live', 'turn-1', 'u-reply', 15, ?, '{\"type\":\"userMessage\"}', 'userMessage')",
                    (now_ms, ),
                )
                hcon.commit()

                snap_resumed = mon.refresh(sync_icloud=False)
                cx_resumed = _find_tool(snap_resumed, mid, "codex")
                assert cx_resumed is not None
                self.assertEqual(cx_resumed["sessions"][0]["status"], "working")
                self.assertEqual(snap_resumed["summary"]["waiting"], 0)
            finally:
                scon.close()
                hcon.close()

    def test_cli_timestamps_stay_stable_and_icloud_shard_publishes_heartbeat(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            t0 = 1_800_000_000_000
            clock = [t0]
            icloud_root = root / "icloud"
            icloud_root.mkdir(parents=True, exist_ok=True)

            # Part A: CLI process timestamps stay stable across unchanged polls & survive mark_done
            paths_cli = config_mod.HubPaths.from_state_dir(
                root / "state_cli", icloud_root=root / "no-icloud"
            )
            cp_cli = _make_empty_collector_paths(root / "clients_cli")
            cli_cwd = ["/Users/dev/project-alpha"]
            cli_procs = [
                (100, 1, "??", "/Applications/Ghostty.app/Contents/MacOS/ghostty"),
                (4242, 100, "ttys009", "claude"),
            ]
            mon_cli = live_mod.LiveMonitor(
                paths=paths_cli,
                local_only=True,
                collector_paths=cp_cli,
                now_ms_fn=lambda: clock[0],
                ps_provider=lambda: list(cli_procs),
                cwd_resolver=lambda pids: {4242: cli_cwd[0]} if 4242 in pids else {},
            )

            snap1 = mon_cli.refresh(sync_icloud=False)
            mid_cli = snap1["machines"][0]["machine_id"]
            cd_tool1 = _find_tool(snap1, mid_cli, "claude-desktop")
            assert cd_tool1 is not None
            self.assertEqual(len(cd_tool1["sessions"]), 1)
            s1 = cd_tool1["sessions"][0]
            cli_uid = s1["uid"]
            self.assertEqual(s1["created_at"], t0)
            self.assertEqual(s1["status_since"], t0)
            self.assertEqual(s1["updated_at"], t0)

            # Unchanged scan 15s later keeps exact same timestamps
            clock[0] = t0 + 15_000
            snap2 = mon_cli.refresh(sync_icloud=False)
            cd_tool2 = _find_tool(snap2, mid_cli, "claude-desktop")
            assert cd_tool2 is not None
            s2 = cd_tool2["sessions"][0]
            self.assertEqual(s2["created_at"], t0)
            self.assertEqual(s2["status_since"], t0)
            self.assertEqual(s2["updated_at"], t0)

            # Marking done hides the CLI card and keeps it hidden across subsequent unchanged scans
            mon_cli.mark_done(cli_uid)
            clock[0] = t0 + 45_000
            snap3 = mon_cli.refresh(sync_icloud=False)
            cd_tool3 = _find_tool(snap3, mid_cli, "claude-desktop")
            assert cd_tool3 is not None
            self.assertEqual(cd_tool3["sessions"], [])

            # Observable change (cwd changed) advances activity timestamp & revives the CLI card
            cli_cwd[0] = "/Users/dev/project-beta"
            clock[0] = t0 + 90_000
            snap4 = mon_cli.refresh(sync_icloud=False)
            cd_tool4 = _find_tool(snap4, mid_cli, "claude-desktop")
            assert cd_tool4 is not None
            self.assertEqual(len(cd_tool4["sessions"]), 1)
            s4 = cd_tool4["sessions"][0]
            self.assertEqual(s4["created_at"], t0)
            self.assertEqual(s4["status_since"], t0 + 90_000)
            self.assertEqual(s4["updated_at"], t0 + 90_000)

            # Part B: Bounded iCloud live shard heartbeat keeps unchanged Mac online past 5-min stale window
            clock[0] = t0
            paths_a = config_mod.HubPaths.from_state_dir(
                root / "state_a", icloud_root=icloud_root
            )
            paths_b = config_mod.HubPaths.from_state_dir(
                root / "state_b", icloud_root=icloud_root
            )
            paths_a.machine_file.parent.mkdir(parents=True, exist_ok=True)
            paths_b.machine_file.parent.mkdir(parents=True, exist_ok=True)
            paths_a.machine_file.write_text(
                json.dumps(
                    {
                        "machine_id": "mac-heartbeat-a",
                        "machine_name": "Mac A",
                        "machine_type": "macbook-pro",
                        "created_at": t0,
                    }
                ),
                encoding="utf-8",
            )
            paths_b.machine_file.write_text(
                json.dumps(
                    {
                        "machine_id": "mac-heartbeat-b",
                        "machine_name": "Mac B",
                        "machine_type": "mac-studio",
                        "created_at": t0,
                    }
                ),
                encoding="utf-8",
            )
            mon_a = live_mod.LiveMonitor(
                paths=paths_a,
                local_only=False,
                collector_paths=_make_empty_collector_paths(root / "clients_a"),
                now_ms_fn=lambda: clock[0],
                ps_provider=lambda: [],
                cwd_resolver=lambda pids: {},
                live_shard_heartbeat_ms=120_000,
            )
            mon_b = live_mod.LiveMonitor(
                paths=paths_b,
                local_only=False,
                collector_paths=_make_empty_collector_paths(root / "clients_b"),
                now_ms_fn=lambda: clock[0],
                ps_provider=lambda: [],
                cwd_resolver=lambda pids: {},
                live_shard_heartbeat_ms=120_000,
            )

            snap_a0 = mon_a.refresh(sync_icloud=True, force_icloud=True)
            mid_a = snap_a0["machines"][0]["machine_id"]
            shard_a_path = paths_a.live_dir / f"{mid_a}.json"
            self.assertEqual(
                json.loads(shard_a_path.read_text(encoding="utf-8"))["updated_at"], t0
            )

            # Before heartbeat interval (60s < 120s), unchanged shard must NOT churn disk
            clock[0] = t0 + 60_000
            mon_a.refresh(sync_icloud=True)
            self.assertEqual(
                json.loads(shard_a_path.read_text(encoding="utf-8"))["updated_at"], t0
            )

            # Past heartbeat interval (180s), shard refreshes timestamp & mirrors to iCloud
            clock[0] = t0 + 180_000
            mon_a.refresh(sync_icloud=True)
            self.assertEqual(
                json.loads(shard_a_path.read_text(encoding="utf-8"))["updated_at"],
                t0 + 180_000,
            )

            # Past 5-min REMOTE_ONLINE_STALE_MS since t0 (360s), another heartbeat keeps Mac A online on Mac B!
            clock[0] = t0 + 360_000
            mon_a.refresh(sync_icloud=True)
            snap_b = mon_b.refresh(sync_icloud=True, force_icloud=True)
            mac_a_on_b = next(m for m in snap_b["machines"] if m["machine_id"] == mid_a)
            self.assertFalse(mac_a_on_b["is_local"])
            self.assertTrue(mac_a_on_b["live_online"])
            self.assertEqual(mac_a_on_b["last_live_at"], t0 + 360_000)

            # When Mac A genuinely stops refreshing for > 5 min, Mac B marks it offline
            clock[0] = t0 + 360_000 + live_mod.REMOTE_ONLINE_STALE_MS + 10_000
            snap_b_offline = mon_b.refresh(sync_icloud=True, force_icloud=True)
            mac_a_off = next(
                m for m in snap_b_offline["machines"] if m["machine_id"] == mid_a
            )
            self.assertFalse(mac_a_off["is_local"])
            self.assertFalse(mac_a_off["live_online"])

    def test_claude_soft_waiting_clears_on_native_focus_and_read_ack_while_hard_waiting_persists(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            t0 = 1_800_000_000_000
            clock = [t0]
            paths = config_mod.HubPaths.from_state_dir(
                root / "state", icloud_root=root / "no-icloud"
            )
            cp = _make_empty_collector_paths(root / "clients")
            cp.claude_magpie_sessions_root.mkdir(parents=True)
            proj_dir = cp.claude_magpie_projects_root / "-Users-dev-repo"
            proj_dir.mkdir(parents=True)

            # 1. Soft waiting via postTurnSummary(blocked) on an ended turn + trailing stop_hook_summary
            soft_meta_path = cp.claude_magpie_sessions_root / "local_soft_focus.json"
            soft_meta = {
                "sessionId": "local_soft_focus",
                "cliSessionId": "cli-soft-focus",
                "title": "Draft reply with question",
                "latestUserFrameAt": t0 - 120_000,
                "lastTurnEdgeAt": t0 - 60_000,
                "lastActivityAt": t0 - 59_990,
                "lastFocusedAt": t0 - 110_000,
                "lastAssistantUuid": "asst-soft-1",
                "postTurnSummaryFor": "asst-soft-1",
                "postTurnSummary": {
                    "status_category": "blocked",
                    "needs_action": "Should we fall back to default address?",
                    "summarizes_uuid": "asst-soft-1",
                },
                "isArchived": False,
            }
            soft_meta_path.write_text(json.dumps(soft_meta), encoding="utf-8")
            (proj_dir / "cli-soft-focus.jsonl").write_text(
                "\n".join(
                    [
                        json.dumps(
                            {
                                "type": "assistant",
                                "uuid": "asst-soft-1",
                                "message": {"stop_reason": "end_turn", "content": [{"type": "text", "text": "Draft ready."}]},
                                "timestamp": t0 - 60_000,
                            }
                        ),
                        json.dumps(
                            {
                                "type": "system",
                                "subtype": "stop_hook_summary",
                                "timestamp": t0 - 59_995,
                            }
                        ),
                        json.dumps({"type": "cost-state", "totalCostUSD": 0.1}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            # 2. Soft waiting via turnWrapUp.needsUser (will be cleared via Hub read_ack)
            (cp.claude_magpie_sessions_root / "local_soft_ack.json").write_text(
                json.dumps(
                    {
                        "sessionId": "local_soft_ack",
                        "title": "Follow-up wrap-up",
                        "latestUserFrameAt": t0 - 180_000,
                        "lastTurnEdgeAt": t0 - 90_000,
                        "lastActivityAt": t0 - 89_990,
                        "lastFocusedAt": t0 - 170_000,
                        "turnWrapUp": {
                            "description": "Summary",
                            "needsUser": "Want me to draft a Slack reply?",
                        },
                        "isArchived": False,
                    }
                ),
                encoding="utf-8",
            )

            # 3. Stale postTurnSummary (summarizes_uuid mismatch) MUST NOT show as waiting
            (cp.claude_magpie_sessions_root / "local_stale_pts.json").write_text(
                json.dumps(
                    {
                        "sessionId": "local_stale_pts",
                        "title": "Stale summary session",
                        "latestUserFrameAt": t0 - 200_000,
                        "lastTurnEdgeAt": t0 - 100_000,
                        "lastActivityAt": t0 - 100_000,
                        "lastFocusedAt": t0 - 50_000,
                        "lastAssistantUuid": "asst-new-2",
                        "postTurnSummaryFor": "asst-old-1",
                        "postTurnSummary": {
                            "status_category": "blocked",
                            "needs_action": "Old question",
                            "summarizes_uuid": "asst-old-1",
                        },
                        "isArchived": False,
                    }
                ),
                encoding="utf-8",
            )

            # 4. Hard waiting via unanswered AskUserQuestion in JSONL (even when already focused!)
            hard_meta_path = cp.claude_magpie_sessions_root / "local_hard_ask.json"
            hard_meta = {
                "sessionId": "local_hard_ask",
                "cliSessionId": "cli-hard-ask",
                "title": "Blocking AskUserQuestion",
                "latestUserFrameAt": t0 - 150_000,
                "lastTurnEdgeAt": t0 - 200_000,
                "lastActivityAt": t0 - 30_000,
                "lastFocusedAt": t0 - 5_000,
                "isArchived": False,
            }
            hard_meta_path.write_text(json.dumps(hard_meta), encoding="utf-8")
            hard_jsonl = proj_dir / "cli-hard-ask.jsonl"
            hard_jsonl.write_text(
                "\n".join(
                    [
                        json.dumps(
                            {
                                "type": "assistant",
                                "message": {
                                    "stop_reason": "tool_use",
                                    "content": [
                                        {
                                            "type": "tool_use",
                                            "name": "AskUserQuestion",
                                            "input": {
                                                "questions": [{"question": "Choose deploy strategy?"}]
                                            },
                                        }
                                    ],
                                },
                                "timestamp": t0 - 30_000,
                            }
                        ),
                        json.dumps(
                            {
                                "type": "system",
                                "subtype": "stop_hook_summary",
                                "timestamp": t0 - 29_990,
                            }
                        ),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            # 5. Codex thread whose async question turn is already completed/interrupted MUST NOT stay waiting
            cp.codex_state_db.parent.mkdir(parents=True, exist_ok=True)
            scon = sqlite3.connect(str(cp.codex_state_db))
            hcon = sqlite3.connect(str(cp.codex_hist_db))
            try:
                scon.execute(
                    """
                    CREATE TABLE threads (
                        id TEXT PRIMARY KEY, title TEXT, name TEXT, cwd TEXT,
                        git_branch TEXT, first_user_message TEXT, preview TEXT,
                        created_at_ms INTEGER, updated_at_ms INTEGER,
                        created_at TEXT, updated_at TEXT, archived INTEGER,
                        rollout_path TEXT
                    )
                    """
                )
                scon.execute(
                    "INSERT INTO threads VALUES ('cx-aborted-q', 'Aborted Codex Q', '', '/tmp', 'main', 'hi', 'stopped', ?, ?, '', '', 0, '')",
                    (t0 - 120_000, t0 - 60_000),
                )
                scon.commit()
                hcon.execute(
                    "CREATE TABLE thread_turns (thread_id TEXT, turn_id TEXT, rollout_ordinal INTEGER, status TEXT, started_at INTEGER, completed_at INTEGER)"
                )
                hcon.execute(
                    "CREATE TABLE thread_items (thread_id TEXT, turn_id TEXT, item_id TEXT, rollout_ordinal INTEGER, created_at_ms INTEGER, item_json TEXT, item_type TEXT)"
                )
                hcon.execute(
                    "INSERT INTO thread_turns VALUES ('cx-aborted-q', 'turn-1', 1, 'interrupted', ?, ?)",
                    (t0 - 120_000, t0 - 60_000),
                )
                hcon.execute(
                    "INSERT INTO thread_items VALUES ('cx-aborted-q', 'turn-1', 'q1', 5, ?, ?, 'agentMessage')",
                    (
                        t0 - 90_000,
                        json.dumps({"questions": [{"title": "Proceed?"}]}),
                    ),
                )
                hcon.commit()
            finally:
                scon.close()
                hcon.close()

            mon = live_mod.LiveMonitor(
                paths=paths,
                local_only=True,
                collector_paths=cp,
                now_ms_fn=lambda: clock[0],
                ps_provider=lambda: [],
                cwd_resolver=lambda pids: {},
            )

            snap1 = mon.refresh(sync_icloud=False)
            mid = snap1["machines"][0]["machine_id"]
            cm1 = _find_tool(snap1, mid, "claude-magpie")
            assert cm1 is not None
            statuses1 = {s["session_id"]: s["status"] for s in cm1["sessions"]}
            # stop_hook_summary must NOT falsely classify local_soft_focus as working;
            # stale summary must NOT show; all 3 genuinely waiting sessions are waiting
            self.assertEqual(statuses1.get("local_soft_focus"), "waiting")
            self.assertEqual(statuses1.get("local_soft_ack"), "waiting")
            self.assertEqual(statuses1.get("local_hard_ask"), "waiting")
            self.assertNotIn("local_stale_pts", statuses1)
            # Interrupted Codex turn with unanswered question must NOT be waiting
            cx1 = _find_tool(snap1, mid, "codex")
            assert cx1 is not None
            self.assertEqual(cx1["sessions"], [])

            # A. User views local_soft_focus directly inside Claude Magpie (updates lastFocusedAt >= lastTurnEdgeAt)
            #    WITHOUT going through Vibe Session Hub -> soft waiting clears automatically!
            soft_meta["lastFocusedAt"] = t0 - 10_000
            soft_meta_path.write_text(json.dumps(soft_meta), encoding="utf-8")

            snap2 = mon.refresh(sync_icloud=False)
            cm2 = _find_tool(snap2, mid, "claude-magpie")
            assert cm2 is not None
            statuses2 = {s["session_id"]: s["status"] for s in cm2["sessions"]}
            self.assertNotIn("local_soft_focus", statuses2)
            self.assertEqual(statuses2.get("local_soft_ack"), "waiting")
            self.assertEqual(statuses2.get("local_hard_ask"), "waiting")

            # B. User opens local_soft_ack and local_hard_ask via Hub (ack_read):
            #    soft waiting clears, while hard AskUserQuestion waiting MUST persist!
            mon.ack_read(f"{mid}:claude-magpie:local_soft_ack")
            mon.ack_read(f"{mid}:claude-magpie:local_hard_ask")
            snap3 = mon.refresh(sync_icloud=False)
            cm3 = _find_tool(snap3, mid, "claude-magpie")
            assert cm3 is not None
            statuses3 = {s["session_id"]: s["status"] for s in cm3["sessions"]}
            self.assertNotIn("local_soft_ack", statuses3)
            self.assertEqual(statuses3.get("local_hard_ask"), "waiting")

            # C. User answers the AskUserQuestion in Claude Magpie and turn finishes -> hard waiting clears!
            clock[0] = t0 + 30_000
            with hard_jsonl.open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps({"type": "user", "message": {"content": "Blue/green"}, "timestamp": t0 + 10_000})
                    + "\n"
                )
                fh.write(
                    json.dumps(
                        {
                            "type": "assistant",
                            "message": {"stop_reason": "end_turn", "content": [{"type": "text", "text": "Done."}]},
                            "timestamp": t0 + 20_000,
                        }
                    )
                    + "\n"
                )
                fh.write(
                    json.dumps({"type": "system", "subtype": "stop_hook_summary", "timestamp": t0 + 20_010})
                    + "\n"
                )
            hard_meta["latestUserFrameAt"] = t0 + 10_000
            hard_meta["lastTurnEdgeAt"] = t0 + 20_000
            hard_meta["lastActivityAt"] = t0 + 20_010
            hard_meta["lastFocusedAt"] = t0 + 25_000
            hard_meta_path.write_text(json.dumps(hard_meta), encoding="utf-8")

            snap4 = mon.refresh(sync_icloud=False)
            cm4 = _find_tool(snap4, mid, "claude-magpie")
            assert cm4 is not None
            self.assertEqual(cm4["sessions"], [])

            # D. Soft-waiting parent with an active working subagent: opening via Hub (ack_read)
            #    clears the soft wait and preserves `working` status for the running subagent!
            clock[0] = t0 + 60_000
            now_d = clock[0]
            (cp.claude_magpie_sessions_root / "local_soft_sub.json").write_text(
                json.dumps(
                    {
                        "sessionId": "local_soft_sub",
                        "cliSessionId": "cli-soft-sub",
                        "title": "Parent with background worker",
                        "latestUserFrameAt": now_d - 90_000,
                        "lastTurnEdgeAt": now_d - 40_000,
                        "lastActivityAt": now_d - 40_000,
                        "lastFocusedAt": now_d - 80_000,
                        "turnWrapUp": {
                            "description": "Kicked off background worker",
                            "needsUser": "Anything else while worker runs?",
                        },
                        "isArchived": False,
                    }
                ),
                encoding="utf-8",
            )
            (proj_dir / "cli-soft-sub.jsonl").write_text(
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {"stop_reason": "end_turn", "content": [{"type": "text", "text": "Worker running."}]},
                        "timestamp": now_d - 40_000,
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            sub_dir = proj_dir / "cli-soft-sub" / "subagents"
            sub_dir.mkdir(parents=True)
            sub_file = sub_dir / "agent-bg-1.jsonl"
            sub_file.write_text(
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {
                            "stop_reason": "tool_use",
                            "content": [{"type": "tool_use", "name": "Bash"}],
                        },
                        "timestamp": now_d - 5_000,
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            sub_ts = (now_d - 5_000) / 1000.0
            os.utime(sub_file, (sub_ts, sub_ts))

            snap5 = mon.refresh(sync_icloud=False)
            cm5 = _find_tool(snap5, mid, "claude-magpie")
            assert cm5 is not None
            self.assertEqual(len(cm5["sessions"]), 1)
            self.assertEqual(cm5["sessions"][0]["session_id"], "local_soft_sub")
            self.assertEqual(cm5["sessions"][0]["status"], "waiting")
            self.assertEqual(cm5["sessions"][0]["active_subagent_count"], 1)

            mon.ack_read(f"{mid}:claude-magpie:local_soft_sub")
            snap6 = mon.refresh(sync_icloud=False)
            cm6 = _find_tool(snap6, mid, "claude-magpie")
            assert cm6 is not None
            self.assertEqual(len(cm6["sessions"]), 1)
            self.assertEqual(cm6["sessions"][0]["session_id"], "local_soft_sub")
            self.assertEqual(cm6["sessions"][0]["status"], "working")
            self.assertEqual(cm6["sessions"][0]["active_subagent_count"], 1)
            self.assertEqual(cm6["sessions"][0]["attention_reason"], "")

    def test_project_and_environment_names_for_claude_codex_worktrees_and_remote_shards(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            t0 = 1_800_000_000_000
            paths = config_mod.HubPaths.from_state_dir(
                root / "state", icloud_root=root / "no-icloud"
            )
            cp = _make_empty_collector_paths(root / "clients")
            cp.claude_magpie_sessions_root.mkdir(parents=True)
            cp.claude_magpie_projects_root.mkdir(parents=True)

            # Claude presets file next to claude-code-sessions
            (cp.claude_magpie_sessions_root.parent / "ccd-session-presets.json").write_text(
                json.dumps(
                    {
                        "byAccount": {
                            "acc-1": {
                                "presets": [
                                    {
                                        "id": "env-euka-1",
                                        "name": "euka-work1",
                                        "target": {
                                            "kind": "local",
                                            "cwd": "/Users/dev/EukaWrok/projects/euka",
                                        },
                                    },
                                    {
                                        "id": "env-velodash",
                                        "name": "VeloDash",
                                        "target": {
                                            "kind": "local",
                                            "cwd": "/Users/dev/VeloWrok/velo_dash",
                                        },
                                    },
                                ]
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )

            # 1. Claude session matched by startedFromEnvironmentId -> euka-work1
            (cp.claude_magpie_sessions_root / "local_env_id.json").write_text(
                json.dumps(
                    {
                        "sessionId": "local_env_id",
                        "title": "Preset by env id",
                        "startedFromEnvironmentId": "env-euka-1",
                        "cwd": "/Users/dev/EukaWrok/projects/euka",
                        "latestUserFrameAt": t0 - 15_000,
                        "lastActivityAt": t0 - 5_000,
                    }
                ),
                encoding="utf-8",
            )
            # 2. Claude session matched by preset cwd fallback -> VeloDash
            (cp.claude_magpie_sessions_root / "local_env_cwd.json").write_text(
                json.dumps(
                    {
                        "sessionId": "local_env_cwd",
                        "title": "Preset by cwd",
                        "cwd": "/Users/dev/VeloWrok/velo_dash/",
                        "latestUserFrameAt": t0 - 20_000,
                        "lastActivityAt": t0 - 6_000,
                    }
                ),
                encoding="utf-8",
            )
            # 3. Claude scratch workspace must NOT expose ugly UUID/scratch folder name
            (cp.claude_magpie_sessions_root / "local_scratch.json").write_text(
                json.dumps(
                    {
                        "sessionId": "local_scratch",
                        "title": "Quick scratch note",
                        "envScopeId": "builtin_local",
                        "cwd": "/Users/dev/Library/Application Support/Claude-Magpie-3p/scratch-workspaces/b4ca3a42-06e7-4971-b90d-f33b3b4196c8/scratch-2026-12-03-81fd5f",
                        "latestUserFrameAt": t0 - 10_000,
                        "lastActivityAt": t0 - 3_000,
                    }
                ),
                encoding="utf-8",
            )

            # 4. Codex project assignments + projectless threads
            cp.codex_state_db.parent.mkdir(parents=True, exist_ok=True)
            con = sqlite3.connect(str(cp.codex_state_db))
            con.execute(
                """
                CREATE TABLE threads (
                    id TEXT PRIMARY KEY, title TEXT, name TEXT, cwd TEXT,
                    git_branch TEXT, first_user_message TEXT, preview TEXT,
                    created_at_ms INTEGER, updated_at_ms INTEGER,
                    created_at TEXT, updated_at TEXT, archived INTEGER,
                    rollout_path TEXT, source TEXT, thread_source TEXT,
                    attached_thread_parent_id TEXT, agent_nickname TEXT
                )
                """
            )
            con.execute(
                """
                INSERT INTO threads VALUES
                ('codex-assigned', 'Assigned codex task', 'Assigned codex task', '/Users/dev/EukaWrok/projects/euka', 'main', 'Fix billing', 'Done!', ?, ?, '', '', 0, '', 'desktop', 'user', '', ''),
                ('codex-projectless', 'Projectless codex chat', 'Projectless codex chat', '/Users/dev/Documents/Codex', '', 'Quick question', 'Answered', ?, ?, '', '', 0, '', 'desktop', 'user', '', '')
                """,
                (t0 - 20_000, t0 - 4_000, t0 - 20_000, t0 - 4_000),
            )
            con.commit()
            con.close()

            cp.codex_global_state.write_text(
                json.dumps(
                    {
                        "electron-thread-read-state-v1": {
                            "unreadByIdentity": {
                                "acct": {"local": ["codex-assigned", "codex-projectless"]}
                            }
                        },
                        "local-projects": {
                            "proj-euka": {
                                "id": "proj-euka",
                                "name": "euka-codex",
                                "rootPaths": ["/Users/dev/EukaWrok/projects/euka"],
                            }
                        },
                        "thread-project-assignments": {
                            "codex-assigned": {
                                "projectKind": "local",
                                "projectId": "proj-euka",
                            }
                        },
                        "projectless-thread-ids": ["codex-projectless"],
                    }
                ),
                encoding="utf-8",
            )

            mon = live_mod.LiveMonitor(
                paths=paths,
                local_only=True,
                collector_paths=cp,
                now_ms_fn=lambda: t0,
                ps_provider=lambda: [],
                cwd_resolver=lambda pids: {},
            )
            snap = mon.refresh(sync_icloud=False)
            mid = snap["machines"][0]["machine_id"]

            cm = _find_tool(snap, mid, "claude-magpie")
            assert cm is not None
            cm_by_id = {s["session_id"]: s for s in cm["sessions"]}
            self.assertEqual(cm_by_id["local_env_id"]["project_name"], "euka-work1")
            self.assertEqual(cm_by_id["local_env_cwd"]["project_name"], "VeloDash")
            self.assertEqual(cm_by_id["local_scratch"]["project_name"], "")

            cx = _find_tool(snap, mid, "codex")
            assert cx is not None
            cx_by_id = {s["session_id"]: s for s in cx["sessions"]}
            self.assertEqual(cx_by_id["codex-assigned"]["project_name"], "euka-codex")
            self.assertEqual(cx_by_id["codex-projectless"]["project_name"], "")

            # 5. Worktree & remote legacy shard fallback derivation
            self.assertEqual(
                live_mod._derive_project_name_from_cwd(
                    "/Users/dev/EukaWork/worktrees/gemini/work2/euka"
                ),
                "work2/euka",
            )
            self.assertEqual(
                live_mod._derive_project_name_from_cwd(
                    "/Volumes/Alan/VeloVideo/正杰AI博主"
                ),
                "正杰AI博主",
            )
            self.assertEqual(
                live_mod._derive_project_name_from_cwd("/Users/dev"),
                "",
            )

            legacy_remote = live_mod._finalize_effective_status(
                {
                    "uid": "remote:antigravity:s1",
                    "raw_status": "idle",
                    "has_unread": True,
                    "updated_at": t0,
                    "status_since": t0,
                    "title": "Remote task",
                    "cwd": "/Users/dev/EukaWork/worktrees/gemini/work2/euka",
                },
                merged_done_marks={},
                merged_read_acks={},
            )
            assert legacy_remote is not None
            self.assertEqual(legacy_remote["project_name"], "work2/euka")


if __name__ == "__main__":
    unittest.main()
