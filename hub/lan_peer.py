from __future__ import annotations

import hashlib
import hmac
import http.client
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import subprocess
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from .config import (
    DEFAULT_LAN_PEER_PORT,
    HubPaths,
    get_default_paths,
    get_machine_info,
    get_preferences,
    normalize_machine_type,
    parse_port,
    update_preferences,
)
from .launcher import open_tool_app_locally, open_verified_session_locally

logger = logging.getLogger("vibe_session_hub.lan_peer")

BONJOUR_SERVICE_TYPE = "_vibehub-peer._tcp"
PAIRING_CODE_TTL_SEC = 180
PAIRING_MAX_ATTEMPTS = 5
HMAC_TIME_SKEW_MS = 60_000
NONCE_TTL_SEC = 120.0
MAX_NONCE_CACHE = 4096

_SAFE_HOST_RE = re.compile(r"^[A-Za-z0-9._-]{1,253}$")
_SAFE_CODE_RE = re.compile(r"^\d{6}$")


def _is_local_only_enforced(local_only_flag: bool) -> bool:
    if local_only_flag:
        return True
    return os.environ.get("VIBE_HUB_LOCAL_ONLY", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )


def _normalize_ip(raw_ip: str) -> str:
    ip = str(raw_ip or "").strip()
    if ip.startswith("::ffff:"):
        ip = ip[len("::ffff:") :]
    return ip


def parse_peer_host_port(
    raw_host: str, raw_port: Any = None, default_port: int = DEFAULT_LAN_PEER_PORT
) -> tuple[str, int] | None:
    """Parse and validate a LAN peer host + port (accepts '192.168.1.5', '192.168.1.5:17385', '[::1]:17385')."""
    text = str(raw_host or "").strip()
    if not text:
        return None
    if text.startswith(("http://", "https://")):
        parsed = urlparse(text)
        if parsed.username is not None or parsed.password is not None:
            return None
        if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
            return None
        host = str(parsed.hostname or "").strip()
        port_candidate = parsed.port if parsed.port is not None else raw_port
    elif text.startswith("["):
        # Bracketed IPv6 literal, optionally with :port
        end = text.find("]")
        if end == -1:
            return None
        host = text[1:end].strip()
        rem = text[end + 1 :].strip()
        if rem.startswith(":"):
            port_candidate = rem[1:]
        elif not rem:
            port_candidate = raw_port
        else:
            return None
    elif text.count(":") == 1 and not text.startswith(":"):
        h_part, p_part = text.split(":", 1)
        host = h_part.strip()
        port_candidate = p_part.strip() or raw_port
    else:
        host = text
        port_candidate = raw_port

    if not host or host.startswith("-"):
        return None

    # Validate host is either a valid IP literal or a clean hostname
    is_valid_host = False
    try:
        ipaddress.ip_address(host)
        is_valid_host = True
    except ValueError:
        if _SAFE_HOST_RE.match(host) and ".." not in host:
            is_valid_host = True
    if not is_valid_host:
        return None

    port = (
        parse_port(port_candidate, default=0)
        if port_candidate not in (None, "")
        else default_port
    )
    if port <= 0:
        return None
    return host, port


def detect_local_lan_addresses() -> list[str]:
    """Best-effort detection of routable local LAN IPv4 addresses + mDNS hostname (zero packets sent)."""
    addrs: list[str] = []
    seen: set[str] = set()

    def _add(val: str) -> None:
        v = str(val or "").strip()
        if v and v not in seen and v != "127.0.0.1" and v != "0.0.0.0":
            seen.add(v)
            addrs.append(v)

    # Primary outbound interface IP via non-sending UDP connect
    for probe_target in (("10.255.255.255", 1), ("192.0.2.1", 80)):
        sock: socket.socket | None = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.settimeout(0.2)
            sock.connect(probe_target)
            _add(sock.getsockname()[0])
            break
        except OSError:
            continue
        finally:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass

    # Local mDNS hostname fallback
    try:
        hn = socket.gethostname().strip()
        if hn:
            for fam, _st, _pr, _cn, sa in socket.getaddrinfo(hn, None, socket.AF_INET):
                if fam == socket.AF_INET and sa:
                    _add(sa[0])
            if not hn.endswith(".local"):
                _add(f"{hn}.local")
            else:
                _add(hn)
    except OSError:
        pass

    return addrs


def compute_peer_signature(
    secret_hex: str,
    *,
    method: str,
    path: str,
    ts_str: str,
    nonce: str,
    body_bytes: bytes,
) -> str:
    body_sha = hashlib.sha256(body_bytes).hexdigest()
    canonical = f"{method.upper()}\n{path}\n{ts_str}\n{nonce}\n{body_sha}".encode("utf-8")
    key = bytes.fromhex(secret_hex)
    return hmac.new(key, canonical, hashlib.sha256).hexdigest()


def build_signed_headers(
    *,
    sender_id: str,
    secret_hex: str,
    method: str,
    path: str,
    body_bytes: bytes = b"",
    now_ms: int | None = None,
) -> dict[str, str]:
    ts_str = str(int(now_ms if now_ms is not None else time.time() * 1000))
    nonce = secrets.token_hex(12)
    sig = compute_peer_signature(
        secret_hex,
        method=method,
        path=path,
        ts_str=ts_str,
        nonce=nonce,
        body_bytes=body_bytes,
    )
    return {
        "X-Vibe-Peer-Id": sender_id,
        "X-Vibe-Peer-Ts": ts_str,
        "X-Vibe-Peer-Nonce": nonce,
        "X-Vibe-Peer-Sig": sig,
    }


