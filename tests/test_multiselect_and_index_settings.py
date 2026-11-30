from __future__ import annotations

import json
import shutil
import subprocess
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

    def test_concurrent_update_preferences_preserves_independent_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            prefs_file = Path(tmp) / "preferences.json"
            errors: list[Exception] = []
            barrier = threading.Barrier(2)

            def write_theme() -> None:
                try:
                    barrier.wait()
                    for _ in range(25):
                        config_mod.update_preferences(
                            theme="forest-sage", preferences_file=prefs_file
                        )
                except Exception as exc:
                    errors.append(exc)

            def write_disabled() -> None:
                try:
                    barrier.wait()
                    for _ in range(25):
                        config_mod.update_preferences(
                            disabled_index_tools=["codex", "cursor"],
                            preferences_file=prefs_file,
                        )
                except Exception as exc:
                    errors.append(exc)

            t1 = threading.Thread(target=write_theme)
            t2 = threading.Thread(target=write_disabled)
            t1.start()
            t2.start()
            t1.join()
            t2.join()

            self.assertEqual(errors, [])
            final_prefs = config_mod.get_preferences(preferences_file=prefs_file)
            self.assertEqual(final_prefs["theme"], "forest-sage")
            self.assertEqual(final_prefs["disabled_index_tools"], ["codex", "cursor"])

    def test_settings_js_serializes_saves_and_awaits_persistence_before_sync(self) -> None:
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node is not installed in this environment")

        repo_root = Path(__file__).resolve().parent.parent
        settings_url = (repo_root / "static" / "js" / "settings.js").as_uri()
        state_url = (repo_root / "static" / "js" / "state.js").as_uri()

        script = f"""
import assert from "node:assert/strict";

function makeClassList(initial = []) {{
  const set = new Set(initial);
  return {{
    add: (...cls) => cls.forEach((c) => set.add(c)),
    remove: (...cls) => cls.forEach((c) => set.delete(c)),
    toggle: (c, force) => (force === undefined ? (set.has(c) ? set.delete(c) : set.add(c)) : (force ? set.add(c) : set.delete(c))),
    contains: (c) => set.has(c),
  }};
}}

function makeEl(id, initialClasses = []) {{
  return {{
    id,
    textContent: "",
    innerHTML: "",
    disabled: false,
    classList: makeClassList(initialClasses),
    addEventListener: () => {{}},
    querySelectorAll: () => [],
  }};
}}

const elements = new Map([
  ["toast", makeEl("toast", ["hidden"])],
  ["settingsModal", makeEl("settingsModal")],
  ["syncNowBtn", makeEl("syncNowBtn")],
  ["syncNowBtnLabel", makeEl("syncNowBtnLabel")],
  ["settingsPendingNotice", makeEl("settingsPendingNotice", ["hidden"])],
]);

globalThis.document = {{
  documentElement: {{ dataset: {{ theme: "prism-aurora" }} }},
  getElementById: (id) => elements.get(id) || null,
}};
globalThis.window = {{ location: {{ origin: "http://127.0.0.1:17380" }} }};

function deferred() {{
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {{ resolve = res; reject = rej; }});
  return {{ promise, resolve, reject }};
}}

let prefInFlight = 0;
let maxPrefInFlight = 0;
const prefRequests = [];
const syncRequests = [];
const events = [];

globalThis.fetch = (url, opts = {{}}) => {{
  const body = opts.body ? JSON.parse(opts.body) : {{}};
  if (url === "/api/preferences") {{
    prefInFlight += 1;
    maxPrefInFlight = Math.max(maxPrefInFlight, prefInFlight);
    const d = deferred();
    const rec = {{
      disabled: body.disabled_index_tools,
      resolveOk: () => {{
        prefInFlight -= 1;
        events.push(`pref:done:${{body.disabled_index_tools.join(",")}}`);
        d.resolve({{
          json: async () => ({{
            ok: true,
            preferences: {{ theme: "prism-aurora", disabled_index_tools: body.disabled_index_tools }},
          }}),
        }});
      }},
      rejectFail: () => {{
        prefInFlight -= 1;
        events.push(`pref:fail:${{body.disabled_index_tools.join(",")}}`);
        d.resolve({{
          json: async () => ({{ ok: false, error: "disk error" }}),
        }});
      }},
    }};
    events.push(`pref:start:${{body.disabled_index_tools.join(",")}}`);
    prefRequests.push(rec);
    return d.promise;
  }}
  if (url === "/api/sync") {{
    const d = deferred();
    events.push("sync:start");
    syncRequests.push({{
      resolveOk: () => {{
        events.push("sync:done");
        d.resolve({{
          json: async () => ({{
            ok: true,
            total_sessions: 10,
            elapsed_ms: 5,
            last_sync_at: 1700000000000,
          }}),
        }});
      }},
    }});
    return d.promise;
  }}
  throw new Error(`Unexpected fetch URL: ${{url}}`);
}};

const {{ state }} = await import({json.dumps(state_url)});
const {{
  runManualSync,
  syncPersistedDisabledToolsFromServer,
  toggleIndexTool,
}} = await import({json.dumps(settings_url)});

syncPersistedDisabledToolsFromServer([]);

// 1. Rapid toggles serialize and coalesce without concurrent preference POSTs.
const p1 = toggleIndexTool("codex", false);
const p2 = toggleIndexTool("cursor", false);
const p3 = toggleIndexTool("gemini", false);

await Promise.resolve();
assert.equal(prefRequests.length, 1, "Only one preference save should be in flight at a time");
assert.deepEqual(prefRequests[0].disabled, ["codex"]);
assert.equal(maxPrefInFlight, 1);

// Server hydration arriving while save is in flight must not clobber optimistic toggles.
syncPersistedDisabledToolsFromServer([]);
assert.deepEqual(state.disabledIndexTools, ["codex", "cursor", "gemini"]);

prefRequests[0].resolveOk();
await new Promise((r) => setTimeout(r, 0));
assert.equal(prefRequests.length, 2, "Coalesced follow-up save should send latest snapshot");
assert.deepEqual(prefRequests[1].disabled, ["codex", "cursor", "gemini"]);
assert.equal(maxPrefInFlight, 1);

// 2. Starting sync while save #2 is still pending must wait for persistence before /api/sync.
const syncP = runManualSync({{ reason: "manual" }});
await new Promise((r) => setTimeout(r, 0));
assert.equal(syncRequests.length, 0, "/api/sync must not start before pending preference save finishes");

prefRequests[1].resolveOk();
await Promise.all([p1, p2, p3]);
await new Promise((r) => setTimeout(r, 0));
assert.equal(syncRequests.length, 1, "/api/sync should start once preference save finishes");
assert.ok(
  events.indexOf("pref:done:codex,cursor,gemini") < events.indexOf("sync:start"),
  `Expected pref save completion before sync start: ${{JSON.stringify(events)}}`
);

// 3. A new toggle made mid-sync must remain dirty after that sync finishes.
const p4 = toggleIndexTool("antigravity", false);
await new Promise((r) => setTimeout(r, 0));
assert.equal(prefRequests.length, 3);
prefRequests[2].resolveOk();
await p4;

syncRequests[0].resolveOk();
await syncP;
assert.equal(state.indexConfigDirty, true, "Mid-sync toggle must stay dirty until a subsequent sync");

// Apply the mid-sync toggle cleanly.
const syncP2 = runManualSync({{ reason: "manual" }});
await new Promise((r) => setTimeout(r, 0));
assert.equal(syncRequests.length, 2);
syncRequests[1].resolveOk();
await syncP2;
assert.equal(state.indexConfigDirty, false);

// 4. Failed save rolls back UI state and skips spurious config-triggered sync.
const pFail = toggleIndexTool("grok-bot", false);
await new Promise((r) => setTimeout(r, 0));
assert.equal(prefRequests.length, 4);
const configSyncP = runManualSync({{ reason: "config" }});
prefRequests[3].rejectFail();
await pFail;
const configSyncRes = await configSyncP;
assert.equal(configSyncRes, null);
assert.equal(syncRequests.length, 2, "Failed preference save must not trigger /api/sync");
assert.deepEqual(state.disabledIndexTools, ["codex", "cursor", "gemini", "antigravity"]);
assert.equal(state.indexConfigDirty, false);

console.log("JS settings concurrency tests OK");
"""
        proc = subprocess.run(
            [node_bin, "--input-type=module", "-e", script],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"Node settings.js behavioral test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )
        self.assertIn("JS settings concurrency tests OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
