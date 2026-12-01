from __future__ import annotations

import logging
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger("vibe_session_hub.dev_reload")

STATIC_WATCH_EXTS = frozenset({".css", ".html", ".js", ".mjs", ".svg", ".png", ".ico"})
PYTHON_WATCH_EXTS = frozenset({".py"})
SKIP_DIR_NAMES = frozenset({"__pycache__", ".git", ".claude", "node_modules", "dist"})


def snapshot_dir_tree(root: Path, allowed_exts: frozenset[str]) -> dict[str, tuple[int, int]]:
    """Return a lightweight `{rel_path: (mtime_ns, size)}` map using os.scandir."""
    result: dict[str, tuple[int, int]] = {}
    if not root.is_dir():
        return result

    stack: list[tuple[Path, str]] = [(root, "")]
    while stack:
        cur_dir, rel_prefix = stack.pop()
        try:
            with os.scandir(cur_dir) as it:
                for entry in it:
                    name = entry.name
                    if name.startswith(".") or name in SKIP_DIR_NAMES:
                        continue
                    rel = f"{rel_prefix}/{name}" if rel_prefix else name
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append((Path(entry.path), rel))
                        elif entry.is_file(follow_symlinks=False):
                            ext = os.path.splitext(name)[1].lower()
                            if ext in allowed_exts:
                                st = entry.stat(follow_symlinks=False)
                                result[rel] = (int(st.st_mtime_ns), int(st.st_size))
                    except OSError:
                        continue
        except OSError:
            continue
    return result


def diff_snapshots(
    before: dict[str, tuple[int, int]],
    after: dict[str, tuple[int, int]],
) -> list[str]:
    changed: list[str] = []
    for path, sig in after.items():
        if before.get(path) != sig:
            changed.append(path)
    for path in before:
        if path not in after:
            changed.append(path)
    changed.sort()
    return changed


def check_python_syntax(root: Path, rel_paths: list[str]) -> str | None:
    """Verify modified Python files compile cleanly in memory (no .pyc writes)."""
    for rel in rel_paths:
        fp = root / rel
        if not fp.is_file():
            continue
        try:
            source = fp.read_text(encoding="utf-8")
            compile(source, str(fp), "exec")
        except SyntaxError as exc:
            return f"{rel}:{exc.lineno or 0}: {exc.msg}"
        except OSError as exc:
            return f"{rel}: {exc}"
    return None


class DevReloader:
    """Zero-dependency Dev hot reload watcher for static/ (CSS/HTML/JS) and hub/ (Python)."""

    def __init__(
        self,
        *,
        static_dir: Path,
        python_dir: Path | None = None,
        poll_interval_sec: float = 0.35,
        on_backend_change: Callable[[list[str]], None] | None = None,
    ) -> None:
        self.static_dir = Path(static_dir)
        self.python_dir = Path(python_dir) if python_dir is not None else None
        self.poll_interval_sec = max(0.1, float(poll_interval_sec))
        self.on_backend_change = on_backend_change
        self.boot_id = secrets.token_hex(6)

        self._cond = threading.Condition()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._revision = 0
        self._latest_event: dict[str, Any] = {
            "revision": 0,
            "kind": "hello",
            "boot_id": self.boot_id,
            "paths": [],
            "ts": int(time.time() * 1000),
        }
        self._static_snap = snapshot_dir_tree(self.static_dir, STATIC_WATCH_EXTS)
        self._python_snap = (
            snapshot_dir_tree(self.python_dir, PYTHON_WATCH_EXTS)
            if self.python_dir is not None
            else {}
        )
        self._restarting = False

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._watch_loop,
            name="vibe-hub-dev-reloader",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        with self._cond:
            self._cond.notify_all()
        if self._thread is not None:
            if self._thread is not threading.current_thread():
                self._thread.join(timeout=1.5)
            self._thread = None

    def get_latest_event(self) -> dict[str, Any]:
        with self._cond:
            return dict(self._latest_event)

    def wait_for_event(
        self,
        last_revision: int,
        *,
        timeout_sec: float = 15.0,
        stop_event: threading.Event | None = None,
    ) -> dict[str, Any] | None:
        deadline = time.monotonic() + max(0.1, float(timeout_sec))
        with self._cond:
            while self._revision <= last_revision:
                if self._stop_event.is_set() or (
                    stop_event is not None and stop_event.is_set()
                ):
                    return None
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._cond.wait(timeout=min(remaining, 0.4))
            return dict(self._latest_event)

    def _publish(
        self, kind: str, paths: list[str], error: str = ""
    ) -> dict[str, Any]:
        with self._cond:
            self._revision += 1
            ev: dict[str, Any] = {
                "revision": self._revision,
                "kind": kind,
                "boot_id": self.boot_id,
                "paths": list(paths[:12]),
                "ts": int(time.time() * 1000),
            }
            if error:
                ev["error"] = error
            self._latest_event = ev
            self._cond.notify_all()
            return dict(ev)

    def poll_once(self) -> dict[str, Any] | None:
        """Scan watched directories once and emit at most one classified event."""
        if self._restarting:
            return None

        if self.python_dir is not None:
            next_py = snapshot_dir_tree(self.python_dir, PYTHON_WATCH_EXTS)
            py_changed = diff_snapshots(self._python_snap, next_py)
            if py_changed:
                self._python_snap = next_py
                syntax_err = check_python_syntax(self.python_dir, py_changed)
                if syntax_err:
                    logger.warning("[DEV] Python syntax error (%s); waiting for fix", syntax_err)
                    return self._publish("backend_error", py_changed, error=syntax_err)
                self._restarting = True
                logger.info("[DEV] Backend files changed (%s); hot-restarting", ", ".join(py_changed[:5]))
                ev = self._publish("backend_restarting", py_changed)
                if callable(self.on_backend_change):
                    try:
                        self.on_backend_change(py_changed)
                    except Exception as exc:
                        logger.warning("[DEV] Backend reload callback failed: %s", exc)
                return ev

        next_static = snapshot_dir_tree(self.static_dir, STATIC_WATCH_EXTS)
        static_changed = diff_snapshots(self._static_snap, next_static)
        if static_changed:
            self._static_snap = next_static
            css_only = all(p.lower().endswith(".css") for p in static_changed)
            kind = "css" if css_only else "reload"
            logger.info("[DEV] Static files changed (%s) -> %s", ", ".join(static_changed[:5]), kind)
            return self._publish(kind, static_changed)

        return None

    def _watch_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.poll_once()
            except Exception as exc:
                logger.debug("[DEV] Watcher tick failed: %s", exc)
            self._stop_event.wait(self.poll_interval_sec)