def _write_peers_atomic_0600(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.tmp.{os.getpid()}.{threading.get_ident()}"
    data = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    fd = -1
    try:
        fd = os.open(str(tmp), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        os.chmod(str(tmp), 0o600)
        with os.fdopen(fd, "wb") as f:
            fd = -1
            f.write(data)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.replace(tmp, path)
        try:
            os.chmod(str(path), 0o600)
        except OSError:
            pass
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _parse_dns_sd_txt(txt_segment: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for token in txt_segment.strip().split():
        if "=" in token:
            k, v = token.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def discover_bonjour_peers(
    *,
    local_machine_id: str = "",
    timeout_sec: float = 1.6,
) -> list[dict[str, Any]]:
    """On-demand LAN peer discovery using macOS native `/usr/bin/dns-sd` (zero dependencies)."""
    dns_sd = "/usr/bin/dns-sd"
    if not os.path.isfile(dns_sd):
        return []

    instances: list[str] = []
    seen_instances: set[str] = set()
    proc: subprocess.Popen[str] | None = None
    try:
        proc = subprocess.Popen(
            [dns_sd, "-B", BONJOUR_SERVICE_TYPE, "local"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        assert proc.stdout is not None

        def _reader() -> None:
            try:
                for line in proc.stdout:  # type: ignore[union-attr]
                    if " Add " not in line or BONJOUR_SERVICE_TYPE not in line:
                        continue
                    parts = line.split(BONJOUR_SERVICE_TYPE, 1)
                    if len(parts) < 2:
                        continue
                    inst = parts[1].strip()
                    if inst and inst not in seen_instances:
                        seen_instances.add(inst)
                        instances.append(inst)
            except Exception:
                pass

        t = threading.Thread(target=_reader, daemon=True)
        t.start()
        t.join(timeout=max(0.5, min(timeout_sec, 4.0)))
    except Exception as exc:
        logger.debug("dns-sd browse skipped: %s", exc)
    finally:
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=0.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    discovered: list[dict[str, Any]] = []
    seen_mids: set[str] = set()
    for inst in instances[:12]:
        lproc: subprocess.Popen[str] | None = None
        resolved_host = ""
        resolved_port = 0
        txt_map: dict[str, str] = {}
        try:
            lproc = subprocess.Popen(
                [dns_sd, "-L", inst, BONJOUR_SERVICE_TYPE, "local"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
            )
            assert lproc.stdout is not None
            got_line = threading.Event()

            def _lookup_reader() -> None:
                nonlocal resolved_host, resolved_port, txt_map
                try:
                    for line in lproc.stdout:  # type: ignore[union-attr]
                        m = re.search(r"can be reached at\s+([^\s:]+):(\d+)", line)
                        if m:
                            resolved_host = m.group(1).rstrip(".")
                            resolved_port = int(m.group(2))
                            continue
                        if resolved_host and ("mid=" in line or "ver=" in line):
                            txt_map = _parse_dns_sd_txt(line)
                            got_line.set()
                            break
                except Exception:
                    pass

            lt = threading.Thread(target=_lookup_reader, daemon=True)
            lt.start()
            got_line.wait(timeout=1.0)
        except Exception:
            continue
        finally:
            if lproc is not None:
                try:
                    lproc.terminate()
                    lproc.wait(timeout=0.4)
                except Exception:
                    try:
                        lproc.kill()
                    except Exception:
                        pass

        if not resolved_host or resolved_port <= 0:
            continue
        mid = txt_map.get("mid", "").strip()
        if mid and mid == local_machine_id:
            continue
        if mid and mid in seen_mids:
            continue
        if mid:
            seen_mids.add(mid)

        ip_host = resolved_host
        try:
            infos = socket.getaddrinfo(resolved_host, resolved_port, socket.AF_INET)
            for _fam, _st, _pr, _cn, sa in infos:
                if sa and sa[0] and not str(sa[0]).startswith("127."):
                    ip_host = str(sa[0])
                    break
        except OSError:
            pass

        discovered.append(
            {
                "machine_id": mid,
                "machine_name": inst,
                "machine_type": normalize_machine_type(
                    txt_map.get("mtype", ""), machine_name=inst, machine_id=mid
                ),
                "host": ip_host,
                "hostname": resolved_host,
                "port": resolved_port,
            }
        )
    return discovered


class _LanPeerHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 32

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_class: type[BaseHTTPRequestHandler],
        manager: LanPeerManager,
    ) -> None:
        self.manager = manager
        super().__init__(server_address, handler_class)


class _LanPeerRequestHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return

    def _manager(self) -> LanPeerManager:
        return self.server.manager  # type: ignore[attr-defined]

    def _send_json(self, payload: Any, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_raw_body(self, max_bytes: int = 128_000) -> bytes | None:
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            return None
        if length < 0 or length > max_bytes:
            return None
        if length == 0:
            return b""
        return self.rfile.read(length)

    def _authenticate(self, method: str, path: str, body_bytes: bytes) -> dict[str, Any] | None:
        peer_id = str(self.headers.get("X-Vibe-Peer-Id") or "").strip()
        ts_str = str(self.headers.get("X-Vibe-Peer-Ts") or "").strip()
        nonce = str(self.headers.get("X-Vibe-Peer-Nonce") or "").strip()
        sig = str(self.headers.get("X-Vibe-Peer-Sig") or "").strip()
        return self._manager().verify_signed_request(
            peer_id=peer_id,
            ts_str=ts_str,
            nonce=nonce,
            sig=sig,
            method=method,
            path=path,
            body_bytes=body_bytes,
        )

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        if path not in ("/peer/live", "/peer/stream"):
            self._send_json({"ok": False, "error": "Not Found"}, status=404)
            return

        peer = self._authenticate("GET", path, b"")
        if peer is None:
            self._send_json({"ok": False, "error": "Unauthorized"}, status=401)
            return

        if path == "/peer/live":
            shard = self._manager().build_local_peer_shard()
            self._send_json(shard)
            return

        if path == "/peer/stream":
            self._handle_peer_stream(peer)
            return

    def _handle_peer_stream(self, peer: dict[str, Any]) -> None:
        mgr = self._manager()
        peer_mid = str(peer.get("machine_id") or "")
        peer_secret = str(peer.get("secret_hex") or "")
        stream_stop = threading.Event()
        if not mgr.register_inbound_stream(
            peer_mid, peer_secret, stream_stop, self.connection
        ):
            self._send_json({"ok": False, "error": "Unauthorized"}, status=401)
            return

        self.close_connection = True
        stop_event = mgr._stop_event

        def _is_still_allowed() -> bool:
            return (
                not stop_event.is_set()
                and not stream_stop.is_set()
                and mgr.is_peer_authorized(peer_mid, peer_secret)
            )

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

        def _push(shard: dict[str, Any]) -> None:
            rev = int(shard.get("revision") or 0)
            payload = json.dumps(shard, ensure_ascii=False)
            chunk = f"event: live_shard\nid: {rev}\ndata: {payload}\n\n".encode("utf-8")
            self.wfile.write(chunk)
            self.wfile.flush()

        try:
            if not _is_still_allowed():
                return
            initial = mgr.build_local_peer_shard()
            if not _is_still_allowed():
                return
            last_rev = int(initial.get("revision") or 0)
            _push(initial)

            while _is_still_allowed():
                nxt = mgr.wait_local_shard_update(
                    last_rev, timeout_sec=12.0, stream_stop=stream_stop
                )
                if not _is_still_allowed():
                    break
                if nxt is not None:
                    last_rev = int(nxt.get("revision") or last_rev)
                    _push(nxt)
                else:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return
        finally:
            mgr.unregister_inbound_stream(peer_mid, stream_stop, self.connection)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        raw_body = self._read_raw_body()
        if raw_body is None:
            self._send_json({"ok": False, "error": "Payload too large"}, status=413)
            return

        if path == "/peer/pair":
            try:
                body = json.loads(raw_body.decode("utf-8")) if raw_body else {}
            except Exception:
                self._send_json({"ok": False, "error": "Invalid JSON"}, status=400)
                return
            client_ip = _normalize_ip(self.client_address[0] if self.client_address else "")
            status_code, resp = self._manager().handle_incoming_pair(body, client_ip)
            self._send_json(resp, status=status_code)
            return

        if path not in ("/peer/open", "/peer/ack", "/peer/unpair"):
            self._send_json({"ok": False, "error": "Not Found"}, status=404)
            return

        peer = self._authenticate("POST", path, raw_body)
        if peer is None:
            self._send_json({"ok": False, "error": "Unauthorized"}, status=401)
            return

        try:
            body = json.loads(raw_body.decode("utf-8")) if raw_body else {}
            if not isinstance(body, dict):
                raise ValueError("JSON object required")
        except Exception:
            self._send_json({"ok": False, "error": "Invalid JSON"}, status=400)
            return

        if path == "/peer/open":
            status_code, resp = self._manager().handle_incoming_open(body)
            self._send_json(resp, status=status_code)
            return

        if path == "/peer/ack":
            status_code, resp = self._manager().handle_incoming_ack(body)
            self._send_json(resp, status=status_code)
            return

        if path == "/peer/unpair":
            self._manager().handle_incoming_unpair(str(peer["machine_id"]))
            self._send_json({"ok": True})
            return


class LanPeerManager:
    """Opt-in authenticated LAN peer-to-peer sync & remote jump controller.

    Security boundaries:
    - Completely separate listener from the loopback-only local UI/search HTTP server.
    - Strictly disabled when `local_only=True` or `VIBE_HUB_LOCAL_ONLY=1`.
    - All state/action endpoints require HMAC-SHA256 + timestamp + anti-replay nonce.
    - Never exposes historical transcripts or arbitrary command execution.
    """

    def __init__(
        self,
        *,
        paths: HubPaths | None = None,
        local_only: bool = False,
        live_monitor: Any = None,
        store: Any = None,
        bind_host: str = "0.0.0.0",
        enable_bonjour: bool = True,
        now_ms_fn: Callable[[], int] | None = None,
    ) -> None:
        self.paths = paths or get_default_paths()
        self._local_only_flag = bool(local_only)
        self._live_monitor = live_monitor
        self._store = store
        self._bind_host = str(bind_host or "0.0.0.0")
        self._enable_bonjour = bool(enable_bonjour)
        self._now_ms_fn = now_ms_fn or (lambda: int(time.time() * 1000))

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._server: _LanPeerHTTPServer | None = None
        self._server_thread: threading.Thread | None = None
        self._bonjour_proc: subprocess.Popen[Any] | None = None
        self._listen_port = 0
        self._last_bind_error = ""

        # Active 6-digit single-use pairing code
        self._pairing_code: str = ""
        self._pairing_expires_at: int = 0
        self._pairing_attempts: int = 0

        # Anti-replay nonce cache: (peer_id, nonce) -> monotonic_sec
        self._seen_nonces: dict[tuple[str, str], float] = {}

        # Paired peers loaded from peers.json (0600)
        self._peers: dict[str, dict[str, Any]] = {}

        # Runtime remote connection state & latest LAN shards
        self._remote_state: dict[str, dict[str, Any]] = {}
        self._workers: dict[str, tuple[threading.Event, threading.Thread, list[Any]]] = {}
        # Active inbound /peer/stream connections by peer_mid -> set of (stream_stop, sock)
        self._inbound_streams: dict[str, set[tuple[threading.Event, Any]]] = {}

        self._load_peers()

    @property
    def local_only(self) -> bool:
        return _is_local_only_enforced(self._local_only_flag)

    def _now_ms(self) -> int:
        return int(self._now_ms_fn())

    def _get_machine_info(self) -> dict[str, Any]:
        return get_machine_info(machine_file=self.paths.machine_file)

    def _get_preferences(self) -> dict[str, Any]:
        return get_preferences(preferences_file=self.paths.preferences_file)

    def attach_runtime(self, *, live_monitor: Any = None, store: Any = None) -> None:
        if live_monitor is not None:
            self._live_monitor = live_monitor
        if store is not None:
            self._store = store

    def _load_peers(self) -> None:
        pf = self.paths.peers_file
        if not pf.is_file():
            return
        try:
            raw = json.loads(pf.read_text(encoding="utf-8"))
            peers_raw = raw.get("peers") if isinstance(raw, dict) else None
            if not isinstance(peers_raw, dict):
                return
            loaded: dict[str, dict[str, Any]] = {}
            for mid, info in peers_raw.items():
                if not isinstance(info, dict):
                    continue
                secret = str(info.get("secret_hex") or "").strip()
                host = str(info.get("host") or "").strip()
                port = parse_port(info.get("port"), default=0)
                if not mid or not secret or not host or port <= 0:
                    continue
                try:
                    bytes.fromhex(secret)
                except ValueError:
                    continue
                loaded[str(mid)] = {
                    "machine_id": str(mid),
                    "machine_name": str(info.get("machine_name") or mid),
                    "machine_type": normalize_machine_type(
                        str(info.get("machine_type") or ""),
                        machine_model=str(info.get("machine_model") or ""),
                        machine_name=str(info.get("machine_name") or mid),
                        machine_id=str(mid),
                    ),
                    "machine_model": str(info.get("machine_model") or ""),
                    "host": host,
                    "port": port,
                    "secret_hex": secret,
                    "paired_at": int(info.get("paired_at") or 0),
                }
            self._peers = loaded
        except Exception as exc:
            logger.debug("Failed to load peers.json: %s", exc)

    def _save_peers(self) -> None:
        _write_peers_atomic_0600(
            self.paths.peers_file,
            {"version": 1, "peers": self._peers},
        )

    def is_running(self) -> bool:
        with self._lock:
            return self._server is not None and not self._stop_event.is_set()

    def listen_port(self) -> int:
        with self._lock:
            return self._listen_port

    def start_if_enabled(self) -> bool:
        if self.local_only:
            return False
        prefs = self._get_preferences()
        if not prefs.get("lan_peer_enabled"):
            return False
        port = int(prefs.get("lan_peer_port") or DEFAULT_LAN_PEER_PORT)
        ok, _ = self.start(port=port)
        return ok

    def start(self, *, port: int | None = None) -> tuple[bool, str]:
        if self.local_only:
            return False, "当前处于仅本地模式（VIBE_HUB_LOCAL_ONLY=1），局域网双机直连已禁用"

        with self._lock:
            if self._server is not None:
                return True, "ok"
            prefs = self._get_preferences()
            target_port = (
                int(port)
                if port is not None
                else int(prefs.get("lan_peer_port") or DEFAULT_LAN_PEER_PORT)
            )
            self._stop_event.clear()
            self._last_bind_error = ""
            try:
                srv = _LanPeerHTTPServer(
                    (self._bind_host, target_port),
                    _LanPeerRequestHandler,
                    manager=self,
                )
            except OSError as exc:
                self._last_bind_error = str(exc)
                logger.warning("Failed to bind LAN peer port %s: %s", target_port, exc)
                return False, f"无法监听局域网端口 {target_port}: {exc}"

            self._server = srv
            self._listen_port = int(srv.server_port)
            self._server_thread = threading.Thread(
                target=srv.serve_forever,
                kwargs={"poll_interval": 0.25},
                daemon=True,
                name="vibe-lan-peer-http",
            )
            self._server_thread.start()
            self._start_bonjour_advertiser()
            self._sync_peer_workers_locked()
            logger.info(
                "LAN Peer service listening on %s:%d",
                self._bind_host,
                self._listen_port,
            )
            return True, "ok"

    def stop(self) -> None:
        with self._lock:
            self._stop_event.set()
            self._stop_bonjour_advertiser_locked()
            self._stop_all_workers_locked()
            revoked_socks = self._revoke_inbound_streams_locked(None)
            srv = self._server
            thread = self._server_thread
            self._server = None
            self._server_thread = None
            self._listen_port = 0
            for rs in self._remote_state.values():
                rs["connected"] = False

        self._shutdown_revoked_sockets(revoked_socks)
        if srv is not None:
            try:
                srv.shutdown()
            except Exception:
                pass
            try:
                srv.server_close()
            except Exception:
                pass
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)

        self._notify_live_monitor()

    def set_config(
        self, *, enabled: bool | None = None, port: int | None = None
    ) -> dict[str, Any]:
        if enabled and self.local_only:
            return {
                "ok": False,
                "error": "当前处于仅本地模式（VIBE_HUB_LOCAL_ONLY=1），无法启用局域网双机直连",
                "status": self.get_status(),
            }

        prev = self._get_preferences()
        next_enabled = (
            bool(enabled) if enabled is not None else bool(prev.get("lan_peer_enabled"))
        )
        next_port = (
            parse_port(port, default=0)
            if port is not None
            else int(prev.get("lan_peer_port") or DEFAULT_LAN_PEER_PORT)
        )
        if next_port <= 0:
            return {
                "ok": False,
                "error": "端口号必须在 1 到 65535 之间",
                "status": self.get_status(),
            }

        update_preferences(
            lan_peer_enabled=next_enabled,
            lan_peer_port=next_port,
            preferences_file=self.paths.preferences_file,
        )

        if not next_enabled:
            self.stop()
            return {"ok": True, "status": self.get_status()}

        # Restart if port changed or not running
        if self.is_running() and self.listen_port() != next_port:
            self.stop()
        ok, msg = self.start(port=next_port)
        self._notify_live_monitor()
        return {
            "ok": ok,
            "error": "" if ok else msg,
            "status": self.get_status(),
        }

    def _start_bonjour_advertiser(self) -> None:
        if not self._enable_bonjour or self.local_only or self._listen_port <= 0:
            return
        dns_sd = "/usr/bin/dns-sd"
        if not os.path.isfile(dns_sd):
            return
        self._stop_bonjour_advertiser_locked()
        minfo = self._get_machine_info()
        name = str(minfo.get("machine_name") or "Vibe Session Hub")[:60]
        mid = str(minfo.get("machine_id") or "")
        mtype = str(minfo.get("machine_type") or "mac")
        try:
            self._bonjour_proc = subprocess.Popen(
                [
                    dns_sd,
                    "-R",
                    name,
                    BONJOUR_SERVICE_TYPE,
                    "local",
                    str(self._listen_port),
                    f"mid={mid}",
                    f"mtype={mtype}",
                    "ver=1",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception as exc:
            logger.debug("Bonjour registration skipped: %s", exc)
            self._bonjour_proc = None

    def _stop_bonjour_advertiser_locked(self) -> None:
        proc = self._bonjour_proc
        self._bonjour_proc = None
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=0.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def generate_pairing_code(self) -> dict[str, Any]:
        if self.local_only:
            return {
                "ok": False,
                "error": "仅本地模式下无法生成局域网配对码",
            }
        with self._lock:
            if not self.is_running():
                prefs = self._get_preferences()
                ok, msg = self.start(
                    port=int(prefs.get("lan_peer_port") or DEFAULT_LAN_PEER_PORT)
                )
                if not ok:
                    return {"ok": False, "error": msg}
                update_preferences(
                    lan_peer_enabled=True,
                    preferences_file=self.paths.preferences_file,
                )
            code = f"{secrets.randbelow(1_000_000):06d}"
            expires_at = self._now_ms() + PAIRING_CODE_TTL_SEC * 1000
            self._pairing_code = code
            self._pairing_expires_at = expires_at
            self._pairing_attempts = 0
            port = self._listen_port
        return {
            "ok": True,
            "code": code,
            "expires_at": expires_at,
            "ttl_sec": PAIRING_CODE_TTL_SEC,
            "port": port,
            "local_addresses": detect_local_lan_addresses(),
        }

    def verify_signed_request(
        self,
        *,
        peer_id: str,
        ts_str: str,
        nonce: str,
        sig: str,
        method: str,
        path: str,
        body_bytes: bytes,
    ) -> dict[str, Any] | None:
        if not peer_id or not ts_str or not nonce or not sig:
            return None
        try:
            ts_ms = int(ts_str)
        except ValueError:
            return None
        if abs(self._now_ms() - ts_ms) > HMAC_TIME_SKEW_MS:
            return None

        with self._lock:
            peer = self._peers.get(peer_id)
            if peer is None:
                return None
            secret_hex = str(peer["secret_hex"])

            now_mono = time.monotonic()
            if len(self._seen_nonces) > MAX_NONCE_CACHE:
                cutoff = now_mono - NONCE_TTL_SEC
                self._seen_nonces = {
                    k: v for k, v in self._seen_nonces.items() if v >= cutoff
                }
            nonce_key = (peer_id, nonce)
            prev_seen = self._seen_nonces.get(nonce_key)
            if prev_seen is not None and (now_mono - prev_seen) < NONCE_TTL_SEC:
                return None

            expected = compute_peer_signature(
                secret_hex,
                method=method,
                path=path,
                ts_str=ts_str,
                nonce=nonce,
                body_bytes=body_bytes,
            )
            if not hmac.compare_digest(expected, sig):
                return None

            self._seen_nonces[nonce_key] = now_mono
            return dict(peer)

    def handle_incoming_pair(
        self, body: dict[str, Any], client_ip: str
    ) -> tuple[int, dict[str, Any]]:
        if not isinstance(body, dict):
            return 400, {"ok": False, "error": "无效的配对请求"}
        code = str(body.get("code") or "").strip()
        remote_mid = str(body.get("machine_id") or "").strip()
        remote_name = str(body.get("machine_name") or remote_mid).strip()[:80]
        remote_type = str(body.get("machine_type") or "").strip()
        remote_model = str(body.get("machine_model") or "").strip()[:100]
        remote_port = parse_port(body.get("peer_port"), default=0)

        if not _SAFE_CODE_RE.match(code):
            return 400, {"ok": False, "error": "配对码格式无效，请输入 6 位数字"}
        if not remote_mid or remote_port <= 0:
            return 400, {"ok": False, "error": "缺少对方设备标识或端口"}

        local_info = self._get_machine_info()
        local_mid = str(local_info["machine_id"])
        if remote_mid == local_mid:
            return 400, {"ok": False, "error": "不能与本机自己配对"}

        with self._lock:
            now_ms = self._now_ms()
            if not self._pairing_code or now_ms > self._pairing_expires_at:
                self._pairing_code = ""
                return 403, {"ok": False, "error": "配对码未生成或已过期，请重新生成"}

            if not hmac.compare_digest(self._pairing_code, code):
                self._pairing_attempts += 1
                if self._pairing_attempts >= PAIRING_MAX_ATTEMPTS:
                    self._pairing_code = ""
                    self._pairing_expires_at = 0
                    return 403, {
                        "ok": False,
                        "error": "配对码错误次数过多，已自动作废，请重新生成",
                    }
                return 403, {"ok": False, "error": "配对码不正确"}

            # Single-use: invalidate immediately on match
            self._pairing_code = ""
            self._pairing_expires_at = 0
            self._pairing_attempts = 0

            secret_hex = secrets.token_hex(32)
            peer_host = client_ip or str(body.get("advertised_host") or "").strip()
            parsed_hp = parse_peer_host_port(peer_host, remote_port)
            if parsed_hp is None:
                return 400, {"ok": False, "error": "无法识别对方局域网地址"}

            self._peers[remote_mid] = {
                "machine_id": remote_mid,
                "machine_name": remote_name,
                "machine_type": normalize_machine_type(
                    remote_type,
                    machine_model=remote_model,
                    machine_name=remote_name,
                    machine_id=remote_mid,
                ),
                "machine_model": remote_model,
                "host": parsed_hp[0],
                "port": parsed_hp[1],
                "secret_hex": secret_hex,
                "paired_at": now_ms,
            }
            revoked_socks = self._revoke_inbound_streams_locked(remote_mid)
            self._save_peers()
            self._sync_peer_workers_locked()
            my_port = self._listen_port

        self._shutdown_revoked_sockets(revoked_socks)
        self._notify_live_monitor()
        return 200, {
            "ok": True,
            "machine_id": local_mid,
            "machine_name": str(local_info["machine_name"]),
            "machine_type": str(local_info.get("machine_type") or "mac"),
            "machine_model": str(local_info.get("machine_model") or ""),
            "peer_port": my_port,
            "secret_hex": secret_hex,
        }

    def pair_with(
        self, *, host: str, port: Any = None, code: str
    ) -> dict[str, Any]:
        if self.local_only:
            return {
                "ok": False,
                "error": "仅本地模式下无法配对局域网设备",
            }
        cleaned_code = re.sub(r"\s+", "", str(code or ""))
        if not _SAFE_CODE_RE.match(cleaned_code):
            return {"ok": False, "error": "请输入 6 位数字配对码"}

        hp = parse_peer_host_port(host, port)
        if hp is None:
            return {"ok": False, "error": "无效的局域网地址或端口（示例：192.168.1.42:17385）"}
        target_host, target_port = hp

        # Ensure our own LAN peer listener is running so the remote Mac can connect back
        with self._lock:
            if not self.is_running():
                prefs = self._get_preferences()
                ok, msg = self.start(
                    port=int(prefs.get("lan_peer_port") or DEFAULT_LAN_PEER_PORT)
                )
                if not ok:
                    return {"ok": False, "error": msg}
                update_preferences(
                    lan_peer_enabled=True,
                    preferences_file=self.paths.preferences_file,
                )
            my_port = self._listen_port

        local_info = self._get_machine_info()
        payload = {
            "code": cleaned_code,
            "machine_id": str(local_info["machine_id"]),
            "machine_name": str(local_info["machine_name"]),
            "machine_type": str(local_info.get("machine_type") or "mac"),
            "machine_model": str(local_info.get("machine_model") or ""),
            "peer_port": my_port,
        }
        raw_body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

        conn: http.client.HTTPConnection | None = None
        try:
            conn = http.client.HTTPConnection(target_host, target_port, timeout=6.0)
            conn.request(
                "POST",
                "/peer/pair",
                body=raw_body,
                headers={"Content-Type": "application/json"},
            )
            resp = conn.getresponse()
            resp_data = resp.read()
            parsed = json.loads(resp_data.decode("utf-8")) if resp_data else {}
            if resp.status != 200 or not parsed.get("ok"):
                return {
                    "ok": False,
                    "error": str(parsed.get("error") or f"配对失败 (HTTP {resp.status})"),
                }
        except Exception as exc:
            return {
                "ok": False,
                "error": f"无法连接到 {target_host}:{target_port}（请确认对方已开启双机直连且在同一网络）：{exc}",
            }
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

        remote_mid = str(parsed.get("machine_id") or "").strip()
        secret_hex = str(parsed.get("secret_hex") or "").strip()
        if not remote_mid or not secret_hex:
            return {"ok": False, "error": "对方返回的配对响应不完整"}
        if remote_mid == str(local_info["machine_id"]):
            return {"ok": False, "error": "不能与本机自己配对"}

        now_ms = self._now_ms()
        with self._lock:
            self._peers[remote_mid] = {
                "machine_id": remote_mid,
                "machine_name": str(parsed.get("machine_name") or remote_mid),
                "machine_type": normalize_machine_type(
                    str(parsed.get("machine_type") or ""),
                    machine_model=str(parsed.get("machine_model") or ""),
                    machine_name=str(parsed.get("machine_name") or remote_mid),
                    machine_id=remote_mid,
                ),
                "machine_model": str(parsed.get("machine_model") or ""),
                "host": target_host,
                "port": parse_port(parsed.get("peer_port"), default=target_port),
                "secret_hex": secret_hex,
                "paired_at": now_ms,
            }
            revoked_socks = self._revoke_inbound_streams_locked(remote_mid)
            self._save_peers()
            self._sync_peer_workers_locked()

        self._shutdown_revoked_sockets(revoked_socks)
        self._notify_live_monitor()
        return {
            "ok": True,
            "peer": self._public_peer_info(remote_mid),
            "status": self.get_status(),
        }

    def is_peer_authorized(self, peer_mid: str, secret_hex: str) -> bool:
        if self.local_only or self._stop_event.is_set() or not peer_mid or not secret_hex:
            return False
        with self._lock:
            peer = self._peers.get(peer_mid)
            if peer is None:
                return False
            return hmac.compare_digest(str(peer.get("secret_hex") or ""), secret_hex)

    def register_inbound_stream(
        self,
        peer_mid: str,
        secret_hex: str,
        stream_stop: threading.Event,
        sock: Any,
    ) -> bool:
        with self._lock:
            peer = self._peers.get(peer_mid)
            if (
                self.local_only
                or self._stop_event.is_set()
                or peer is None
                or not hmac.compare_digest(str(peer.get("secret_hex") or ""), secret_hex)
            ):
                stream_stop.set()
                return False
            self._inbound_streams.setdefault(peer_mid, set()).add((stream_stop, sock))
            return True

    def unregister_inbound_stream(
        self, peer_mid: str, stream_stop: threading.Event, sock: Any
    ) -> None:
        with self._lock:
            bucket = self._inbound_streams.get(peer_mid)
            if bucket is not None:
                bucket.discard((stream_stop, sock))
                if not bucket:
                    self._inbound_streams.pop(peer_mid, None)

    def _revoke_inbound_streams_locked(self, peer_mid: str | None) -> list[Any]:
        sockets: list[Any] = []
        if peer_mid is None:
            entries = list(self._inbound_streams.items())
            self._inbound_streams.clear()
        else:
            bucket = self._inbound_streams.pop(peer_mid, None)
            entries = [(peer_mid, bucket)] if bucket else []
        for _mid, bucket in entries:
            for stream_stop, sock in list(bucket):
                stream_stop.set()
                if sock is not None:
                    sockets.append(sock)
        return sockets

    def _shutdown_revoked_sockets(self, sockets: list[Any]) -> None:
        if self._live_monitor is not None:
            try:
                self._live_monitor.wake_all_waiters()
            except Exception:
                pass
        for sock in sockets:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass

    def unpair(self, machine_id: str) -> dict[str, Any]:
        mid = str(machine_id or "").strip()
        if not mid:
            return {"ok": False, "error": "缺少设备 ID"}
        with self._lock:
            peer = self._peers.pop(mid, None)
            self._remote_state.pop(mid, None)
            self._stop_worker_locked(mid)
            revoked_socks = self._revoke_inbound_streams_locked(mid)
            if peer is not None:
                self._save_peers()

        self._shutdown_revoked_sockets(revoked_socks)
        if peer is not None and not self.local_only and self.is_running():
            # Best-effort notify remote peer so it cleans up its side too
            threading.Thread(
                target=self._send_signed_json_to_peer,
                args=(peer, "POST", "/peer/unpair", {}),
                daemon=True,
            ).start()

        self._notify_live_monitor()
        return {"ok": True, "status": self.get_status()}

    def handle_incoming_unpair(self, peer_mid: str) -> None:
        with self._lock:
            revoked_socks = self._revoke_inbound_streams_locked(peer_mid)
            if peer_mid in self._peers:
                self._peers.pop(peer_mid, None)
                self._remote_state.pop(peer_mid, None)
                self._stop_worker_locked(peer_mid)
                self._save_peers()
        self._shutdown_revoked_sockets(revoked_socks)
        self._notify_live_monitor()

    def build_local_peer_shard(self) -> dict[str, Any]:
        """Build lightweight live shard for THIS machine (never includes historical full text)."""
        if self._live_monitor is not None:
            return self._live_monitor.get_local_peer_shard()
        minfo = self._get_machine_info()
        return {
            "schema_version": 1,
            "revision": 0,
            "machine_id": str(minfo["machine_id"]),
            "machine_name": str(minfo["machine_name"]),
            "machine_type": str(minfo.get("machine_type") or "mac"),
            "machine_model": str(minfo.get("machine_model") or ""),
            "updated_at": self._now_ms(),
            "favorite_tools": [],
            "sessions": [],
            "done_marks": {},
            "read_acks": {},
        }

    def wait_local_shard_update(
        self,
        last_revision: int,
        *,
        timeout_sec: float = 12.0,
        stream_stop: threading.Event | None = None,
    ) -> dict[str, Any] | None:
        if self._live_monitor is None:
            deadline = time.monotonic() + max(0.1, float(timeout_sec))
            while not self._stop_event.is_set() and not (
                stream_stop is not None and stream_stop.is_set()
            ):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._stop_event.wait(min(remaining, 0.2))
            return None
        return self._live_monitor.wait_for_local_revision(
            last_revision,
            timeout_sec=timeout_sec,
            stop_event=self._stop_event,
            extra_stop_event=stream_stop,
        )

    def handle_incoming_open(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        action = str(body.get("action") or "open_session").strip()
        if action == "open_tool":
            tool = str(body.get("tool") or "").strip()
            res = open_tool_app_locally(tool)
            status = 400 if res.get("action") == "blocked" else 200
            return status, res

        uid = str(body.get("uid") or "").strip()
        if not uid:
            return 400, {"ok": False, "message": "缺少会话标识"}

        local_mid = str(self._get_machine_info()["machine_id"])
        session: dict[str, Any] | None = None
        if self._store is not None:
            session = self._store.get_session_by_uid(uid)
        if session is None and self._live_monitor is not None:
            session = self._live_monitor.get_session_by_uid(uid)
        if session is None:
            return 404, {"ok": False, "message": "目标电脑未找到该已验证会话"}
        if str(session.get("machine_id") or "") not in ("", local_mid):
            return 403, {"ok": False, "message": "拒绝打开非本机会话"}

        res = open_verified_session_locally(session, defer_native_ui=False)
        if res.get("ok") and self._live_monitor is not None:
            try:
                self._live_monitor.ack_read(
                    uid,
                    updated_at=int(session.get("updated_at") or 0),
                    broadcast_lan=False,
                )
            except Exception:
                pass
        return 200, res

    def handle_incoming_ack(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        uid = str(body.get("uid") or "").strip()
        kind = str(body.get("kind") or "").strip()
        updated_at = int(body.get("updated_at") or 0)
        if not uid or kind not in ("done", "undo_done", "read"):
            return 400, {"ok": False, "error": "Invalid ack payload"}
        if self._live_monitor is not None:
            if kind == "done":
                self._live_monitor.mark_done(
                    uid, updated_at=updated_at, undo=False, broadcast_lan=False
                )
            elif kind == "undo_done":
                self._live_monitor.mark_done(
                    uid, updated_at=updated_at, undo=True, broadcast_lan=False
                )
            elif kind == "read":
                self._live_monitor.ack_read(
                    uid, updated_at=updated_at, broadcast_lan=False
                )
        return 200, {"ok": True}

    def _send_signed_json_to_peer(
        self,
        peer: dict[str, Any],
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        timeout_sec: float = 5.0,
    ) -> tuple[int, dict[str, Any]]:
        local_mid = str(self._get_machine_info()["machine_id"])
        body_bytes = (
            json.dumps(payload, ensure_ascii=False).encode("utf-8")
            if payload is not None
            else b""
        )
        headers = build_signed_headers(
            sender_id=local_mid,
            secret_hex=str(peer["secret_hex"]),
            method=method,
            path=path,
            body_bytes=body_bytes,
            now_ms=self._now_ms(),
        )
        if payload is not None:
            headers["Content-Type"] = "application/json"

        conn: http.client.HTTPConnection | None = None
        try:
            conn = http.client.HTTPConnection(
                str(peer["host"]), int(peer["port"]), timeout=timeout_sec
            )
            conn.request(method, path, body=body_bytes or None, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            data = json.loads(raw.decode("utf-8")) if raw else {}
            return resp.status, data if isinstance(data, dict) else {"ok": False}
        except Exception as exc:
            return 0, {"ok": False, "message": f"无法连接目标电脑：{exc}"}
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def remote_open(
        self,
        *,
        machine_id: str,
        uid: str = "",
        tool: str = "",
        action: str = "open_session",
    ) -> dict[str, Any]:
        if self.local_only:
            return {
                "ok": False,
                "error": "local_only",
                "message": "当前处于仅本地模式（VIBE_HUB_LOCAL_ONLY=1），已禁止发起局域网远程打开请求",
            }
        if not self.is_running():
            return {
                "ok": False,
                "error": "lan_disabled",
                "message": "局域网双机直连未开启，请在「设置 → 双机直连」中启用后再试",
            }
        mid = str(machine_id or "").strip()
        with self._lock:
            peer = dict(self._peers[mid]) if mid in self._peers else None
        if peer is None:
            return {
                "ok": False,
                "message": "该设备尚未配对局域网直连，请先在「设置 → 双机直连」中配对",
            }
        payload = (
            {"action": "open_tool", "tool": tool}
            if action == "open_tool"
            else {"action": "open_session", "uid": uid}
        )
        status, data = self._send_signed_json_to_peer(
            peer, "POST", "/peer/open", payload, timeout_sec=12.0
        )
        if status == 0:
            return {
                "ok": False,
                "message": f"无法直连「{peer['machine_name']}」，请确认对方在线（可改用「复制跨机链接」）",
            }
        if status == 200 and data.get("ok"):
            if action == "open_session" and uid and self._live_monitor is not None:
                try:
                    self._live_monitor.ack_read(uid, broadcast_lan=False)
                except Exception:
                    pass
            return {
                "ok": True,
                "message": f"已在「{peer['machine_name']}」上直接打开！",
                "remote_result": data,
            }
        return {
            "ok": False,
            "message": str(
                data.get("message") or data.get("error") or f"远端打开失败 (HTTP {status})"
            ),
        }

    def broadcast_ack(self, uid: str, kind: str, updated_at: int = 0) -> None:
        if self.local_only or not self.is_running():
            return
        with self._lock:
            peers = [dict(p) for p in self._peers.values()]
        if not peers:
            return
        payload = {"uid": uid, "kind": kind, "updated_at": int(updated_at or 0)}
        for peer in peers:
            threading.Thread(
                target=self._send_signed_json_to_peer,
                args=(peer, "POST", "/peer/ack", payload, 3.0),
                daemon=True,
            ).start()

    def _notify_live_monitor(self) -> None:
        if self._live_monitor is not None:
            try:
                self._live_monitor.refresh(sync_icloud=False)
            except Exception as exc:
                logger.debug("LiveMonitor refresh from LanPeerManager skipped: %s", exc)

    def _sync_peer_workers_locked(self) -> None:
        if self.local_only or self._server is None:
            return
        active_mids = set(self._peers.keys())
        for stale_mid in list(self._workers.keys()):
            if stale_mid not in active_mids:
                self._stop_worker_locked(stale_mid)
        for mid in active_mids:
            if mid not in self._workers:
                w_stop = threading.Event()
                sock_holder: list[Any] = []
                t = threading.Thread(
                    target=self._peer_stream_worker,
                    args=(mid, w_stop, sock_holder),
                    daemon=True,
                    name=f"vibe-lan-peer-{mid[:12]}",
                )
                self._workers[mid] = (w_stop, t, sock_holder)
                t.start()

    def _stop_worker_locked(self, mid: str) -> None:
        entry = self._workers.pop(mid, None)
        if entry is None:
            return
        w_stop, _t, sock_holder = entry
        w_stop.set()
        for conn in list(sock_holder):
            try:
                if getattr(conn, "sock", None) is not None:
                    conn.sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                conn.close()
            except Exception:
                pass
        sock_holder.clear()

    def _stop_all_workers_locked(self) -> None:
        for mid in list(self._workers.keys()):
            self._stop_worker_locked(mid)

    def _peer_stream_worker(
        self, peer_mid: str, w_stop: threading.Event, sock_holder: list[Any]
    ) -> None:
        backoff = 1.5
        while not w_stop.is_set() and not self._stop_event.is_set():
            with self._lock:
                peer = dict(self._peers[peer_mid]) if peer_mid in self._peers else None
            if peer is None:
                return

            local_mid = str(self._get_machine_info()["machine_id"])
            headers = build_signed_headers(
                sender_id=local_mid,
                secret_hex=str(peer["secret_hex"]),
                method="GET",
                path="/peer/stream",
                body_bytes=b"",
                now_ms=self._now_ms(),
            )
            conn: http.client.HTTPConnection | None = None
            try:
                conn = http.client.HTTPConnection(
                    str(peer["host"]), int(peer["port"]), timeout=20.0
                )
                sock_holder.clear()
                sock_holder.append(conn)
                conn.request("GET", "/peer/stream", headers=headers)
                resp = conn.getresponse()
                if resp.status != 200:
                    raise RuntimeError(f"HTTP {resp.status}")

                backoff = 1.5
                with self._lock:
                    st = self._remote_state.setdefault(peer_mid, {})
                    st["connected"] = True
                    st["last_error"] = ""
                    st["last_seen_at"] = self._now_ms()
                    st["host"] = peer["host"]
                    st["port"] = peer["port"]
                self._notify_live_monitor()

                while not w_stop.is_set() and not self._stop_event.is_set():
                    raw_line = resp.fp.readline()
                    if not raw_line:
                        break
                    line = raw_line.decode("utf-8", errors="ignore").strip()
                    if not line:
                        continue
                    if line.startswith(":"):
                        with self._lock:
                            if peer_mid in self._remote_state:
                                self._remote_state[peer_mid]["last_seen_at"] = (
                                    self._now_ms()
                                )
                        continue
                    if line.startswith("data:"):
                        payload_str = line[5:].strip()
                        try:
                            shard = json.loads(payload_str)
                        except Exception:
                            continue
                        if isinstance(shard, dict) and shard.get("machine_id"):
                            with self._lock:
                                st = self._remote_state.setdefault(peer_mid, {})
                                st["connected"] = True
                                st["shard"] = shard
                                st["last_seen_at"] = self._now_ms()
                                st["last_error"] = ""
                                # Keep peer display metadata fresh
                                if peer_mid in self._peers:
                                    new_name = str(shard.get("machine_name") or "").strip()
                                    if new_name and new_name != self._peers[peer_mid]["machine_name"]:
                                        self._peers[peer_mid]["machine_name"] = new_name
                                        self._save_peers()
                            self._notify_live_monitor()
            except Exception as exc:
                if not w_stop.is_set() and not self._stop_event.is_set():
                    with self._lock:
                        st = self._remote_state.setdefault(peer_mid, {})
                        was_connected = bool(st.get("connected"))
                        st["connected"] = False
                        st["last_error"] = str(exc)
                    if was_connected:
                        self._notify_live_monitor()
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                sock_holder.clear()
                if not w_stop.is_set() and not self._stop_event.is_set():
                    with self._lock:
                        st = self._remote_state.setdefault(peer_mid, {})
                        was_connected = bool(st.get("connected"))
                        st["connected"] = False
                    if was_connected:
                        self._notify_live_monitor()

            if w_stop.is_set() or self._stop_event.is_set():
                return
            w_stop.wait(backoff)
            backoff = min(backoff * 1.8, 12.0)

    def get_remote_peer_shards(self) -> dict[str, dict[str, Any]]:
        """Return `{machine_id: {connected, shard, last_seen_at, host, port}}` for LiveMonitor."""
        with self._lock:
            out: dict[str, dict[str, Any]] = {}
            for mid, peer in self._peers.items():
                st = self._remote_state.get(mid) or {}
                out[mid] = {
                    "machine_id": mid,
                    "machine_name": peer["machine_name"],
                    "machine_type": peer["machine_type"],
                    "machine_model": peer.get("machine_model", ""),
                    "connected": bool(st.get("connected")) and self.is_running(),
                    "last_seen_at": int(st.get("last_seen_at") or 0),
                    "host": peer["host"],
                    "port": peer["port"],
                    "shard": dict(st["shard"]) if isinstance(st.get("shard"), dict) else None,
                }
            return out

    def _public_peer_info(self, mid: str) -> dict[str, Any]:
        peer = self._peers[mid]
        st = self._remote_state.get(mid) or {}
        return {
            "machine_id": peer["machine_id"],
            "machine_name": peer["machine_name"],
            "machine_type": peer["machine_type"],
            "machine_model": peer.get("machine_model", ""),
            "host": peer["host"],
            "port": peer["port"],
            "paired_at": int(peer.get("paired_at") or 0),
            "connected": bool(st.get("connected")) and self.is_running(),
            "last_seen_at": int(st.get("last_seen_at") or 0),
            "last_error": str(st.get("last_error") or ""),
        }

    def discover_peers(self, *, timeout_sec: float = 1.6) -> list[dict[str, Any]]:
        if self.local_only:
            return []
        local_mid = str(self._get_machine_info()["machine_id"])
        found = discover_bonjour_peers(
            local_machine_id=local_mid, timeout_sec=timeout_sec
        )
        with self._lock:
            paired_mids = set(self._peers.keys())
            paired_endpoints = {(p["host"], int(p["port"])) for p in self._peers.values()}
        for item in found:
            item["already_paired"] = (
                bool(item.get("machine_id")) and item["machine_id"] in paired_mids
            ) or ((item["host"], int(item["port"])) in paired_endpoints)
        return found

    def get_status(self) -> dict[str, Any]:
        prefs = self._get_preferences()
        now_ms = self._now_ms()
        with self._lock:
            has_active_code = (
                bool(self._pairing_code) and now_ms <= self._pairing_expires_at
            )
            active_code = (
                {
                    "code": self._pairing_code,
                    "expires_at": self._pairing_expires_at,
                }
                if has_active_code
                else None
            )
            peers_list = [
                self._public_peer_info(mid) for mid in sorted(self._peers.keys())
            ]
            connected_count = sum(1 for p in peers_list if p["connected"])
            running = self.is_running()
            port = self._listen_port or int(
                prefs.get("lan_peer_port") or DEFAULT_LAN_PEER_PORT
            )
            bind_error = self._last_bind_error

        return {
            "ok": True,
            "enabled": bool(prefs.get("lan_peer_enabled")) and not self.local_only,
            "local_only": self.local_only,
            "running": running,
            "port": port,
            "bind_error": bind_error,
            "local_addresses": [] if self.local_only else detect_local_lan_addresses(),
            "active_pairing_code": active_code,
            "peers": peers_list,
            "connected_count": connected_count,
            "paired_count": len(peers_list),
        }


__all__ = [
    "BONJOUR_SERVICE_TYPE",
    "HMAC_TIME_SKEW_MS",
    "LanPeerManager",
    "PAIRING_CODE_TTL_SEC",
    "PAIRING_MAX_ATTEMPTS",
    "build_signed_headers",
    "compute_peer_signature",
    "detect_local_lan_addresses",
    "discover_bonjour_peers",
    "parse_peer_host_port",
]
