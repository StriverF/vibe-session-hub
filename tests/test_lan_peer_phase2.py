from __future__ import annotations

import http.client
import json
import os
import stat
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import hub.config as config_mod
import hub.lan_peer as lan_mod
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
        with urlopen(req, timeout=6) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def _get_json(url: str) -> tuple[int, dict]:
    with urlopen(url, timeout=6) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def _empty_collector_paths(base: Path) -> live_mod.LiveCollectorPaths:
    return live_mod.LiveCollectorPaths(
        claude_magpie_sessions_root=base / "cm_s",
        claude_magpie_projects_root=base / "cm_p",
        claude_desktop_sessions_root=base / "cd_s",
        claude_desktop_projects_root=base / "cd_p",
        codex_state_db=base / "cx/s.db",
        codex_hist_db=base / "cx/h.db",
        codex_global_state=base / "cx/g.json",
        codex_locks_dir=base / "cx/l",
        cursor_gs_db=base / "cu/s.db",
        antigravity_dbs=(base / "ag/s.db",),
        antigravity_presence_dir=base / "ag/p",
    )


def _wait_until(predicate, timeout_sec: float = 4.0, step_sec: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(step_sec)
    return bool(predicate())


class TestLanPeerPhase2(unittest.TestCase):
    def test_host_port_parser_and_local_only_enforcement(self) -> None:
        self.assertEqual(
            lan_mod.parse_peer_host_port("192.168.1.42"), ("192.168.1.42", 17385)
        )
        self.assertEqual(
            lan_mod.parse_peer_host_port("192.168.1.42:19000"), ("192.168.1.42", 19000)
        )
        self.assertEqual(
            lan_mod.parse_peer_host_port("http://mac-studio.local:17388"),
            ("mac-studio.local", 17388),
        )
        self.assertEqual(
            lan_mod.parse_peer_host_port("[::1]:17390"), ("::1", 17390)
        )
        # Reject invalid or unsafe host inputs
        for bad in (
            "",
            "-evil",
            "http://user:pass@192.168.1.2:17385",
            "http://192.168.1.2:17385/path",
            "192.168.1.2:99999",
            "host with spaces",
            "../etc/passwd",
        ):
            self.assertIsNone(lan_mod.parse_peer_host_port(bad), f"Expected None for {bad!r}")

        with tempfile.TemporaryDirectory() as tmp:
            paths = config_mod.HubPaths.from_state_dir(
                Path(tmp) / "state", icloud_root=Path(tmp) / "no-ic"
            )
            mgr = lan_mod.LanPeerManager(
                paths=paths, local_only=True, bind_host="127.0.0.1", enable_bonjour=False
            )
            ok, _ = mgr.start(port=0)
            self.assertFalse(ok)
            self.assertFalse(mgr.is_running())
            cfg_res = mgr.set_config(enabled=True, port=17385)
            self.assertFalse(cfg_res["ok"])
            code_res = mgr.generate_pairing_code()
            self.assertFalse(code_res["ok"])
            pair_res = mgr.pair_with(host="127.0.0.1", port=17385, code="123456")
            self.assertFalse(pair_res["ok"])
            self.assertEqual(mgr.discover_peers(), [])

    def test_two_node_end_to_end_pairing_sse_remote_open_ack_security_and_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            icloud_root = root / "icloud"
            icloud_root.mkdir(parents=True)
            icloud_sync = icloud_root / "VibeSessionHub"

            now_ms = int(time.time() * 1000)

            # Setup Node A (MacBook Pro)
            paths_a = config_mod.HubPaths.from_state_dir(
                root / "state_a", icloud_root=icloud_root, icloud_sync_root=icloud_sync
            )
            paths_a.machine_file.parent.mkdir(parents=True, exist_ok=True)
            paths_a.machine_file.write_text(
                json.dumps(
                    {
                        "machine_id": "mac-node-a",
                        "machine_name": "MacBook Pro A",
                        "machine_type": "macbook-pro",
                        "machine_model": "MacBook Pro",
                    }
                ),
                encoding="utf-8",
            )
            cp_a = _empty_collector_paths(root / "clients_a")

            # Setup Node B (Mac Studio) with an active waiting session
            paths_b = config_mod.HubPaths.from_state_dir(
                root / "state_b", icloud_root=icloud_root, icloud_sync_root=icloud_sync
            )
            paths_b.machine_file.parent.mkdir(parents=True, exist_ok=True)
            paths_b.machine_file.write_text(
                json.dumps(
                    {
                        "machine_id": "mac-node-b",
                        "machine_name": "Mac Studio B",
                        "machine_type": "mac-studio",
                        "machine_model": "Mac Studio",
                    }
                ),
                encoding="utf-8",
            )
            cp_b = _empty_collector_paths(root / "clients_b")
            cp_b.claude_magpie_sessions_root.mkdir(parents=True)
            (cp_b.claude_magpie_sessions_root / "local_b_wait.json").write_text(
                json.dumps(
                    {
                        "sessionId": "local_b_wait",
                        "title": "Node B waiting decision",
                        "latestUserFrameAt": now_ms - 120_000,
                        "lastTurnEdgeAt": now_ms - 30_000,
                        "lastActivityAt": now_ms - 30_000,
                        "lastFocusedAt": now_ms - 90_000,
                        "interruptedAwaitingPerson": True,
                        "turnWrapUp": {
                            "description": "Waiting on user",
                            "needsUser": "Deploy release now?",
                        },
                        "isArchived": False,
                    }
                ),
                encoding="utf-8",
            )

            store_a = storage_mod.SessionHubStore(local_only=False, paths=paths_a)
            store_b = storage_mod.SessionHubStore(local_only=False, paths=paths_b)
            mon_a = live_mod.LiveMonitor(
                paths=paths_a, local_only=False, collector_paths=cp_a, ps_provider=lambda: []
            )
            mon_b = live_mod.LiveMonitor(
                paths=paths_b, local_only=False, collector_paths=cp_b, ps_provider=lambda: []
            )
            lan_a = lan_mod.LanPeerManager(
                paths=paths_a,
                local_only=False,
                live_monitor=mon_a,
                store=store_a,
                bind_host="127.0.0.1",
                enable_bonjour=False,
            )
            lan_b = lan_mod.LanPeerManager(
                paths=paths_b,
                local_only=False,
                live_monitor=mon_b,
                store=store_b,
                bind_host="127.0.0.1",
                enable_bonjour=False,
            )

            srv_a = server_mod.create_http_server(
                store_a, host="127.0.0.1", port=0, live_monitor=mon_a, lan_peer_manager=lan_a
            )
            srv_b = server_mod.create_http_server(
                store_b, host="127.0.0.1", port=0, live_monitor=mon_b, lan_peer_manager=lan_b
            )
            base_a = f"http://127.0.0.1:{srv_a.server_port}"
            base_b = f"http://127.0.0.1:{srv_b.server_port}"

            ta = threading.Thread(target=srv_a.serve_forever, daemon=True)
            tb = threading.Thread(target=srv_b.serve_forever, daemon=True)
            ta.start()
            tb.start()

            try:
                mon_a.refresh(sync_icloud=True, force_icloud=True)
                mon_b.refresh(sync_icloud=True, force_icloud=True)

                # Start both LAN peer listeners on ephemeral ports (0)
                ok_a, _ = lan_a.start(port=0)
                ok_b, _ = lan_b.start(port=0)
                self.assertTrue(ok_a)
                self.assertTrue(ok_b)
                lan_port_b = lan_b.listen_port()
                self.assertGreater(lan_port_b, 0)

                # Security 1: Main UI /api/lan/* POST rejects missing header & foreign Origin
                req_no_hdr = Request(
                    f"{base_a}/api/lan/pairing-code",
                    data=b"{}",
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(HTTPError) as ctx_403:
                    urlopen(req_no_hdr, timeout=5)
                self.assertEqual(ctx_403.exception.code, 403)

                st_bad_orig, _ = _post_json(
                    f"{base_a}/api/lan/pairing-code",
                    {},
                    headers={"Origin": "https://evil.example"},
                )
                self.assertEqual(st_bad_orig, 403)

                # Security 2: LAN peer listener rejects non-peer paths (404) & unsigned /peer/live (401)
                conn = http.client.HTTPConnection("127.0.0.1", lan_port_b, timeout=5)
                conn.request("GET", "/api/search")
                r404 = conn.getresponse()
                r404.read()
                self.assertEqual(r404.status, 404)

                conn.request("GET", "/peer/live")
                r401 = conn.getresponse()
                r401.read()
                self.assertEqual(r401.status, 401)
                conn.close()

                # Security 3: Brute-force cap (5 wrong attempts invalidates active pairing code)
                st_c1, c1_body = _post_json(f"{base_b}/api/lan/pairing-code", {})
                self.assertEqual(st_c1, 200)
                first_code = c1_body["code"]
                wrong_code = "000000" if first_code != "000000" else "999999"
                for _ in range(lan_mod.PAIRING_MAX_ATTEMPTS):
                    st_w, _ = _post_json(
                        f"{base_a}/api/lan/pair",
                        {"host": "127.0.0.1", "port": lan_port_b, "code": wrong_code},
                    )
                    self.assertEqual(st_w, 400)
                # Even the real code is now invalidated!
                st_inv, _ = _post_json(
                    f"{base_a}/api/lan/pair",
                    {"host": "127.0.0.1", "port": lan_port_b, "code": first_code},
                )
                self.assertEqual(st_inv, 400)

                # Mutual pairing with a fresh 6-digit code
                st_c2, c2_body = _post_json(f"{base_b}/api/lan/pairing-code", {})
                self.assertEqual(st_c2, 200)
                real_code = c2_body["code"]

                st_pair, pair_body = _post_json(
                    f"{base_a}/api/lan/pair",
                    {"host": "127.0.0.1", "port": lan_port_b, "code": real_code},
                )
                self.assertEqual(st_pair, 200)
                self.assertTrue(pair_body["ok"])
                self.assertEqual(pair_body["peer"]["machine_id"], "mac-node-b")

                # Single-use code cannot be reused
                st_reuse, _ = _post_json(
                    f"{base_a}/api/lan/pair",
                    {"host": "127.0.0.1", "port": lan_port_b, "code": real_code},
                )
                self.assertEqual(st_reuse, 400)

                # peers.json saved with strict 0600 permissions & /api/lan/status never leaks secret_hex
                mode_a = stat.S_IMODE(os.stat(paths_a.peers_file).st_mode)
                mode_b = stat.S_IMODE(os.stat(paths_b.peers_file).st_mode)
                self.assertEqual(mode_a, 0o600)
                self.assertEqual(mode_b, 0o600)
                _, lan_status_a = _get_json(f"{base_a}/api/lan/status")
                self.assertNotIn("secret_hex", json.dumps(lan_status_a))

                # Security 4: Anti-replay check on HMAC-signed /peer/live
                peers_a_raw = json.loads(paths_a.peers_file.read_text(encoding="utf-8"))
                secret_hex = peers_a_raw["peers"]["mac-node-b"]["secret_hex"]
                signed_hdrs = lan_mod.build_signed_headers(
                    sender_id="mac-node-a",
                    secret_hex=secret_hex,
                    method="GET",
                    path="/peer/live",
                )
                c_rep = http.client.HTTPConnection("127.0.0.1", lan_port_b, timeout=5)
                c_rep.request("GET", "/peer/live", headers=signed_hdrs)
                resp_ok = c_rep.getresponse()
                resp_ok.read()
                self.assertEqual(resp_ok.status, 200)
                # Replay exact same headers (same nonce) -> MUST fail 401!
                c_rep.request("GET", "/peer/live", headers=signed_hdrs)
                resp_replay = c_rep.getresponse()
                resp_replay.read()
                self.assertEqual(resp_replay.status, 401)
                c_rep.close()

                # Wait for real-time LAN SSE sync: Node A should see Node B connected over LAN (< 1s)
                def _node_a_sees_b_lan() -> bool:
                    snap = mon_a.get_snapshot(max_age_sec=0.0)
                    for m in snap.get("machines") or []:
                        if m["machine_id"] == "mac-node-b" and m.get("lan_connected"):
                            return m["counts"]["waiting"] == 1
                    return False

                self.assertTrue(_wait_until(_node_a_sees_b_lan, timeout_sec=4.0))
                snap_a = mon_a.get_snapshot(max_age_sec=0.0)
                self.assertEqual(snap_a["lan_connected_count"], 1)
                self.assertIn("lan", snap_a["sync_mode"])
                node_b_entry = next(
                    m for m in snap_a["machines"] if m["machine_id"] == "mac-node-b"
                )
                self.assertTrue(node_b_entry["can_remote_open_lan"])
                self.assertEqual(node_b_entry["sync_transport"], "lan")

                # Remote Open Session on Node B directly from Node A!
                target_uid = "mac-node-b:claude-magpie:local_b_wait"
                with mock.patch.object(
                    lan_mod,
                    "open_verified_session_locally",
                    return_value={"ok": True, "message": "opened on B", "action": "deep_link_pid"},
                ) as mock_remote_open:
                    st_ro, ro_body = _post_json(
                        f"{base_a}/api/lan/remote-open",
                        {
                            "machine_id": "mac-node-b",
                            "uid": target_uid,
                            "action": "open_session",
                        },
                    )
                    self.assertEqual(st_ro, 200)
                    self.assertTrue(ro_body["ok"])
                    mock_remote_open.assert_called_once()
                    self.assertEqual(
                        mock_remote_open.call_args.args[0]["session_id"], "local_b_wait"
                    )

                # Remote Open Idle Tool on Node B directly from Node A!
                with mock.patch.object(
                    lan_mod,
                    "open_tool_app_locally",
                    return_value={"ok": True, "message": "已打开 Cursor", "action": "open_app"},
                ) as mock_remote_tool:
                    st_rt, rt_body = _post_json(
                        f"{base_a}/api/lan/remote-open",
                        {
                            "machine_id": "mac-node-b",
                            "tool": "cursor",
                            "action": "open_tool",
                        },
                    )
                    self.assertEqual(st_rt, 200)
                    self.assertTrue(rt_body["ok"])
                    mock_remote_tool.assert_called_once_with("cursor")

                # Cross-Mac Done Ack over LAN: marking Node B's session done on Node A clears it on Node B in < 1s!
                self.assertEqual(
                    mon_b.get_snapshot(max_age_sec=0.0)["summary"]["waiting"], 1
                )
                st_done, _ = _post_json(
                    f"{base_a}/api/live/done", {"uid": target_uid}
                )
                self.assertEqual(st_done, 200)
                self.assertTrue(
                    _wait_until(
                        lambda: mon_b.get_snapshot(max_age_sec=0.0)["summary"]["waiting"] == 0,
                        timeout_sec=3.0,
                    )
                )

                # Disconnect Fallback: stopping Node B's LAN peer drops lan_connected cleanly and falls back to iCloud!
                lan_b.stop()
                self.assertTrue(
                    _wait_until(
                        lambda: mon_a.get_snapshot(max_age_sec=0.0)["lan_connected_count"] == 0,
                        timeout_sec=4.0,
                    )
                )
                snap_fallback = mon_a.get_snapshot(max_age_sec=0.0)
                node_b_fb = next(
                    m for m in snap_fallback["machines"] if m["machine_id"] == "mac-node-b"
                )
                self.assertFalse(node_b_fb["lan_connected"])
                self.assertFalse(node_b_fb["can_remote_open_lan"])
                self.assertEqual(node_b_fb["sync_transport"], "icloud")

                # Unpair removes peer from Node A
                st_unpair, unpair_body = _post_json(
                    f"{base_a}/api/lan/unpair", {"machine_id": "mac-node-b"}
                )
                self.assertEqual(st_unpair, 200)
                self.assertEqual(unpair_body["status"]["paired_count"], 0)
            finally:
                srv_a.request_shutdown(delay_sec=0.0)
                srv_b.request_shutdown(delay_sec=0.0)
                ta.join(timeout=5)
                tb.join(timeout=5)
                srv_a.server_close()
                srv_b.server_close()
                store_a.close()
                store_b.close()

    def test_unpair_revokes_existing_inbound_stream_and_remote_open_enforces_mode(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            now_ms = 1_800_000_000_000
            paths_a = config_mod.HubPaths.from_state_dir(
                root / "state_a", icloud_root=root / "icloud"
            )
            config_mod.update_machine_name(
                "Node Alpha", machine_file=paths_a.machine_file
            )
            cp_a = _empty_collector_paths(root / "clients_a")
            mon_a = live_mod.LiveMonitor(
                paths=paths_a,
                local_only=False,
                collector_paths=cp_a,
                now_ms_fn=lambda: now_ms,
                ps_provider=lambda: [],
                cwd_resolver=lambda pids: {},
            )
            lan_a = lan_mod.LanPeerManager(
                paths=paths_a,
                local_only=False,
                live_monitor=mon_a,
                bind_host="127.0.0.1",
                enable_bonjour=False,
                now_ms_fn=lambda: now_ms,
            )
            ok, msg = lan_a.start(port=0)
            self.assertTrue(ok, msg)
            port_a = lan_a.listen_port()
            peer_mid = "mac-revoked-peer"
            try:
                # Pair mac-revoked-peer with Node A
                code_res = lan_a.generate_pairing_code()
                self.assertTrue(code_res["ok"])
                st_p, pair_resp = lan_a.handle_incoming_pair(
                    {
                        "code": code_res["code"],
                        "machine_id": peer_mid,
                        "machine_name": "Peer X",
                        "peer_port": 17399,
                    },
                    "127.0.0.1",
                )
                self.assertEqual(st_p, 200)
                secret_hex = pair_resp["secret_hex"]

                # Open persistent /peer/stream connection from mac-revoked-peer
                headers = lan_mod.build_signed_headers(
                    sender_id=peer_mid,
                    secret_hex=secret_hex,
                    method="GET",
                    path="/peer/stream",
                    body_bytes=b"",
                    now_ms=now_ms,
                )
                conn = http.client.HTTPConnection("127.0.0.1", port_a, timeout=3.0)
                try:
                    conn.request("GET", "/peer/stream", headers=headers)
                    resp = conn.getresponse()
                    self.assertEqual(resp.status, 200)

                    # Consume initial live_shard event
                    init_lines: list[str] = []
                    while True:
                        line = resp.readline().decode("utf-8", errors="ignore")
                        self.assertTrue(line, "expected initial SSE shard before EOF")
                        init_lines.append(line)
                        if line in ("\n", "\r\n"):
                            break
                    self.assertIn("event: live_shard", "".join(init_lines))

                    # Unpair mac-revoked-peer while its inbound stream is STILL open
                    unpair_res = lan_a.unpair(peer_mid)
                    self.assertTrue(unpair_res["ok"])

                    # Trigger a brand-new local shard change on Node A after unpair
                    mon_a.mark_done(
                        "mac-a:codex:post-unpair-secret-session",
                        updated_at=now_ms + 500,
                        broadcast_lan=False,
                    )

                    # The revoked stream MUST close without delivering the post-unpair shard
                    trailing = resp.read().decode("utf-8", errors="ignore")
                    self.assertNotIn("post-unpair-secret-session", trailing)
                finally:
                    conn.close()
            finally:
                lan_a.stop()

            # Persist a peer in peers.json, then verify local_only & disabled LAN both block remote_open
            paths_a.peers_file.parent.mkdir(parents=True, exist_ok=True)
            paths_a.peers_file.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "peers": {
                            "mac-persisted-peer": {
                                "machine_id": "mac-persisted-peer",
                                "machine_name": "Persisted Mac",
                                "machine_type": "mac-studio",
                                "host": "127.0.0.1",
                                "port": 17398,
                                "secret_hex": "aa" * 32,
                                "paired_at": now_ms,
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )

            # 1) Disabled LAN (local_only=False, listener stopped) must reject remote_open with zero network I/O
            lan_disabled = lan_mod.LanPeerManager(
                paths=paths_a,
                local_only=False,
                bind_host="127.0.0.1",
                enable_bonjour=False,
            )
            with mock.patch.object(lan_disabled, "_send_signed_json_to_peer") as spy_disabled:
                ro_dis = lan_disabled.remote_open(
                    machine_id="mac-persisted-peer", uid="mac-persisted-peer:codex:s1"
                )
                self.assertFalse(ro_dis["ok"])
                self.assertEqual(ro_dis["error"], "lan_disabled")
                spy_disabled.assert_not_called()

            # 2) local_only=True must reject remote_open (both directly and over HTTP) & skip outbound unpair notify
            store_lo = storage_mod.SessionHubStore(paths=paths_a, local_only=True)
            mon_lo = live_mod.LiveMonitor(
                paths=paths_a,
                local_only=True,
                collector_paths=cp_a,
                now_ms_fn=lambda: now_ms,
                ps_provider=lambda: [],
                cwd_resolver=lambda pids: {},
            )
            lan_lo = lan_mod.LanPeerManager(
                paths=paths_a,
                local_only=True,
                live_monitor=mon_lo,
                store=store_lo,
                bind_host="127.0.0.1",
                enable_bonjour=False,
            )
            srv_lo = server_mod.create_http_server(
                store=store_lo,
                host="127.0.0.1",
                port=0,
                live_monitor=mon_lo,
                lan_peer_manager=lan_lo,
            )
            port_lo = srv_lo.server_address[1]
            t_lo = threading.Thread(target=srv_lo.serve_forever, daemon=True)
            t_lo.start()
            try:
                with mock.patch.object(lan_lo, "_send_signed_json_to_peer") as spy_lo:
                    st_lo, body_lo = _post_json(
                        f"http://127.0.0.1:{port_lo}/api/lan/remote-open",
                        {
                            "machine_id": "mac-persisted-peer",
                            "uid": "mac-persisted-peer:codex:s1",
                        },
                    )
                    self.assertEqual(st_lo, 403)
                    self.assertFalse(body_lo["ok"])
                    self.assertEqual(body_lo["error"], "local_only")

                    unp_lo = lan_lo.unpair("mac-persisted-peer")
                    self.assertTrue(unp_lo["ok"])
                    spy_lo.assert_not_called()
            finally:
                srv_lo.request_shutdown(delay_sec=0.0)
                t_lo.join(timeout=5)
                srv_lo.server_close()
                store_lo.close()


if __name__ == "__main__":
    unittest.main()
