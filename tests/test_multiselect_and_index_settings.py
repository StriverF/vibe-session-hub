from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import hub.collectors as collectors_mod
import hub.config as config_mod
import hub.server as server_mod
import hub.storage as storage_mod
import hub.tool_registry as registry_mod


def _make_session(
    machine_id: str,
    tool: str,
    session_id: str,
    title: str,
    *,
    machine_name: str = "LocalMac",
    prs: list[dict[str, str]] | None = None,
    updated_at: int = 1_700_000_000_000,
) -> dict:
    return collectors_mod.build_session_record(
        machine_id=machine_id,
        machine_name=machine_name,
        tool=tool,
        session_id=session_id,
        title=title,
        first_prompt=title,
        summary=title,
        prs=prs,
        updated_at=updated_at,
        search_text=title,
    )


def _write_node_shard(
    path: Path, machine_id: str, machine_name: str, sessions: list[dict]
) -> None:
    lines = [
        json.dumps(
            {
                "_meta": True,
                "machine_id": machine_id,
                "machine_name": machine_name,
                "machine_type": "mac-studio",
                "exported_at": 1_700_000_000_000,
            },
            ensure_ascii=False,
        )
    ]
    for s in sessions:
        lines.append(json.dumps(s, ensure_ascii=False))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


class TestMultiSelectAndIndexSettings(unittest.TestCase):
    def test_indexable_tool_registry_matches_collector_registry(self) -> None:
        collector_names = [entry.name for entry in collectors_mod.COLLECTOR_REGISTRY]
        self.assertEqual(list(registry_mod.INDEXABLE_TOOL_IDS), collector_names)

        catalog = registry_mod.export_client_tool_catalog()
        catalog_indexable = [item["tool"] for item in catalog["indexable_tools"]]
        self.assertEqual(catalog_indexable, collector_names)

    def test_preferences_disabled_index_tools_validation_and_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            prefs_file = Path(tmp) / "preferences.json"
            initial = config_mod.get_preferences(preferences_file=prefs_file)
            self.assertEqual(initial["disabled_index_tools"], [])

            updated = config_mod.update_preferences(
                theme="forest-sage",
                port=18901,
                disabled_index_tools=["cursor", "unknown-tool", "cursor", "gemini-web", "codex"],
                preferences_file=prefs_file,
            )
            # Only valid local collectors are kept, deduplicated in canonical registry order.
            self.assertEqual(updated["disabled_index_tools"], ["codex", "cursor"])
            self.assertEqual(updated["theme"], "forest-sage")
            self.assertEqual(updated["port"], 18901)

            # Updating theme alone preserves disabled_index_tools and port.
            after_theme = config_mod.update_preferences(
                theme="warm-paper", preferences_file=prefs_file
            )
            self.assertEqual(after_theme["disabled_index_tools"], ["codex", "cursor"])
            self.assertEqual(after_theme["port"], 18901)

            # Re-enabling all tools clears disabled_index_tools.
            cleared = config_mod.update_preferences(
                disabled_index_tools=[], preferences_file=prefs_file
            )
            self.assertEqual(cleared["disabled_index_tools"], [])
            self.assertEqual(cleared["theme"], "warm-paper")

    def test_multi_tool_filter_search_empty_keyword_and_pr_over_http(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = config_mod.HubPaths.from_state_dir(
                root / "state", icloud_root=root / "no-icloud"
            )
            store = storage_mod.SessionHubStore(local_only=True, paths=paths)
            minfo = store._get_machine_info()
            mid = minfo["machine_id"]

            seed = [
                _make_session(
                    mid,
                    "claude-desktop",
                    "c1",
                    "Auth gateway rollout PR #6306",
                    prs=[{"number": "6306", "repo": "acme/app", "url": "https://github.com/acme/app/pull/6306"}],
                    updated_at=4000,
                ),
                _make_session(
                    mid,
                    "codex",
                    "x1",
                    "Auth gateway retry logic",
                    updated_at=3000,
                ),
                _make_session(
                    mid,
                    "antigravity",
                    "a1",
                    "Auth gateway UI polish PR #6306",
                    prs=[{"number": "6306", "repo": "acme/app", "url": "https://github.com/acme/app/pull/6306"}],
                    updated_at=2000,
                ),
                _make_session(
                    mid,
                    "cursor",
                    "u1",
                    "Auth gateway cursor notes PR #6306",
                    prs=[{"number": "6306", "repo": "acme/app", "url": "https://github.com/acme/app/pull/6306"}],
                    updated_at=1000,
                ),
            ]
            with mock.patch.object(storage_mod, "collect_all_local_sessions", return_value=seed):
                store.sync_now(force_local=True)

            srv = server_mod.create_http_server(store, host="127.0.0.1", port=0)
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            port = srv.server_port

            try:
                # 1. Empty query + comma-separated multi-tool selection
                with urlopen(
                    f"http://127.0.0.1:{port}/api/search?tool=claude-desktop,codex,antigravity",
                    timeout=2,
                ) as resp:
                    res = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(
                    [item["tool"] for item in res["items"]],
                    ["claude-desktop", "codex", "antigravity"],
                )

                # 2. Repeated tool query params + keyword query
                with urlopen(
                    f"http://127.0.0.1:{port}/api/search?q=gateway&tool=codex&tool=cursor",
                    timeout=2,
                ) as resp:
                    res_kw = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(
                    {item["tool"] for item in res_kw["items"]},
                    {"codex", "cursor"},
                )

                # 3. PR query + multi-tool filter + only_pr=1
                with urlopen(
                    f"http://127.0.0.1:{port}/api/search?q=6306&tool=claude-desktop,antigravity&only_pr=1",
                    timeout=2,
                ) as resp:
                    res_pr = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(
                    {item["tool"] for item in res_pr["items"]},
                    {"claude-desktop", "antigravity"},
                )

                # 4. Single tool still works identically
                with urlopen(
                    f"http://127.0.0.1:{port}/api/search?tool=cursor",
                    timeout=2,
                ) as resp:
                    res_single = json.loads(resp.read().decode("utf-8"))
                self.assertEqual([item["tool"] for item in res_single["items"]], ["cursor"])
            finally:
                srv.shutdown()
                srv.server_close()
                store.close()

    def test_disabled_index_tools_skips_collector_preserves_remote_and_restores(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = config_mod.HubPaths.from_state_dir(
                root / "state", icloud_root=root / "no-icloud"
            )
            store = storage_mod.SessionHubStore(local_only=True, paths=paths)
            minfo = store._get_machine_info()
            mid = minfo["machine_id"]

            # Seed a remote machine shard that also has a Cursor session
            _write_node_shard(
                paths.nodes_dir / "mac-remote99.jsonl",
                "mac-remote99",
                "Office Mac Studio",
                [
                    _make_session(
                        "mac-remote99",
                        "cursor",
                        "remote-cur-1",
                        "Remote Studio Cursor Session",
                        machine_name="Office Mac Studio",
                        updated_at=5000,
                    )
                ],
            )

            call_counts = {"cursor": 0, "codex": 0, "antigravity": 0}

            def collect_cursor(m_id: str, m_name: str, _cache):
                call_counts["cursor"] += 1
                return [
                    _make_session(
                        m_id, "cursor", "local-cur-1", "Local Cursor Session", machine_name=m_name, updated_at=4000
                    )
                ]

            def collect_codex(m_id: str, m_name: str, _cache):
                call_counts["codex"] += 1
                return [
                    _make_session(
                        m_id, "codex", "local-codex-1", "Local Codex Session", machine_name=m_name, updated_at=3000
                    )
                ]

            def collect_antigravity(m_id: str, m_name: str, _cache):
                call_counts["antigravity"] += 1
                return [
                    _make_session(
                        m_id, "antigravity", "local-agy-1", "Local Antigravity Session", machine_name=m_name, updated_at=2000
                    )
                ]

            fake_registry = (
                collectors_mod.CollectorEntry(name="cursor", collect=collect_cursor),
                collectors_mod.CollectorEntry(name="codex", collect=collect_codex),
                collectors_mod.CollectorEntry(name="antigravity", collect=collect_antigravity),
            )

            srv = server_mod.create_http_server(store, host="127.0.0.1", port=0)
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            port = srv.server_port

            def post_json(path: str, payload: dict) -> dict:
                req = Request(
                    f"http://127.0.0.1:{port}{path}",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "X-Vibe-Hub": "1",
                        "Host": f"127.0.0.1:{port}",
                    },
                    method="POST",
                )
                with urlopen(req, timeout=2) as resp:
                    return json.loads(resp.read().decode("utf-8"))

            try:
                with mock.patch.object(collectors_mod, "COLLECTOR_REGISTRY", fake_registry):
                    # Initial sync: all collectors run
                    sync1 = post_json("/api/sync", {"force_local": True})
                    self.assertTrue(sync1["ok"])
                    self.assertEqual(sync1["total_sessions"], 4)
                    self.assertEqual(call_counts, {"cursor": 1, "codex": 1, "antigravity": 1})

                    # Reject non-list disabled_index_tools with 400
                    bad_req = Request(
                        f"http://127.0.0.1:{port}/api/preferences",
                        data=json.dumps({"disabled_index_tools": "cursor"}).encode("utf-8"),
                        headers={
                            "Content-Type": "application/json",
                            "X-Vibe-Hub": "1",
                            "Host": f"127.0.0.1:{port}",
                        },
                        method="POST",
                    )
                    with self.assertRaises(HTTPError) as ctx:
                        urlopen(bad_req, timeout=2)
                    self.assertEqual(ctx.exception.code, 400)

                    # Disable Cursor via preferences API and sync
                    pref_res = post_json(
                        "/api/preferences", {"disabled_index_tools": ["cursor"]}
                    )
                    self.assertEqual(pref_res["preferences"]["disabled_index_tools"], ["cursor"])

                    sync2 = post_json("/api/sync", {"force_local": True})
                    self.assertTrue(sync2["ok"])
                    self.assertEqual(sync2["disabled_index_tools"], ["cursor"])
                    # Cursor collector must NOT be invoked again!
                    self.assertEqual(call_counts["cursor"], 1)
                    self.assertEqual(call_counts["codex"], 2)
                    self.assertEqual(call_counts["antigravity"], 2)
                    # Local cursor removed, remote Mac Studio cursor preserved!
                    self.assertEqual(sync2["total_sessions"], 3)

                    with urlopen(f"http://127.0.0.1:{port}/api/facets", timeout=2) as resp:
                        facets = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(facets["preferences"]["disabled_index_tools"], ["cursor"])
                    self.assertEqual(facets["local_total"], 2)
                    self.assertEqual(facets["local_tool_counts"], {"codex": 1, "antigravity": 1})
                    self.assertEqual(facets["sync_config"]["auto_sync_enabled"], True)
                    self.assertEqual(facets["sync_config"]["interval_sec"], 90)
                    self.assertGreater(facets["sync_config"]["last_sync_at"], 0)

                    # Verify remote Cursor session still searchable
                    with urlopen(f"http://127.0.0.1:{port}/api/search?tool=cursor", timeout=2) as resp:
                        cur_search = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(len(cur_search["items"]), 1)
                    self.assertEqual(cur_search["items"][0]["machine_id"], "mac-remote99")

                    # Re-enable Cursor and sync again -> local Cursor session returns
                    post_json("/api/preferences", {"disabled_index_tools": []})
                    sync3 = post_json("/api/sync", {"force_local": True})
                    self.assertEqual(call_counts["cursor"], 2)
                    self.assertEqual(sync3["total_sessions"], 4)

                    # Verify frontend static assets for Settings modal (including theme tab) & module
                    with urlopen(f"http://127.0.0.1:{port}/", timeout=2) as resp:
                        index_html = resp.read().decode("utf-8")
                    self.assertIn('id="openSettingsModalBtn"', index_html)
                    self.assertIn('id="settingsModal"', index_html)
                    self.assertIn('id="settingsPanelIndex"', index_html)
                    self.assertIn('id="settingsPanelTheme"', index_html)
                    self.assertIn('id="indexToolsGrid"', index_html)
                    self.assertIn('id="themeGrid"', index_html)
                    self.assertIn('id="syncNowBtn"', index_html)
                    self.assertNotIn('id="openThemeModalBtn"', index_html)
                    self.assertNotIn('id="appearanceModal"', index_html)

                    with urlopen(f"http://127.0.0.1:{port}/js/settings.js", timeout=2) as resp:
                        self.assertEqual(resp.status, 200)
                        self.assertIn("javascript", resp.headers.get("Content-Type", ""))
            finally:
                srv.shutdown()
                srv.server_close()
                store.close()


if __name__ == "__main__":
    unittest.main()
