from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import re
import sqlite3
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

from .collectors.base import (
    MAX_SNIPPET_CHARS,
    clean_text,
    connect_sqlite_ro,
    extract_content_text,
    extract_prs_from_raw,
    merge_prs,
    parse_iso_to_ms,
    unwrap_summary_value,
)
from .config import (
    DEFAULT_WORKBENCH_TOOLS,
    HubPaths,
    get_default_paths,
    get_machine_info,
    get_preferences,
    normalize_machine_type,
    normalize_workbench_tools,
)
from .launcher import build_native_deep_link
from .sync_mirror import ICloudSyncMirror, atomic_write_bytes
from .tool_registry import (
    INDEXABLE_TOOL_IDS,
    VALID_INDEXABLE_TOOL_IDS,
    get_tool_label,
    get_tool_spec,
)

logger = logging.getLogger("vibe_session_hub.live_monitor")

STALE_WORKING_MS = 15 * 60 * 1000
UNREAD_WINDOW_MS = 24 * 60 * 60 * 1000
WAITING_WINDOW_MS = 48 * 60 * 60 * 1000
REMOTE_ONLINE_STALE_MS = 5 * 60 * 1000
ACK_RETENTION_MS = 14 * 24 * 60 * 60 * 1000

LIVE_POLL_INTERVAL_SEC = 1.5
LIVE_ICLOUD_MIRROR_INTERVAL_SEC = 10.0
LIVE_SHARD_HEARTBEAT_MS = 2 * 60 * 1000

STATUS_PRIORITY: dict[str, int] = {
    "waiting": 0,
    "unread": 1,
    "working": 2,
}

_CLI_BINARY_TO_TOOL: dict[str, str] = {
    "claude": "claude-desktop",
    "codex": "codex",
    "cursor-agent": "cursor",
    "agy": "antigravity",
    "gemini": "gemini",
}


@dataclass(frozen=True)
class LiveCollectorPaths:
    """Overridable filesystem paths for read-only live status collection (supports clean DI in tests)."""

    claude_magpie_sessions_root: Path
    claude_magpie_projects_root: Path
    claude_desktop_sessions_root: Path
    claude_desktop_projects_root: Path
    codex_state_db: Path
    codex_hist_db: Path
    codex_global_state: Path
    codex_locks_dir: Path
    cursor_gs_db: Path
    antigravity_dbs: tuple[Path, ...]
    antigravity_presence_dir: Path

    @classmethod
    def defaults(cls) -> LiveCollectorPaths:
        home = Path.home()
        return cls(
            claude_magpie_sessions_root=home
            / "Library/Application Support/Claude-Magpie-3p/claude-code-sessions",
            claude_magpie_projects_root=home / ".claude-magpie-desktop/projects",
            claude_desktop_sessions_root=home
            / "Library/Application Support/Claude/claude-code-sessions",
            claude_desktop_projects_root=home / ".claude/projects",
            codex_state_db=home / ".codex/state_5.sqlite",
            codex_hist_db=home / ".codex/thread_history_1.sqlite",
            codex_global_state=home / ".codex/.codex-global-state.json",
            codex_locks_dir=home / ".codex/thread-writer-locks",
            cursor_gs_db=home
            / "Library/Application Support/Cursor/User/globalStorage/state.vscdb",
            antigravity_dbs=(
                home / ".gemini/antigravity/conversation_summaries.db",
                home / ".gemini/antigravity-cli/conversation_summaries.db",
            ),
            antigravity_presence_dir=home / ".gemini/antigravity/presence",
        )

    @classmethod
    def isolated(cls, root: Path) -> LiveCollectorPaths:
        return cls(
            claude_magpie_sessions_root=root / "cm_sessions",
            claude_magpie_projects_root=root / "cm_projects",
            claude_desktop_sessions_root=root / "cd_sessions",
            claude_desktop_projects_root=root / "cd_projects",
            codex_state_db=root / "codex_state.sqlite",
            codex_hist_db=root / "codex_hist.sqlite",
            codex_global_state=root / "codex_global.json",
            codex_locks_dir=root / "codex_locks",
            cursor_gs_db=root / "cursor_state.vscdb",
            antigravity_dbs=(root / "agy.db",),
            antigravity_presence_dir=root / "agy_presence",
        )


def _is_file_flock_held(path: Path) -> bool:
    """Non-blocking, strictly read-only BSD flock probe on an existing lock file."""
    if not path.is_file():
        return False
    fd = -1
    try:
        fd = os.open(str(path), os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
            return False
        except BlockingIOError:
            return True
    except OSError:
        return False
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def _read_tail_lines(path: Path, max_bytes: int = 16_384) -> list[str]:
    """Read the last `max_bytes` of a text/JSONL file strictly read-only."""
    try:
        size = path.stat().st_size
        with path.open("rb") as f:
            if size > max_bytes:
                f.seek(size - max_bytes)
                raw = f.read(max_bytes)
                # Drop partial leading line after seeking
                nl = raw.find(b"\n")
                if nl != -1:
                    raw = raw[nl + 1 :]
            else:
                raw = f.read()
        return raw.decode("utf-8", errors="ignore").splitlines()
    except OSError:
        return []


def _read_head_user_prompt_claude(path: Path, max_bytes: int = 32_768) -> str:
    try:
        with path.open("rb") as f:
            raw = f.read(max_bytes)
        for line in raw.decode("utf-8", errors="ignore").splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except Exception:
                continue
            if isinstance(rec, dict) and rec.get("type") == "user":
                msg = rec.get("message")
                if isinstance(msg, dict):
                    txt = clean_text(extract_content_text(msg.get("content")))
                    if txt and not txt.startswith("[Request interrupted"):
                        return txt[:MAX_SNIPPET_CHARS]
    except OSError:
        pass
    return ""


def _inspect_claude_subagents(
    jsonl_path: Path | None,
    cli_session_id: str,
    *,
    now_ms: int,
    stale_working_ms: int,
) -> list[dict[str, Any]]:
    """Inspect read-only Claude subagent JSONL tails under `<project>/<cliSessionId>/subagents/`."""
    if jsonl_path is None or not cli_session_id:
        return []
    sub_dir = jsonl_path.parent / cli_session_id / "subagents"
    if not sub_dir.is_dir():
        return []

    subagents: list[dict[str, Any]] = []
    try:
        candidates = sorted(sub_dir.glob("*.jsonl"))
    except OSError:
        return []

    for sp in candidates:
        try:
            st = sp.stat()
        except OSError:
            continue
        mtime_ms = int(st.st_mtime * 1000)
        # Only inspect recently modified subagents (within 2x stale window)
        if now_ms - mtime_ms > max(stale_working_ms * 2, 30 * 60 * 1000):
            continue
        lines = _read_tail_lines(sp, max_bytes=12_288)
        sub_status = "idle"
        sub_summary = ""
        sub_name = sp.stem
        last_ts = mtime_ms

        for line in reversed(lines):
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except Exception:
                continue
            if not isinstance(rec, dict):
                continue
            rec_ts = parse_iso_to_ms(rec.get("timestamp"))
            if rec_ts:
                last_ts = max(last_ts, rec_ts)
            rtype = rec.get("type")
            if rtype == "result":
                sub_status = "idle"
                sub_summary = clean_text(str(rec.get("result") or ""))[:140]
                break
            if rtype == "assistant":
                msg = rec.get("message")
                if isinstance(msg, dict):
                    content = msg.get("content")
                    stop_reason = str(msg.get("stop_reason") or "")
                    has_ask = False
                    has_plan = False
                    has_tool = False
                    if isinstance(content, list):
                        for blk in content:
                            if isinstance(blk, dict) and blk.get("type") == "tool_use":
                                has_tool = True
                                bname = str(blk.get("name") or "")
                                if bname == "AskUserQuestion":
                                    has_ask = True
                                elif bname == "ExitPlanMode":
                                    has_plan = True
                    txt = clean_text(extract_content_text(content))
                    if txt and not sub_summary:
                        sub_summary = txt[:140]
                    if has_ask or has_plan:
                        sub_status = "waiting"
                    elif has_tool or stop_reason == "tool_use":
                        sub_status = (
                            "working"
                            if (now_ms - last_ts <= stale_working_ms)
                            else "idle"
                        )
                    elif stop_reason == "end_turn":
                        sub_status = "idle"
                    else:
                        sub_status = (
                            "working"
                            if (now_ms - last_ts <= min(stale_working_ms, 90_000))
                            else "idle"
                        )
                    break
            if rtype in ("user", "progress"):
                if now_ms - last_ts <= stale_working_ms:
                    sub_status = "working"
                break

        if sub_status == "working" and now_ms - last_ts > stale_working_ms:
            sub_status = "idle"

        subagents.append(
            {
                "id": sp.stem,
                "name": sub_name,
                "status": sub_status,
                "summary": sub_summary,
                "updated_at": last_ts,
            }
        )
    subagents.sort(
        key=lambda x: (STATUS_PRIORITY.get(x["status"], 9), -int(x["updated_at"]))
    )
    return subagents


_CLAUDE_META_ONLY_TYPES = frozenset(
    {
        "custom-title",
        "agent-name",
        "mode",
        "atis-latch",
        "pr-link",
        "file-history-snapshot",
        "last-prompt",
        "ai-title",
        "summary",
        "cost-state",
        "tools-used",
        "attachment",
        "api-request-blob",
        "api-request-shape",
    }
)

_CLAUDE_IGNORED_SYSTEM_SUBTYPES = frozenset(
    {
        "stop_hook_summary",
        "turn_duration",
        "compact_boundary",
        "local_command",
        "informational",
    }
)


def _inspect_claude_jsonl_tail(
    jsonl_path: Path | None,
    *,
    now_ms: int,
    stale_working_ms: int,
) -> dict[str, Any]:
    """Read-only tail inspection of a Claude JSONL transcript for live turn status."""
    if jsonl_path is None:
        return {}
    try:
        st = jsonl_path.stat()
    except OSError:
        return {}
    mtime_ms = int(st.st_mtime * 1000)
    lines = _read_tail_lines(jsonl_path, max_bytes=20_480)
    for line in reversed(lines):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except Exception:
            continue
        if not isinstance(rec, dict):
            continue
        rtype = str(rec.get("type") or "")
        if not rtype or rtype in _CLAUDE_META_ONLY_TYPES:
            continue
        if rtype == "system":
            subtype = str(rec.get("subtype") or "").strip().lower()
            if subtype in _CLAUDE_IGNORED_SYSTEM_SUBTYPES:
                continue
        rec_ts = parse_iso_to_ms(rec.get("timestamp"))
        event_ts = rec_ts or mtime_ms

        if rtype == "result":
            return {
                "status": "idle",
                "ts": event_ts,
                "mtime_ms": mtime_ms,
                "attention_type": None,
                "attention_reason": "",
            }
        if rtype == "assistant":
            msg = rec.get("message")
            if isinstance(msg, dict):
                stop_reason = str(msg.get("stop_reason") or "").strip()
                content = msg.get("content")
                has_ask = False
                has_plan = False
                has_tool = False
                ask_question = ""
                if isinstance(content, list):
                    for blk in content:
                        if isinstance(blk, dict) and blk.get("type") == "tool_use":
                            has_tool = True
                            bname = str(blk.get("name") or "")
                            if bname == "AskUserQuestion" or bname.endswith("AskUserQuestion") or bname == "ask_question":
                                has_ask = True
                                inp = blk.get("input")
                                if isinstance(inp, dict):
                                    qs = inp.get("questions")
                                    if isinstance(qs, list) and qs and isinstance(qs[0], dict):
                                        ask_question = clean_text(
                                            str(qs[0].get("question") or qs[0].get("title") or "")
                                        )[:MAX_SNIPPET_CHARS]
                            elif bname == "ExitPlanMode":
                                has_plan = True
                if has_ask:
                    return {
                        "status": "waiting",
                        "ts": event_ts,
                        "mtime_ms": mtime_ms,
                        "attention_type": "question",
                        "attention_reason": ask_question or "等待回答问题",
                    }
                if has_plan:
                    return {
                        "status": "waiting",
                        "ts": event_ts,
                        "mtime_ms": mtime_ms,
                        "attention_type": "plan_approval",
                        "attention_reason": "等待确认执行方案",
                    }
                if stop_reason == "end_turn":
                    return {
                        "status": "idle",
                        "ts": event_ts,
                        "mtime_ms": mtime_ms,
                        "attention_type": None,
                        "attention_reason": "",
                    }
                if has_tool or stop_reason == "tool_use" or not stop_reason:
                    is_fresh = -5_000 <= (now_ms - event_ts) <= stale_working_ms
                    return {
                        "status": "working" if is_fresh else "idle",
                        "ts": event_ts,
                        "mtime_ms": mtime_ms,
                        "attention_type": None,
                        "attention_reason": "",
                    }
            return {
                "status": "idle",
                "ts": event_ts,
                "mtime_ms": mtime_ms,
                "attention_type": None,
                "attention_reason": "",
            }
        if rtype in ("user", "progress", "api-request", "system"):
            is_fresh = -5_000 <= (now_ms - event_ts) <= stale_working_ms
            return {
                "status": "working" if is_fresh else "idle",
                "ts": event_ts,
                "mtime_ms": mtime_ms,
                "attention_type": None,
                "attention_reason": "",
            }
    return {"mtime_ms": mtime_ms}


_SCRATCH_AGENT_DIRS = frozenset(
    {"claude", "codex", "cursor", "gemini", "antigravity", "windsurf"}
)


def _normalize_workspace_path(raw: str) -> str:
    text = str(raw or "").strip().replace("\\", "/")
    if not text:
        return ""
    while len(text) > 1 and text.endswith("/"):
        text = text[:-1]
    return text


def _is_scratch_workspace_path(raw: str) -> bool:
    norm = _normalize_workspace_path(raw)
    if not norm or norm in ("/", "~"):
        return True
    lower = norm.lower()
    if "/scratch-workspaces/" in lower or lower.endswith("/scratch-workspaces"):
        return True
    if "/library/application support/" in lower or "/library/caches/" in lower:
        return True
    if lower in ("/tmp", "/private/tmp") or lower.startswith(
        ("/tmp/", "/private/tmp/", "/var/folders/", "/private/var/folders/")
    ):
        return True
    parts = [p for p in norm.split("/") if p]
    if len(parts) == 2 and parts[0].lower() in ("users", "home"):
        return True
    if (
        len(parts) >= 2
        and parts[-1].lower().startswith("scratch-")
        and len(parts[-2]) >= 32
    ):
        return True
    return False


def _derive_project_name_from_cwd(raw: str) -> str:
    norm = _normalize_workspace_path(raw)
    if _is_scratch_workspace_path(norm):
        return ""
    parts = [p for p in norm.split("/") if p]
    if not parts:
        return ""

    wt_idx = -1
    for idx, part in enumerate(parts):
        if part.lower() == "worktrees":
            wt_idx = idx
    if wt_idx >= 0:
        after = parts[wt_idx + 1 :]
        if after:
            if len(after) >= 2 and after[0].lower() in _SCRATCH_AGENT_DIRS:
                after = after[1:]
            if len(after) >= 2:
                return clean_text(f"{after[-2]}/{after[-1]}")[:48]
            if wt_idx >= 2 and parts[wt_idx - 1].startswith("."):
                parent_repo = parts[wt_idx - 2]
                if parent_repo.lower() not in ("users", "home", "volumes"):
                    return clean_text(f"{parent_repo}/{after[0]}")[:48]
            return clean_text(after[0])[:48]

    return clean_text(parts[-1])[:48]


def _load_claude_session_presets(
    sessions_root: Path,
) -> tuple[dict[str, str], dict[str, str]]:
    """Read Claude Desktop / Magpie `ccd-session-presets.json` strictly read-only."""
    presets_file = sessions_root.parent / "ccd-session-presets.json"
    if not presets_file.is_file():
        return {}, {}
    try:
        data = json.loads(presets_file.read_text(encoding="utf-8"))
    except Exception:
        return {}, {}
    if not isinstance(data, dict):
        return {}, {}

    preset_entries: list[dict[str, Any]] = []
    top_presets = data.get("presets")
    if isinstance(top_presets, list):
        preset_entries.extend(p for p in top_presets if isinstance(p, dict))
    by_account = data.get("byAccount")
    if isinstance(by_account, dict):
        for acc_val in by_account.values():
            if isinstance(acc_val, dict) and isinstance(acc_val.get("presets"), list):
                preset_entries.extend(
                    p for p in acc_val["presets"] if isinstance(p, dict)
                )

    by_id: dict[str, str] = {}
    by_cwd: dict[str, str] = {}
    for preset in preset_entries:
        name = clean_text(str(preset.get("name") or ""))[:48]
        if not name:
            continue
        pid = str(preset.get("id") or "").strip()
        if pid:
            by_id[pid] = name
        target = preset.get("target")
        if isinstance(target, dict):
            tcwd = _normalize_workspace_path(str(target.get("cwd") or ""))
            if tcwd and not _is_scratch_workspace_path(tcwd):
                by_cwd[tcwd] = name
    return by_id, by_cwd


def _collect_claude_family_live(
    *,
    tool_id: str,
    sessions_root: Path,
    projects_root: Path,
    machine_id: str,
    machine_name: str,
    machine_type: str,
    now_ms: int,
    stale_working_ms: int,
    unread_window_ms: int,
    waiting_window_ms: int,
    custom_clock: bool,
) -> list[dict[str, Any]]:
    if not sessions_root.exists():
        return []

    presets_by_id, presets_by_cwd = _load_claude_session_presets(sessions_root)
    jsonl_index: dict[str, Path] | None = None

    def _get_jsonl(cid: str) -> Path | None:
        nonlocal jsonl_index
        if not cid:
            return None
        if jsonl_index is None:
            jsonl_index = {}
            if projects_root.exists():
                for jp in projects_root.rglob("*.jsonl"):
                    if "subagents" in jp.parts:
                        continue
                    jsonl_index[jp.stem] = jp
        return jsonl_index.get(cid)

    wall_cutoff_sec = time.time() - (max(waiting_window_ms, unread_window_ms) / 1000.0) - 7200
    records: list[dict[str, Any]] = []

    for meta_file in sessions_root.rglob("local_*.json"):
        try:
            st = meta_file.stat()
        except OSError:
            continue
        if not custom_clock and st.st_mtime < wall_cutoff_sec:
            continue

        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(meta, dict):
            continue
        if meta.get("isArchived"):
            continue

        session_id = str(meta.get("sessionId") or meta_file.stem)
        cli_id = str(meta.get("cliSessionId") or "")
        latest_user_at = parse_iso_to_ms(meta.get("latestUserFrameAt"))
        last_turn_edge_at = parse_iso_to_ms(meta.get("lastTurnEdgeAt"))
        last_activity_at = parse_iso_to_ms(meta.get("lastActivityAt"))
        last_focused_at = parse_iso_to_ms(meta.get("lastFocusedAt"))
        created_at = parse_iso_to_ms(meta.get("createdAt"))
        updated_at = max(latest_user_at, last_turn_edge_at, last_activity_at, created_at)

        pts = meta.get("postTurnSummary")
        pts_dict = pts if isinstance(pts, dict) else {}
        tw = meta.get("turnWrapUp")
        tw_dict = tw if isinstance(tw, dict) else {}

        last_assistant_uuid = str(meta.get("lastAssistantUuid") or "").strip()
        pts_target_uuid = str(
            pts_dict.get("summarizes_uuid") or meta.get("postTurnSummaryFor") or ""
        ).strip()
        pts_is_stale = bool(
            last_assistant_uuid
            and pts_target_uuid
            and pts_target_uuid != last_assistant_uuid
        )

        status_cat = str(pts_dict.get("status_category") or "").strip().lower()
        needs_action = clean_text(str(pts_dict.get("needs_action") or ""))
        needs_user = clean_text(str(tw_dict.get("needsUser") or ""))
        interrupted_awaiting = meta.get("interruptedAwaitingPerson")
        has_interrupted_wait = interrupted_awaiting not in (None, False, "", {}, [])

        # Quick skip for clearly old & focused & non-working sessions before touching JSONL
        turn_in_progress = latest_user_at > 0 and latest_user_at > last_turn_edge_at
        user_replied_after_turn = (
            latest_user_at > 0
            and last_turn_edge_at > 0
            and latest_user_at > last_turn_edge_at
        )
        is_recent_focus_unread = (
            last_turn_edge_at > 0
            and last_turn_edge_at > last_focused_at
            and (now_ms - last_turn_edge_at <= unread_window_ms)
        )
        waiting_ref_ts = last_turn_edge_at or last_activity_at or updated_at
        within_waiting_window = (
            waiting_ref_ts <= 0 or (now_ms - waiting_ref_ts <= waiting_window_ms)
        )
        # Hard waits (explicit interruption awaiting approval) remain active until resumed.
        # Soft post-turn cues (postTurnSummary.blocked/needs_action, turnWrapUp.needsUser)
        # are static snapshots on an already-ended turn and are never cleared by Claude on view,
        # so clear them automatically once the user focuses/views the session natively.
        has_hard_meta_wait = has_interrupted_wait and not user_replied_after_turn
        has_pts_wait = (not pts_is_stale) and (
            status_cat == "blocked" or bool(needs_action)
        )
        has_soft_meta_wait = (not user_replied_after_turn) and (
            has_pts_wait or bool(needs_user)
        )
        focused_after_turn = (
            last_focused_at > 0
            and waiting_ref_ts > 0
            and last_focused_at >= waiting_ref_ts
        )
        is_recent_hard_wait = has_hard_meta_wait and within_waiting_window
        is_recent_soft_wait = (
            has_soft_meta_wait and (not focused_after_turn) and within_waiting_window
        )

        jsonl_path = _get_jsonl(cli_id) if (
            turn_in_progress
            or is_recent_hard_wait
            or is_recent_soft_wait
            or ((has_hard_meta_wait or has_soft_meta_wait) and within_waiting_window)
            or is_recent_focus_unread
            or (now_ms - updated_at <= max(stale_working_ms * 2, 30 * 60 * 1000))
        ) else None

        tail_info = _inspect_claude_jsonl_tail(
            jsonl_path,
            now_ms=now_ms,
            stale_working_ms=stale_working_ms,
        )
        jsonl_mtime_ms = int(tail_info.get("mtime_ms") or 0)
        tail_status = str(tail_info.get("status") or "")
        tail_ts = int(tail_info.get("ts") or 0)

        subagents = _inspect_claude_subagents(
            jsonl_path,
            cli_id,
            now_ms=now_ms,
            stale_working_ms=stale_working_ms,
        )

        raw_status = "idle"
        has_unread = False
        waiting_dismissible_on_read = False
        attention_type: str | None = None
        attention_reason = ""
        status_since = updated_at

        if tail_status == "waiting":
            raw_status = "waiting"
            attention_type = tail_info.get("attention_type") or "decision"
            attention_reason = str(tail_info.get("attention_reason") or "等待你的确认或决策")
            status_since = tail_ts or updated_at
        elif tail_status == "working":
            raw_status = "working"
            status_since = max(latest_user_at, last_turn_edge_at) or tail_ts or updated_at
        elif turn_in_progress and tail_status != "idle":
            liveness_ts = max(last_activity_at, latest_user_at, jsonl_mtime_ms)
            if now_ms - liveness_ts <= stale_working_ms:
                raw_status = "working"
                status_since = latest_user_at
            else:
                raw_status = "idle"
        elif is_recent_hard_wait:
            raw_status = "waiting"
            attention_type = "decision"
            attention_reason = (
                needs_user
                or (needs_action if not pts_is_stale else "")
                or (clean_text(unwrap_summary_value(pts_dict)) if not pts_is_stale else "")
                or "等待你的确认或决策"
            )[:MAX_SNIPPET_CHARS]
            status_since = waiting_ref_ts
        elif is_recent_soft_wait:
            raw_status = "waiting"
            waiting_dismissible_on_read = True
            attention_type = "question" if needs_user else "decision"
            attention_reason = (
                needs_user
                or (needs_action if not pts_is_stale else "")
                or (clean_text(unwrap_summary_value(pts_dict)) if not pts_is_stale else "")
                or "等待你的确认或决策"
            )[:MAX_SNIPPET_CHARS]
            status_since = waiting_ref_ts
        elif is_recent_focus_unread:
            raw_status = "idle"
            has_unread = True
            status_since = last_turn_edge_at

        if tail_ts > updated_at:
            updated_at = tail_ts

        has_active_sub = any(
            s["status"] in ("working", "waiting") for s in subagents
        )
        if raw_status == "idle" and not has_unread and not has_active_sub:
            continue

        title = clean_text(str(meta.get("title") or ""))
        first_prompt = (
            _read_head_user_prompt_claude(jsonl_path)
            if jsonl_path is not None
            else ""
        )
        raw_summary = (
            unwrap_summary_value(pts_dict)
            or unwrap_summary_value(tw_dict)
            or unwrap_summary_value(meta.get("lastTurnReport"))
            or ""
        )
        summary = clean_text(str(raw_summary))[:MAX_SNIPPET_CHARS]
        if not title:
            title = (first_prompt or summary or session_id)[:90]

        branches_set: set[str] = set()
        for wb in meta.get("writtenBranches") or []:
            if isinstance(wb, str) and wb.strip():
                branches_set.add(wb.strip())
        meta_prs = meta.get("prs") or []
        prs = merge_prs(
            meta_prs if isinstance(meta_prs, list) else [],
            extract_prs_from_raw(f"{title} {summary}"),
        )
        for pr_item in prs:
            if pr_item.get("branch"):
                branches_set.add(pr_item["branch"])

        cwd = str(meta.get("originCwd") or meta.get("cwd") or "")
        if not cwd:
            anchors = meta.get("gitAnchors") or []
            if isinstance(anchors, list) and anchors and isinstance(anchors[0], dict):
                cwd = str(anchors[0].get("gitRoot") or "")

        project_name = ""
        for env_key in (
            str(meta.get("startedFromEnvironmentId") or "").strip(),
            str(meta.get("envScopeId") or "").strip(),
        ):
            if env_key and env_key in presets_by_id:
                project_name = presets_by_id[env_key]
                break
        if not project_name:
            for cand_cwd in (
                str(meta.get("originCwd") or ""),
                str(meta.get("cwd") or ""),
                cwd,
            ):
                norm_cand = _normalize_workspace_path(cand_cwd)
                if norm_cand and norm_cand in presets_by_cwd:
                    project_name = presets_by_cwd[norm_cand]
                    break
        if not project_name:
            project_name = _derive_project_name_from_cwd(cwd)

        records.append(
            {
                "uid": f"{machine_id}:{tool_id}:{session_id}",
                "session_id": session_id,
                "tool": tool_id,
                "tool_label": get_tool_label(tool_id),
                "machine_id": machine_id,
                "machine_name": machine_name,
                "machine_type": machine_type,
                "title": title,
                "raw_status": raw_status,
                "has_unread": has_unread,
                "waiting_dismissible_on_read": waiting_dismissible_on_read,
                "attention_type": attention_type,
                "attention_reason": attention_reason,
                "status_since": int(status_since or updated_at),
                "updated_at": int(updated_at or 0),
                "created_at": int(created_at or 0),
                "cwd": cwd,
                "project_name": project_name,
                "branches": sorted(branches_set),
                "prs": prs,
                "first_prompt": first_prompt,
                "summary": summary,
                "deep_link": build_native_deep_link(tool_id, session_id),
                "external_url": "",
                "runtime_kind": "desktop",
                "cli_tty": "",
                "cli_pid": None,
                "subagents": subagents,
            }
        )
    return records


def _extract_codex_parent_id(row: sqlite3.Row, spawn_parents: dict[str, str]) -> str:
    tid = str(row["id"])
    if tid in spawn_parents:
        return spawn_parents[tid]
    attached = str(row["attached_thread_parent_id"] or "").strip()
    if attached:
        return attached
    src = str(row["source"] or "")
    if '"parent_thread_id"' in src:
        try:
            jd = json.loads(src)
            if isinstance(jd, dict):
                sub = jd.get("subagent")
                if isinstance(sub, dict):
                    ts = sub.get("thread_spawn")
                    if isinstance(ts, dict) and ts.get("parent_thread_id"):
                        return str(ts["parent_thread_id"])
        except Exception:
            pass
    return ""


def _inspect_codex_rollout_waiting(rollout_path: str) -> tuple[bool, str]:
    """Read-only tail inspection of a Codex rollout JSONL for pending user input / plan wait."""
    if not rollout_path or not os.path.isfile(rollout_path):
        return False, ""
    lines = _read_tail_lines(Path(rollout_path), max_bytes=12_288)
    for line in reversed(lines):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except Exception:
            continue
        if not isinstance(rec, dict):
            continue
        rtype = str(rec.get("type") or "")
        payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else rec
        ptype = str(payload.get("type") or "")
        if rtype == "event_msg" and ptype in ("task_complete", "turn_aborted"):
            return False, ""
        if ptype in ("user_message", "userMessage", "function_call_output"):
            return False, ""
        name = str(payload.get("name") or "")
        if ptype in ("function_call", "custom_tool_call") and name in (
            "request_user_input",
            "request_user_input_async",
            "ask_user_question",
            "askUserQuestion",
        ):
            args_raw = str(payload.get("arguments") or "")
            reason = "等待你补充信息或做决策"
            try:
                args_obj = json.loads(args_raw)
                if isinstance(args_obj, dict):
                    qs = args_obj.get("questions")
                    if isinstance(qs, list) and qs and isinstance(qs[0], dict):
                        qtext = clean_text(
                            str(qs[0].get("question") or qs[0].get("title") or "")
                        )
                        if qtext:
                            reason = qtext[:MAX_SNIPPET_CHARS]
            except Exception:
                pass
            return True, reason
        if ptype == "proposed_plan":
            return True, "等待确认执行方案"
    return False, ""


def _collect_codex_live(
    *,
    state_db: Path,
    hist_db: Path,
    global_state_path: Path,
    locks_dir: Path,
    machine_id: str,
    machine_name: str,
    machine_type: str,
    now_ms: int,
    stale_working_ms: int,
    unread_window_ms: int,
    waiting_window_ms: int,
) -> list[dict[str, Any]]:
    if not state_db.exists():
        return []

    # 1. Read non-blocking writer locks
    locked_thread_ids: set[str] = set()
    if locks_dir.is_dir():
        try:
            for lf in locks_dir.glob("*.lock"):
                if lf.name.startswith("."):
                    continue
                if _is_file_flock_held(lf):
                    locked_thread_ids.add(lf.stem)
        except OSError:
            pass

    # 2. Read electron global unread state & project assignments
    unread_ids: set[str] = set()
    codex_project_by_id: dict[str, str] = {}
    codex_project_by_root: dict[str, str] = {}
    codex_thread_project: dict[str, str] = {}
    codex_projectless_ids: set[str] = set()
    if global_state_path.is_file():
        try:
            gdata = json.loads(global_state_path.read_text(encoding="utf-8"))
            rs = gdata.get("electron-thread-read-state-v1")
            if isinstance(rs, dict):
                by_id = rs.get("unreadByIdentity")
                if isinstance(by_id, dict):
                    for bucket in by_id.values():
                        if isinstance(bucket, dict):
                            for val in bucket.values():
                                if isinstance(val, list):
                                    for item in val:
                                        if isinstance(item, str) and item.strip():
                                            unread_ids.add(item.strip())
                        elif isinstance(bucket, list):
                            for item in bucket:
                                if isinstance(item, str) and item.strip():
                                    unread_ids.add(item.strip())

            local_projects = gdata.get("local-projects")
            if isinstance(local_projects, dict):
                for pid_key, pobj in local_projects.items():
                    if not isinstance(pobj, dict):
                        continue
                    pname = clean_text(str(pobj.get("name") or ""))[:48]
                    pid = str(pobj.get("id") or pid_key or "").strip()
                    if pid and pname:
                        codex_project_by_id[pid] = pname
                    roots = pobj.get("rootPaths")
                    if isinstance(roots, list) and pname:
                        for rp in roots:
                            norm_rp = _normalize_workspace_path(str(rp or ""))
                            if norm_rp and not _is_scratch_workspace_path(norm_rp):
                                codex_project_by_root[norm_rp] = pname

            assignments = gdata.get("thread-project-assignments")
            if isinstance(assignments, dict):
                for th_id, assign in assignments.items():
                    if isinstance(assign, dict):
                        apid = str(assign.get("projectId") or "").strip()
                        if th_id and apid:
                            codex_thread_project[str(th_id)] = apid

            projless = gdata.get("projectless-thread-ids")
            if isinstance(projless, list):
                for item in projless:
                    if isinstance(item, str) and item.strip():
                        codex_projectless_ids.add(item.strip())
        except Exception:
            pass

    # 3. Read state_5.sqlite strictly read-only
    con: sqlite3.Connection | None = None
    threads_rows: list[sqlite3.Row] = []
    spawn_parents: dict[str, str] = {}
    try:
        con = connect_sqlite_ro(state_db)
        con.row_factory = sqlite3.Row
        tables = {
            str(r[0])
            for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "thread_read_receipts" in tables:
            try:
                for (tid,) in con.execute(
                    "SELECT thread_id FROM thread_read_receipts WHERE first_unread_turn IS NOT NULL"
                ).fetchall():
                    if tid:
                        unread_ids.add(str(tid))
            except Exception:
                pass
        if "thread_spawn_edges" in tables:
            try:
                for prow in con.execute(
                    "SELECT parent_thread_id, child_thread_id FROM thread_spawn_edges"
                ).fetchall():
                    if prow[0] and prow[1]:
                        spawn_parents[str(prow[1])] = str(prow[0])
            except Exception:
                pass

        if "threads" not in tables:
            return []

        thread_cols = {
            str(c[1]) for c in con.execute("PRAGMA table_info(threads)").fetchall()
        }
        select_cols = [
            "id",
            "title",
            "name",
            "cwd",
            "git_branch",
            "first_user_message",
            "preview",
            "created_at_ms",
            "updated_at_ms",
            "created_at",
            "updated_at",
            "archived",
            "rollout_path",
            "source" if "source" in thread_cols else "'' AS source",
            "thread_source"
            if "thread_source" in thread_cols
            else "'' AS thread_source",
            "attached_thread_parent_id"
            if "attached_thread_parent_id" in thread_cols
            else "'' AS attached_thread_parent_id",
            "agent_nickname"
            if "agent_nickname" in thread_cols
            else "'' AS agent_nickname",
        ]
        cutoff_ms = now_ms - max(waiting_window_ms, unread_window_ms)
        eff_ts_expr = (
            "COALESCE("
            "updated_at_ms, "
            "CASE WHEN typeof(updated_at) IN ('integer','real') AND updated_at < 10000000000 "
            "THEN updated_at * 1000 ELSE updated_at END, "
            "0)"
        )
        threads_rows = con.execute(
            f"""
            SELECT {", ".join(select_cols)}
            FROM threads
            WHERE COALESCE(archived, 0) = 0
              AND ({eff_ts_expr} >= ? OR (updated_at_ms IS NULL AND updated_at IS NULL))
            ORDER BY {eff_ts_expr} DESC
            LIMIT 250
            """,
            (cutoff_ms,),
        ).fetchall()
    except Exception as exc:
        logger.debug("Codex live state DB read failed (%s): %s", state_db, exc)
        return []
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass

    # 4. Query latest turn status & unanswered async user questions from thread_history_1.sqlite
    latest_turns: dict[str, dict[str, Any]] = {}
    pending_questions: dict[str, dict[str, Any]] = {}
    if hist_db.exists() and threads_rows:
        hcon: sqlite3.Connection | None = None
        try:
            hcon = connect_sqlite_ro(hist_db)
            hcon.row_factory = sqlite3.Row
            htables = {
                str(r[0])
                for r in hcon.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            tids = [str(r["id"]) for r in threads_rows]
            if "thread_turns" in htables:
                turn_cols = {
                    str(c[1])
                    for c in hcon.execute("PRAGMA table_info(thread_turns)").fetchall()
                }
                turn_id_expr = "tt.turn_id" if "turn_id" in turn_cols else "'' AS turn_id"
                # Batch query in chunks of 100
                for idx in range(0, len(tids), 100):
                    chunk = tids[idx : idx + 100]
                    ph = ",".join("?" for _ in chunk)
                    rows = hcon.execute(
                        f"""
                        SELECT tt.thread_id, {turn_id_expr}, tt.status, tt.started_at, tt.completed_at
                        FROM thread_turns tt
                        INNER JOIN (
                            SELECT thread_id, MAX(rollout_ordinal) AS max_ord
                            FROM thread_turns
                            WHERE thread_id IN ({ph})
                            GROUP BY thread_id
                        ) latest
                        ON tt.thread_id = latest.thread_id AND tt.rollout_ordinal = latest.max_ord
                        """,
                        chunk,
                    ).fetchall()
                    for tr in rows:
                        latest_turns[str(tr["thread_id"])] = {
                            "turn_id": str(tr["turn_id"] or ""),
                            "status": str(tr["status"] or "").strip().lower(),
                            "started_at": parse_iso_to_ms(tr["started_at"]),
                            "completed_at": parse_iso_to_ms(tr["completed_at"]),
                        }
            if "thread_items" in htables:
                # Detect unanswered Codex questions (e.g. request_user_input_async -> agentMessage with questions)
                q_candidates: dict[str, sqlite3.Row] = {}
                for idx in range(0, len(tids), 100):
                    chunk = tids[idx : idx + 100]
                    ph = ",".join("?" for _ in chunk)
                    q_rows = hcon.execute(
                        f"""
                        SELECT ti.thread_id, ti.turn_id, ti.item_id, ti.rollout_ordinal,
                               ti.created_at_ms, ti.item_json
                        FROM thread_items ti
                        INNER JOIN (
                            SELECT thread_id, MAX(rollout_ordinal) AS max_q_ord
                            FROM thread_items
                            WHERE thread_id IN ({ph})
                              AND item_type = 'agentMessage'
                              AND item_json LIKE '%"questions":%'
                              AND item_json NOT LIKE '%"questions":null%'
                              AND item_json NOT LIKE '%"questions": null%'
                            GROUP BY thread_id
                        ) latest_q
                        ON ti.thread_id = latest_q.thread_id
                           AND ti.rollout_ordinal = latest_q.max_q_ord
                        """,
                        chunk,
                    ).fetchall()
                    for qr in q_rows:
                        q_candidates[str(qr["thread_id"])] = qr

                if q_candidates:
                    q_tids = list(q_candidates.keys())
                    max_user_ord: dict[str, int] = {}
                    for idx in range(0, len(q_tids), 100):
                        chunk = q_tids[idx : idx + 100]
                        ph = ",".join("?" for _ in chunk)
                        for ur in hcon.execute(
                            f"""
                            SELECT thread_id, MAX(rollout_ordinal) AS max_u_ord
                            FROM thread_items
                            WHERE thread_id IN ({ph}) AND item_type = 'userMessage'
                            GROUP BY thread_id
                            """,
                            chunk,
                        ).fetchall():
                            max_user_ord[str(ur["thread_id"])] = int(ur["max_u_ord"] or 0)

                    for q_tid, qr in q_candidates.items():
                        q_ord = int(qr["rollout_ordinal"] or 0)
                        u_ord = max_user_ord.get(q_tid, -1)
                        if q_ord <= u_ord:
                            continue
                        # Ensure the question belongs to an active latest turn (not completed/aborted)
                        lt = latest_turns.get(q_tid)
                        if lt and lt.get("status") in ("completed", "failed", "interrupted"):
                            continue
                        q_turn_id = str(qr["turn_id"] or "")
                        if lt and lt.get("turn_id") and q_turn_id and lt["turn_id"] != q_turn_id:
                            continue
                        reason = ""
                        has_non_empty_questions = False
                        try:
                            jobj = json.loads(str(qr["item_json"] or "{}"))
                            qs = jobj.get("questions") if isinstance(jobj, dict) else None
                            if isinstance(qs, list) and len(qs) > 0:
                                has_non_empty_questions = True
                                first_q = qs[0]
                                if isinstance(first_q, dict):
                                    qtext = clean_text(
                                        str(first_q.get("title") or first_q.get("question") or "")
                                    )
                                    if qtext:
                                        reason = qtext[:MAX_SNIPPET_CHARS]
                                elif isinstance(first_q, str) and first_q.strip():
                                    reason = clean_text(first_q)[:MAX_SNIPPET_CHARS]
                                if not reason and isinstance(jobj, dict) and jobj.get("text"):
                                    reason = clean_text(str(jobj["text"]))[:MAX_SNIPPET_CHARS]
                        except Exception:
                            pass
                        if not has_non_empty_questions:
                            continue
                        pending_questions[q_tid] = {
                            "reason": reason or "等待你确认或回答问题",
                            "created_at_ms": parse_iso_to_ms(qr["created_at_ms"]),
                        }
        except Exception as exc:
            logger.debug("Codex live history DB read failed (%s): %s", hist_db, exc)
        finally:
            if hcon is not None:
                try:
                    hcon.close()
                except Exception:
                    pass

    # 5. Evaluate per-thread status and fold subagents into parent
    subagents_by_parent: dict[str, list[dict[str, Any]]] = {}
    parent_rows: list[tuple[sqlite3.Row, dict[str, Any]]] = []

    for row in threads_rows:
        tid = str(row["id"])
        updated_ms = int(
            row["updated_at_ms"] or parse_iso_to_ms(row["updated_at"]) or 0
        )
        created_ms = int(
            row["created_at_ms"] or parse_iso_to_ms(row["created_at"]) or updated_ms
        )
        rpath = str(row["rollout_path"] or "")
        rollout_mtime_ms = 0
        if rpath and os.path.isfile(rpath):
            try:
                rollout_mtime_ms = int(os.stat(rpath).st_mtime * 1000)
            except OSError:
                rollout_mtime_ms = 0

        turn_info = latest_turns.get(tid) or {}
        turn_status = str(turn_info.get("status") or "")
        turn_started_ms = int(turn_info.get("started_at") or 0)
        is_locked = tid in locked_thread_ids
        is_unread = (tid in unread_ids) and (now_ms - updated_ms <= unread_window_ms)

        liveness_ts = max(updated_ms, rollout_mtime_ms, turn_started_ms)
        raw_status = "idle"
        attention_type: str | None = None
        attention_reason = ""
        status_since = updated_ms

        in_progress_turn = (
            bool(turn_status)
            and turn_status not in ("completed", "failed", "interrupted")
        )
        actively_streaming = (
            is_locked
            and rollout_mtime_ms > 0
            and (-5_000 <= (now_ms - rollout_mtime_ms) <= 25_000)
        )

        # Priority: waiting (unanswered user question / plan approval) ALWAYS beats working!
        pq = pending_questions.get(tid)
        pq_ts = int(pq["created_at_ms"] or updated_ms) if pq else 0
        if pq and (pq_ts <= 0 or now_ms - pq_ts <= waiting_window_ms):
            raw_status = "waiting"
            attention_type = "question"
            attention_reason = str(pq["reason"] or "等待你确认或回答问题")
            status_since = pq_ts or updated_ms
        else:
            checked_rollout_wait = False
            if rpath and (
                in_progress_turn
                or actively_streaming
                or is_locked
                or is_unread
                or now_ms - updated_ms <= 6 * 3600 * 1000
            ):
                is_wait, wait_reason = _inspect_codex_rollout_waiting(rpath)
                if is_wait:
                    checked_rollout_wait = True
                    raw_status = "waiting"
                    attention_type = (
                        "plan_approval" if "方案" in wait_reason else "question"
                    )
                    attention_reason = wait_reason
                    status_since = max(updated_ms, rollout_mtime_ms)

            if not checked_rollout_wait and (in_progress_turn or actively_streaming):
                if now_ms - liveness_ts <= stale_working_ms:
                    raw_status = "working"
                    status_since = turn_started_ms or updated_ms or rollout_mtime_ms

        parent_id = _extract_codex_parent_id(row, spawn_parents)
        is_sub = bool(parent_id) or str(row["thread_source"] or "") == "subagent"
        if is_sub and parent_id:
            if raw_status in ("working", "waiting") or (
                now_ms - updated_ms <= stale_working_ms * 2
            ):
                subagents_by_parent.setdefault(parent_id, []).append(
                    {
                        "id": tid,
                        "name": clean_text(
                            str(row["agent_nickname"] or row["name"] or row["title"] or tid[:8])
                        )[:60],
                        "status": raw_status,
                        "summary": clean_text(str(row["preview"] or ""))[:140],
                        "updated_at": max(updated_ms, rollout_mtime_ms),
                    }
                )
            continue

        parent_rows.append(
            (
                row,
                {
                    "tid": tid,
                    "updated_ms": max(updated_ms, rollout_mtime_ms),
                    "created_ms": created_ms,
                    "raw_status": raw_status,
                    "has_unread": is_unread,
                    "attention_type": attention_type,
                    "attention_reason": attention_reason,
                    "status_since": int(status_since or updated_ms),
                },
            )
        )

    records: list[dict[str, Any]] = []
    for row, info in parent_rows:
        tid = info["tid"]
        subs = subagents_by_parent.get(tid, [])
        subs.sort(
            key=lambda x: (STATUS_PRIORITY.get(x["status"], 9), -int(x["updated_at"]))
        )
        has_active_sub = any(s["status"] in ("working", "waiting") for s in subs)
        if info["raw_status"] == "idle" and not info["has_unread"] and not has_active_sub:
            continue

        first_msg = clean_text(str(row["first_user_message"] or ""))[:MAX_SNIPPET_CHARS]
        preview = clean_text(str(row["preview"] or ""))[:MAX_SNIPPET_CHARS]
        title = clean_text(
            str(row["name"] or row["title"] or first_msg or preview or tid)
        )[:110]
        branch = str(row["git_branch"] or "").strip()
        branches = [branch] if branch and branch != "HEAD" else []
        prs = merge_prs(extract_prs_from_raw(f"{title} {first_msg} {preview}"))

        row_cwd = str(row["cwd"] or "")
        project_name = ""
        assigned_pid = codex_thread_project.get(tid, "")
        if assigned_pid and assigned_pid in codex_project_by_id:
            project_name = codex_project_by_id[assigned_pid]
        if not project_name and tid not in codex_projectless_ids:
            norm_row_cwd = _normalize_workspace_path(row_cwd)
            if norm_row_cwd and norm_row_cwd in codex_project_by_root:
                project_name = codex_project_by_root[norm_row_cwd]
        if not project_name and tid not in codex_projectless_ids:
            project_name = _derive_project_name_from_cwd(row_cwd)

        records.append(
            {
                "uid": f"{machine_id}:codex:{tid}",
                "session_id": tid,
                "tool": "codex",
                "tool_label": get_tool_label("codex"),
                "machine_id": machine_id,
                "machine_name": machine_name,
                "machine_type": machine_type,
                "title": title,
                "raw_status": info["raw_status"],
                "has_unread": info["has_unread"],
                "attention_type": info["attention_type"],
                "attention_reason": info["attention_reason"],
                "status_since": info["status_since"],
                "updated_at": info["updated_ms"],
                "created_at": info["created_ms"],
                "cwd": row_cwd,
                "project_name": project_name,
                "branches": branches,
                "prs": prs,
                "first_prompt": first_msg,
                "summary": preview,
                "deep_link": build_native_deep_link("codex", tid),
                "external_url": "",
                "runtime_kind": "desktop",
                "cli_tty": "",
                "cli_pid": None,
                "subagents": subs,
            }
        )
    return records


def _collect_cursor_live(
    *,
    gs_db: Path,
    machine_id: str,
    machine_name: str,
    machine_type: str,
    now_ms: int,
    stale_working_ms: int,
    unread_window_ms: int,
    waiting_window_ms: int,
) -> list[dict[str, Any]]:
    if not gs_db.exists():
        return []

    con: sqlite3.Connection | None = None
    try:
        con = connect_sqlite_ro(gs_db)
        tables = {
            str(r[0])
            for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "composerHeaders" not in tables:
            return []

        cutoff_ms = now_ms - max(waiting_window_ms, unread_window_ms)
        header_rows = con.execute(
            """
            SELECT composerId, createdAt, lastUpdatedAt, isArchived, isSubagent, value
            FROM composerHeaders
            WHERE COALESCE(isArchived, 0) = 0
              AND COALESCE(lastUpdatedAt, createdAt, 0) >= ?
            ORDER BY COALESCE(lastUpdatedAt, createdAt, 0) DESC
            LIMIT 200
            """,
            (cutoff_ms,),
        ).fetchall()
        if not header_rows:
            return []

        # Fetch composerData KV ONLY for these recent unarchived rows
        kv_map: dict[str, dict[str, Any]] = {}
        if "cursorDiskKV" in tables:
            keys = [f"composerData:{r[0]}" for r in header_rows if r[0]]
            for idx in range(0, len(keys), 100):
                chunk = keys[idx : idx + 100]
                ph = ",".join("?" for _ in chunk)
                for k, v in con.execute(
                    f"SELECT key, value FROM cursorDiskKV WHERE key IN ({ph})",
                    chunk,
                ).fetchall():
                    if not isinstance(v, (str, bytes)):
                        continue
                    try:
                        parsed = json.loads(
                            v if isinstance(v, str) else v.decode("utf-8", "ignore")
                        )
                        if isinstance(parsed, dict):
                            cid = str(k).removeprefix("composerData:")
                            kv_map[cid] = parsed
                    except Exception:
                        continue
    except Exception as exc:
        logger.debug("Cursor live DB read failed (%s): %s", gs_db, exc)
        return []
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass

    subagents_by_parent: dict[str, list[dict[str, Any]]] = {}
    candidates: list[dict[str, Any]] = []

    for cid_raw, cat_raw, uat_raw, archived_raw, is_sub_raw, val_raw in header_rows:
        cid = str(cid_raw or "").strip()
        if not cid or archived_raw:
            continue
        hdr: dict[str, Any] = {}
        if isinstance(val_raw, (str, bytes)):
            try:
                parsed = json.loads(
                    val_raw
                    if isinstance(val_raw, str)
                    else val_raw.decode("utf-8", "ignore")
                )
                if isinstance(parsed, dict):
                    hdr = parsed
            except Exception:
                hdr = {}
        kv = kv_map.get(cid) or {}
        if hdr.get("isArchived") or kv.get("isArchived") or hdr.get("isDraft"):
            continue

        updated_ms = max(
            parse_iso_to_ms(uat_raw),
            parse_iso_to_ms(hdr.get("lastUpdatedAt")),
            parse_iso_to_ms(kv.get("lastUpdatedAt")),
        )
        created_ms = (
            parse_iso_to_ms(cat_raw)
            or parse_iso_to_ms(hdr.get("createdAt"))
            or updated_ms
        )

        has_blocking = bool(hdr.get("hasBlockingPendingActions"))
        has_pending_plan = bool(hdr.get("hasPendingPlan"))
        has_unread = bool(
            hdr.get("hasUnreadMessages") or kv.get("hasUnreadMessages")
        ) and (now_ms - updated_ms <= unread_window_ms)

        kv_status = str(kv.get("status") or hdr.get("status") or "").strip().lower()
        gen_bubbles = kv.get("generatingBubbleIds")
        is_generating = (
            kv_status in ("running", "streaming", "generating", "in_progress")
            or (isinstance(gen_bubbles, list) and len(gen_bubbles) > 0)
        )

        raw_status = "idle"
        attention_type: str | None = None
        attention_reason = ""

        if has_blocking:
            raw_status = "waiting"
            attention_type = "permission"
            attention_reason = "等待确认操作或工具执行"
        elif has_pending_plan:
            raw_status = "waiting"
            attention_type = "plan_approval"
            attention_reason = "等待确认执行方案"
        elif is_generating and (now_ms - updated_ms <= stale_working_ms):
            raw_status = "working"

        parent_id = str(
            hdr.get("subagentParentId") or kv.get("subagentParentId") or ""
        ).strip()
        if is_sub_raw or parent_id:
            if parent_id and (
                raw_status in ("working", "waiting")
                or (now_ms - updated_ms <= stale_working_ms * 2)
            ):
                subagents_by_parent.setdefault(parent_id, []).append(
                    {
                        "id": cid,
                        "name": clean_text(str(hdr.get("name") or cid[:8]))[:60],
                        "status": raw_status,
                        "summary": clean_text(str(hdr.get("subtitle") or ""))[:140],
                        "updated_at": updated_ms,
                    }
                )
            continue

        title = clean_text(
            str(hdr.get("name") or kv.get("name") or hdr.get("subtitle") or cid)
        )[:110]
        summary = clean_text(str(hdr.get("subtitle") or kv.get("subtitle") or ""))[
            :MAX_SNIPPET_CHARS
        ]
        first_prompt = clean_text(str(kv.get("text") or ""))[:MAX_SNIPPET_CHARS]

        cwd = ""
        wi = hdr.get("workspaceIdentifier") or kv.get("workspaceIdentifier")
        if isinstance(wi, dict):
            uri_obj = wi.get("uri")
            if isinstance(uri_obj, dict):
                fsp = str(uri_obj.get("fsPath") or uri_obj.get("path") or "").strip()
                if fsp and os.path.isabs(fsp):
                    cwd = fsp
        branches: set[str] = set()
        for bk in ("activeBranch", "gitBranch", "branch", "createdOnBranch"):
            bv = str(hdr.get(bk) or kv.get(bk) or "").strip()
            if bv and bv != "HEAD":
                branches.add(bv)
        tracked_repos = hdr.get("trackedGitRepos") or kv.get("trackedGitRepos")
        if isinstance(tracked_repos, list):
            for ri in tracked_repos:
                if not isinstance(ri, dict):
                    continue
                if not cwd and isinstance(ri.get("repoPath"), str):
                    cwd = ri["repoPath"]
                for bi in ri.get("branches") or []:
                    if isinstance(bi, str) and bi.strip() and bi != "HEAD":
                        branches.add(bi.strip())

        prs = merge_prs(extract_prs_from_raw(f"{title} {first_prompt} {summary}"))
        candidates.append(
            {
                "uid": f"{machine_id}:cursor:{cid}",
                "session_id": cid,
                "tool": "cursor",
                "tool_label": get_tool_label("cursor"),
                "machine_id": machine_id,
                "machine_name": machine_name,
                "machine_type": machine_type,
                "title": title,
                "raw_status": raw_status,
                "has_unread": has_unread,
                "attention_type": attention_type,
                "attention_reason": attention_reason,
                "status_since": updated_ms,
                "updated_at": updated_ms,
                "created_at": created_ms,
                "cwd": cwd,
                "project_name": _derive_project_name_from_cwd(cwd),
                "branches": sorted(branches),
                "prs": prs,
                "first_prompt": first_prompt,
                "summary": summary,
                "deep_link": build_native_deep_link("cursor", cid),
                "external_url": "",
                "runtime_kind": "desktop",
                "cli_tty": "",
                "cli_pid": None,
                "subagents": [],
            }
        )

    records: list[dict[str, Any]] = []
    for rec in candidates:
        subs = subagents_by_parent.get(rec["session_id"], [])
        subs.sort(
            key=lambda x: (STATUS_PRIORITY.get(x["status"], 9), -int(x["updated_at"]))
        )
        rec["subagents"] = subs
        has_active_sub = any(s["status"] in ("working", "waiting") for s in subs)
        if rec["raw_status"] == "idle" and not rec["has_unread"] and not has_active_sub:
            continue
        records.append(rec)
    return records


def _extract_antigravity_cwd(workspace_uris_raw: str) -> str:
    if not workspace_uris_raw:
        return ""
    try:
        from urllib.parse import unquote, urlparse

        uris = json.loads(workspace_uris_raw)
        if isinstance(uris, list):
            for u in uris:
                if isinstance(u, str) and u.startswith("file://"):
                    p = unquote(urlparse(u).path)
                    if p:
                        return p
    except Exception:
        pass
    return ""


def _classify_antigravity_status(
    status_str: str,
    *,
    not_fully_idle: bool,
    presence_locked: bool,
    updated_ms: int,
    now_ms: int,
    stale_working_ms: int,
) -> tuple[str, str | None, str]:
    up = str(status_str or "").strip().upper()
    norm = up
    for prefix in ("CASCADE_RUN_STATUS_", "RUN_STATUS_", "STATUS_"):
        if norm.startswith(prefix):
            norm = norm[len(prefix) :]
            break
    if norm in ("", "IDLE", "DONE", "COMPLETED", "STOPPED", "CANCELED", "CANCELLED"):
        if not_fully_idle and (presence_locked or (now_ms - updated_ms <= stale_working_ms)):
            return "working", None, ""
        return "idle", None, ""
    if any(tok in norm for tok in ("WAIT", "CONFIRM", "APPROV", "INPUT", "BLOCK", "PLAN")):
        return "waiting", "decision", "等待你的确认或输入"
    if any(
        tok in norm for tok in ("RUN", "WORK", "EXEC", "STREAM", "ACTIVE", "THINK", "GENERAT")
    ) or not_fully_idle:
        if presence_locked or (now_ms - updated_ms <= stale_working_ms):
            return "working", None, ""
    return "idle", None, ""


def _antigravity_last_view_ms(db_path: Path, cid: str) -> int:
    """Read the same conversation's native view receipt, never its transcript."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", cid):
        return 0
    path = db_path.parent / "annotations" / f"{cid}.pbtxt"
    try:
        with path.open("rb") as f:
            data = f.read(16_385)
    except OSError:
        return 0
    if len(data) > 16_384:
        return 0
    # Ignore quoted title text (including escapes) before looking for a field.
    fields = re.sub(rb'"(?:\\.|[^"\\])*"', b'""', data)
    stamp = re.search(rb"\blast_user_view_time\s*:\s*\{([^{}]*)\}", fields)
    if not stamp:
        return 0
    seconds = re.fullmatch(rb"\s*seconds\s*:\s*(\d{1,12})(?:\s+nanos\s*:\s*(\d{1,9}))?\s*", stamp[1])
    if not seconds:
        return 0
    return int(seconds[1]) * 1000 + int(seconds[2] or 0) // 1_000_000


def _collect_antigravity_live(
    *,
    db_paths: tuple[Path, ...],
    presence_dir: Path,
    edge_prev: dict[str, tuple[str, int, int]],
    edge_unread: dict[str, int],
    machine_id: str,
    machine_name: str,
    machine_type: str,
    now_ms: int,
    stale_working_ms: int,
    unread_window_ms: int,
    waiting_window_ms: int,
) -> list[dict[str, Any]]:
    locked_cids: set[str] = set()
    if presence_dir.is_dir():
        try:
            for lf in presence_dir.glob("*.lock"):
                if lf.name.startswith("."):
                    continue
                if _is_file_flock_held(lf):
                    locked_cids.add(lf.stem)
        except OSError:
            pass

    seen_ids: set[str] = set()
    subagents_by_parent: dict[str, list[dict[str, Any]]] = {}
    parent_candidates: list[dict[str, Any]] = []

    for db_path in db_paths:
        if not db_path.exists():
            continue
        con: sqlite3.Connection | None = None
        try:
            con = connect_sqlite_ro(db_path)
            con.row_factory = sqlite3.Row
            cols = {
                str(c[1])
                for c in con.execute(
                    "PRAGMA table_info(conversation_summaries)"
                ).fetchall()
            }
            if not cols:
                continue
            sel = [
                "conversation_id",
                "title",
                "preview",
                "workspace_uris",
                "last_modified_time",
                "status" if "status" in cols else "'' AS status",
                "not_fully_idle" if "not_fully_idle" in cols else "0 AS not_fully_idle",
                "killed" if "killed" in cols else "0 AS killed",
                "last_user_input_time"
                if "last_user_input_time" in cols
                else "'' AS last_user_input_time",
                "parent_conversation_id"
                if "parent_conversation_id" in cols
                else "'' AS parent_conversation_id",
                "agent_name" if "agent_name" in cols else "'' AS agent_name",
            ]
            rows = con.execute(
                f"""
                SELECT {", ".join(sel)}
                FROM conversation_summaries
                WHERE COALESCE(killed, 0) = 0
                ORDER BY last_modified_time DESC
                LIMIT 200
                """
            ).fetchall()
        except Exception as exc:
            logger.debug("Antigravity live DB read failed (%s): %s", db_path, exc)
            continue
        finally:
            if con is not None:
                try:
                    con.close()
                except Exception:
                    pass

        for row in rows:
            cid = str(row["conversation_id"] or "").strip()
            if not cid or cid in seen_ids:
                continue
            seen_ids.add(cid)

            updated_ms = parse_iso_to_ms(row["last_modified_time"])
            last_user_ms = parse_iso_to_ms(row["last_user_input_time"])
            if updated_ms > 0 and (
                now_ms - updated_ms > max(waiting_window_ms, unread_window_ms)
            ) and cid not in locked_cids and not row["not_fully_idle"]:
                continue

            raw_status, attention_type, attention_reason = _classify_antigravity_status(
                str(row["status"] or ""),
                not_fully_idle=bool(row["not_fully_idle"]),
                presence_locked=(cid in locked_cids),
                updated_ms=updated_ms,
                now_ms=now_ms,
                stale_working_ms=stale_working_ms,
            )

            uid = f"{machine_id}:antigravity:{cid}"
            prev_entry = edge_prev.get(uid)
            edge_prev[uid] = (raw_status, updated_ms, last_user_ms)

            if raw_status in ("working", "waiting"):
                edge_unread.pop(uid, None)
            elif prev_entry is not None and prev_entry[0] in ("working", "waiting"):
                # Prefer the client's completion update: a native view can happen
                # after completion but before Hub observes this transition.
                edge_unread[uid] = updated_ms if updated_ms > prev_entry[1] else now_ms

            has_unread = False
            unread_ts = edge_unread.get(uid)
            if unread_ts is not None:
                if (
                    last_user_ms > unread_ts
                    or now_ms - unread_ts > unread_window_ms
                    or _antigravity_last_view_ms(db_path, cid) >= max(unread_ts, updated_ms)
                ):
                    edge_unread.pop(uid, None)
                    unread_ts = None
                else:
                    has_unread = True

            parent_id = str(row["parent_conversation_id"] or "").strip()
            title = clean_text(str(row["title"] or row["preview"] or cid))[:110]
            summary = clean_text(str(row["preview"] or ""))[:MAX_SNIPPET_CHARS]
            if parent_id:
                if raw_status in ("working", "waiting") or (
                    now_ms - updated_ms <= stale_working_ms * 2
                ):
                    subagents_by_parent.setdefault(parent_id, []).append(
                        {
                            "id": cid,
                            "name": clean_text(
                                str(row["agent_name"] or title or cid[:8])
                            )[:60],
                            "status": raw_status,
                            "summary": summary[:140],
                            "updated_at": updated_ms,
                        }
                    )
                continue

            ag_cwd = _extract_antigravity_cwd(str(row["workspace_uris"] or ""))
            parent_candidates.append(
                {
                    "uid": uid,
                    "session_id": cid,
                    "tool": "antigravity",
                    "tool_label": get_tool_label("antigravity"),
                    "machine_id": machine_id,
                    "machine_name": machine_name,
                    "machine_type": machine_type,
                    "title": title,
                    "raw_status": raw_status,
                    "has_unread": has_unread,
                    "attention_type": attention_type,
                    "attention_reason": attention_reason,
                    "status_since": int(unread_ts or updated_ms),
                    "updated_at": updated_ms,
                    "created_at": updated_ms,
                    "cwd": ag_cwd,
                    "project_name": _derive_project_name_from_cwd(ag_cwd),
                    "branches": [],
                    "prs": merge_prs(extract_prs_from_raw(f"{title} {summary}")),
                    "first_prompt": "",
                    "summary": summary,
                    "deep_link": "",
                    "external_url": "",
                    "runtime_kind": "desktop",
                    "cli_tty": "",
                    "cli_pid": None,
                    "subagents": [],
                }
            )

    records: list[dict[str, Any]] = []
    for rec in parent_candidates:
        subs = subagents_by_parent.get(rec["session_id"], [])
        subs.sort(
            key=lambda x: (STATUS_PRIORITY.get(x["status"], 9), -int(x["updated_at"]))
        )
        rec["subagents"] = subs
        has_active_sub = any(s["status"] in ("working", "waiting") for s in subs)
        if rec["raw_status"] == "idle" and not rec["has_unread"] and not has_active_sub:
            continue
        records.append(rec)
    return records


def _default_ps_snapshot() -> list[tuple[int, int, str, str]]:
    """Return `(pid, ppid, tty, command)` rows from `/bin/ps` strictly read-only."""
    try:
        out = subprocess.check_output(
            ["/bin/ps", "-axo", "pid=,ppid=,tty=,command="],
            text=True,
            timeout=2,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        return []
    rows: list[tuple[int, int, str, str]] = []
    for line in out.splitlines():
        s = line.strip()
        if not s:
            continue
        parts = s.split(None, 3)
        if len(parts) < 4:
            continue
        try:
            rows.append((int(parts[0]), int(parts[1]), parts[2], parts[3]))
        except ValueError:
            continue
    return rows


def _resolve_pids_cwd(pids: list[int]) -> dict[int, str]:
    """Batch-resolve process CWDs via one read-only `lsof` call."""
    if not pids:
        return {}
    pid_arg = ",".join(str(p) for p in pids)
    try:
        out = subprocess.check_output(
            ["/usr/sbin/lsof", "-a", "-p", pid_arg, "-d", "cwd", "-Fn"],
            text=True,
            timeout=2,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        return {}
    result: dict[int, str] = {}
    cur_pid: int | None = None
    for line in out.splitlines():
        if line.startswith("p"):
            try:
                cur_pid = int(line[1:])
            except ValueError:
                cur_pid = None
        elif line.startswith("n") and cur_pid is not None:
            path = line[1:].strip()
            if path and os.path.isabs(path):
                result[cur_pid] = path
    return result


def _classify_terminal_command(cmd: str) -> str:
    """Identify host terminal emulator or multiplexer from a process command line."""
    raw = str(cmd or "").strip()
    if not raw:
        return ""
    argv0 = raw.split(None, 1)[0]
    base = os.path.basename(argv0).lower().lstrip("-")
    low = raw.lower()
    if base == "tmux" or base.startswith("tmux:") or "/tmux " in low or low.endswith("/tmux"):
        return "tmux"
    if (
        "/iterm.app/" in low
        or "/iterm2.app/" in low
        or "itermserver" in base
        or base == "iterm2"
    ):
        return "iTerm2"
    if "/terminal.app/contents/macos/terminal" in low or "/utilities/terminal.app/" in low:
        return "Terminal"
    if "/ghostty.app/" in low or base == "ghostty":
        return "Ghostty"
    if "/warp.app/" in low or "dev.warp" in low:
        return "Warp"
    if "/wezterm.app/" in low or base in ("wezterm-gui", "wezterm-mux-server", "wezterm"):
        return "WezTerm"
    if "/kitty.app/" in low or base == "kitty":
        return "Kitty"
    if "/alacritty.app/" in low or base == "alacritty":
        return "Alacritty"
    return ""


def _detect_cli_host_terminal(
    pid: int,
    proc_map: dict[int, tuple[int, str, str]],
) -> str:
    """Walk parent PIDs in the already-fetched ps snapshot (100% read-only) to find host terminal."""
    cur = pid
    visited: set[int] = set()
    for _ in range(24):
        if cur <= 1 or cur in visited:
            break
        visited.add(cur)
        entry = proc_map.get(cur)
        if entry is None:
            break
        ppid, _tty, cmd = entry
        if cur != pid:
            term = _classify_terminal_command(cmd)
            if term:
                return term
        cur = ppid
    return ""


def _collect_cli_terminal_live(
    *,
    ps_provider: Callable[[], list[tuple[int, int, str, str]]],
    cwd_resolver: Callable[[list[int]], dict[int, str]],
    machine_id: str,
    machine_name: str,
    machine_type: str,
    now_ms: int,
    disabled_tools: set[str],
    prev_cli_state: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Detect active CLI terminal agent sessions (strictly those attached to a real TTY)."""
    procs = ps_provider()
    proc_map: dict[int, tuple[int, str, str]] = {
        pid: (ppid, tty, cmd) for pid, ppid, tty, cmd in procs
    }
    matched: list[tuple[int, str, str, str]] = []
    for pid, _ppid, tty, cmd in procs:
        if tty in ("??", "?", "-", ""):
            continue
        argv0 = cmd.split(None, 1)[0] if cmd else ""
        base = os.path.basename(argv0).lower()
        tool_id = _CLI_BINARY_TO_TOOL.get(base)
        if not tool_id or tool_id in disabled_tools:
            continue
        # Skip sub-commands that are clearly non-interactive helpers
        if " --version" in cmd or " --help" in cmd:
            continue
        matched.append((pid, tty, tool_id, cmd))

    if not matched:
        if prev_cli_state is not None:
            prev_cli_state.clear()
        return []

    cwds = cwd_resolver([m[0] for m in matched])
    records: list[dict[str, Any]] = []
    next_state: dict[str, dict[str, Any]] = {}
    for pid, tty, tool_id, cmd in matched:
        cwd = cwds.get(pid, "")
        folder = os.path.basename(cwd.rstrip("/")) if cwd else tty
        tty_path = tty if tty.startswith("/dev/") else f"/dev/{tty}"
        host_terminal = _detect_cli_host_terminal(pid, proc_map)
        sid = f"cli-{tty.replace('/', '_')}-{pid}"
        uid = f"{machine_id}:{tool_id}:{sid}"
        sig = (cwd, host_terminal, cmd)
        prev = prev_cli_state.get(uid) if prev_cli_state is not None else None
        if prev is not None:
            created_at = int(prev.get("created_at") or now_ms)
            if prev.get("sig") == sig:
                status_since = int(prev.get("status_since") or created_at)
                updated_at = int(prev.get("updated_at") or created_at)
            else:
                status_since = now_ms
                updated_at = now_ms
        else:
            created_at = now_ms
            status_since = now_ms
            updated_at = now_ms
        next_state[uid] = {
            "sig": sig,
            "created_at": created_at,
            "status_since": status_since,
            "updated_at": updated_at,
        }
        title = (
            f"{folder}（{host_terminal} · {tty}）"
            if host_terminal
            else f"{folder}（终端 CLI · {tty}）"
        )
        summary = (
            f"正在 {host_terminal} ({tty}) 中运行的 CLI 会话"
            if host_terminal
            else f"正在终端 {tty} 中运行的 CLI 会话"
        )
        records.append(
            {
                "uid": uid,
                "session_id": sid,
                "tool": tool_id,
                "tool_label": get_tool_label(tool_id),
                "machine_id": machine_id,
                "machine_name": machine_name,
                "machine_type": machine_type,
                "title": title,
                "raw_status": "working",
                "has_unread": False,
                "attention_type": None,
                "attention_reason": "",
                "status_since": status_since,
                "updated_at": updated_at,
                "created_at": created_at,
                "cwd": cwd,
                "project_name": _derive_project_name_from_cwd(cwd),
                "branches": [],
                "prs": [],
                "first_prompt": "",
                "summary": summary,
                "deep_link": "",
                "external_url": "",
                "runtime_kind": "cli",
                "cli_tty": tty_path,
                "cli_pid": pid,
                "cli_terminal": host_terminal,
                "subagents": [],
            }
        )
    if prev_cli_state is not None:
        prev_cli_state.clear()
        prev_cli_state.update(next_state)
    return records


def _apply_subagent_rollup(rec: dict[str, Any]) -> dict[str, Any]:
    """Fold subagent statuses into the parent record (waiting > working > idle)."""
    subs = rec.get("subagents") or []
    waiting_subs = [s for s in subs if s.get("status") == "waiting"]
    working_subs = [s for s in subs if s.get("status") == "working"]

    rec["active_subagent_count"] = len(working_subs) + len(waiting_subs)
    rec["waiting_subagent_count"] = len(waiting_subs)

    if waiting_subs:
        rec["waiting_dismissible_on_read"] = False
        if rec.get("raw_status") != "waiting":
            rec["raw_status"] = "waiting"
            rec["attention_type"] = "subagent"
            lead = waiting_subs[0]
            detail = lead.get("summary") or lead.get("name") or "子任务"
            rec["attention_reason"] = f"子任务等待确认：{detail}"[:MAX_SNIPPET_CHARS]
            rec["status_since"] = max(
                int(rec.get("status_since") or 0), int(lead.get("updated_at") or 0)
            )
    elif working_subs and rec.get("raw_status") == "idle":
        rec["raw_status"] = "working"
        rec["status_since"] = max(
            int(rec.get("status_since") or 0),
            max(int(s.get("updated_at") or 0) for s in working_subs),
        )
    return rec


_SYSTEM_REMINDER_RE = re.compile(r"<system-reminder>[\s\S]*?</system-reminder>", re.IGNORECASE)
_XML_WRAPPER_TAG_RE = re.compile(r"</?(?:pasted_content|user_request|attached_files|context_summary|additional_metadata|tool_result)[^>]*>", re.IGNORECASE)
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((?:https?://|file://|/)[^)]+\)")
_MD_NOISE_RE = re.compile(r"(?:^|\s)#{1,6}\s+|\*\*|__|``?")


def _sanitize_live_text(raw: str) -> str:
    """Strip internal XML tags and noisy markdown syntax for crisp card/notification previews."""
    text = str(raw or "")
    if not text:
        return ""
    text = _SYSTEM_REMINDER_RE.sub(" ", text)
    text = _XML_WRAPPER_TAG_RE.sub(" ", text)
    text = _MD_LINK_RE.sub(r"\1", text)
    text = _MD_NOISE_RE.sub(" ", text)
    return clean_text(text)


def _finalize_effective_status(
    rec: dict[str, Any],
    *,
    merged_done_marks: dict[str, int],
    merged_read_acks: dict[str, int],
) -> dict[str, Any] | None:
    """Apply cross-machine done watermarks and optimistic read acks to compute display status."""
    uid = str(rec.get("uid") or "")
    updated_at = int(rec.get("updated_at") or 0)
    status_since = int(rec.get("status_since") or updated_at)
    raw_status = str(rec.get("raw_status") or "idle")
    has_unread = bool(rec.get("has_unread"))

    done_ts = merged_done_marks.get(uid)
    if done_ts is not None:
        # Auto-revive if a genuinely newer turn occurred after done_ts
        is_revived_working = raw_status == "working" and status_since > done_ts
        if not is_revived_working and updated_at <= done_ts:
            return None

    effective_rec = rec
    ack_ts = merged_read_acks.get(uid)
    if ack_ts is not None and updated_at <= ack_ts:
        has_unread = False
        if raw_status == "waiting" and bool(rec.get("waiting_dismissible_on_read")):
            effective_rec = dict(rec)
            effective_rec["raw_status"] = "idle"
            effective_rec["attention_type"] = None
            effective_rec["attention_reason"] = ""
            effective_rec["waiting_dismissible_on_read"] = False
            _apply_subagent_rollup(effective_rec)
            raw_status = str(effective_rec.get("raw_status") or "idle")

    if raw_status == "waiting":
        eff_status = "waiting"
    elif raw_status == "working":
        eff_status = "working"
    elif has_unread:
        eff_status = "unread"
    else:
        return None

    out = dict(effective_rec)
    out["status"] = eff_status
    out["has_unread"] = has_unread
    if out.get("title"):
        cleaned_title = _sanitize_live_text(str(out["title"]))[:110]
        if cleaned_title:
            out["title"] = cleaned_title
    if out.get("summary"):
        out["summary"] = _sanitize_live_text(str(out["summary"]))[:MAX_SNIPPET_CHARS]
    if out.get("first_prompt"):
        out["first_prompt"] = _sanitize_live_text(str(out["first_prompt"]))[:MAX_SNIPPET_CHARS]
    if out.get("attention_reason"):
        out["attention_reason"] = _sanitize_live_text(str(out["attention_reason"]))[:MAX_SNIPPET_CHARS]
    if "project_name" in out:
        out["project_name"] = _sanitize_live_text(str(out.get("project_name") or ""))[:48]
    else:
        out["project_name"] = _derive_project_name_from_cwd(str(out.get("cwd") or ""))
    return out


class LiveMonitor:
    """Zero-intrusion, read-only multi-agent live workbench monitor with iCloud hot-shard sync."""

    def __init__(
        self,
        *,
        paths: HubPaths | None = None,
        local_only: bool = False,
        collector_paths: LiveCollectorPaths | None = None,
        now_ms_fn: Callable[[], int] | None = None,
        ps_provider: Callable[[], list[tuple[int, int, str, str]]] | None = None,
        cwd_resolver: Callable[[list[int]], dict[int, str]] | None = None,
        known_machines_provider: Callable[[], list[dict[str, Any]]] | None = None,
        stale_working_ms: int = STALE_WORKING_MS,
        unread_window_ms: int = UNREAD_WINDOW_MS,
        waiting_window_ms: int = WAITING_WINDOW_MS,
        live_shard_heartbeat_ms: int = LIVE_SHARD_HEARTBEAT_MS,
    ) -> None:
        self.paths = paths or get_default_paths()
        self.local_only = bool(local_only)
        self.collector_paths = collector_paths or LiveCollectorPaths.defaults()
        self._custom_clock = now_ms_fn is not None
        self._now_ms_fn = now_ms_fn or (lambda: int(time.time() * 1000))
        self._ps_provider = ps_provider or _default_ps_snapshot
        self._cwd_resolver = cwd_resolver or _resolve_pids_cwd
        self._known_machines_provider = known_machines_provider
        self.stale_working_ms = int(stale_working_ms)
        self.unread_window_ms = int(unread_window_ms)
        self.waiting_window_ms = int(waiting_window_ms)
        self.live_shard_heartbeat_ms = max(1_000, int(live_shard_heartbeat_ms))

        self._mirror = ICloudSyncMirror(self.paths, local_only=self.local_only)
        self._cond = threading.Condition(threading.RLock())
        self._revision = 0
        self._local_revision = 0
        self._snapshot_digest = ""
        self._snapshot: dict[str, Any] = {}
        self._local_peer_shard: dict[str, Any] = {}
        self._local_sessions_by_uid: dict[str, dict[str, Any]] = {}
        self._all_sessions_by_uid: dict[str, dict[str, Any]] = {}
        self._last_refresh_mono = 0.0
        self._last_icloud_mirror_mono = 0.0
        self._last_live_shard_digest = ""
        self._last_live_shard_write_ms = 0

        # Optional Phase 2 LAN Peer hooks (injected by HubHTTPServer / tests)
        self._lan_peers_provider: Callable[[], dict[str, dict[str, Any]]] | None = None
        self._lan_ack_broadcaster: Callable[[str, str, int], None] | None = None

        # Edge-triggered tracking for tools without native read timestamps (e.g., Antigravity)
        self._ag_edge_prev: dict[str, tuple[str, int, int]] = {}
        self._ag_edge_unread: dict[str, int] = {}
        # Stable process-instance timestamps for CLI agents across unchanged polls
        self._cli_proc_state: dict[str, dict[str, Any]] = {}

        # Local persisted done_marks & read_acks: uid -> {"ts": watermark_ms, "at": recorded_ms}
        self._done_marks: dict[str, dict[str, int]] = {}
        self._read_acks: dict[str, dict[str, int]] = {}
        self._load_live_state()

    def set_lan_peer_hooks(
        self,
        *,
        remote_shards_provider: Callable[[], dict[str, dict[str, Any]]] | None = None,
        ack_broadcaster: Callable[[str, str, int], None] | None = None,
    ) -> None:
        with self._cond:
            self._lan_peers_provider = remote_shards_provider
            self._lan_ack_broadcaster = ack_broadcaster

    def _now_ms(self) -> int:
        return int(self._now_ms_fn())

    def _get_machine_info(self) -> dict[str, Any]:
        return get_machine_info(machine_file=self.paths.machine_file)

    def _get_preferences(self) -> dict[str, Any]:
        return get_preferences(preferences_file=self.paths.preferences_file)

    def _load_live_state(self) -> None:
        state_file = self.paths.live_state_file
        if not state_file.is_file():
            return
        try:
            raw = json.loads(state_file.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return
            for target_attr, key in (
                ("_done_marks", "done_marks"),
                ("_read_acks", "read_acks"),
            ):
                bucket = raw.get(key)
                if not isinstance(bucket, dict):
                    continue
                parsed: dict[str, dict[str, int]] = {}
                for uid, val in bucket.items():
                    if isinstance(val, dict):
                        ts = int(val.get("ts") or 0)
                        at = int(val.get("at") or ts)
                        if ts > 0:
                            parsed[str(uid)] = {"ts": ts, "at": at}
                    elif isinstance(val, (int, float)) and val > 0:
                        parsed[str(uid)] = {"ts": int(val), "at": int(val)}
                setattr(self, target_attr, parsed)
        except Exception as exc:
            logger.debug("Failed to load live_state.json: %s", exc)

    def _save_live_state(self) -> None:
        now = self._now_ms()
        cutoff = now - ACK_RETENTION_MS
        self._done_marks = {
            uid: v
            for uid, v in self._done_marks.items()
            if int(v.get("at") or 0) >= cutoff
        }
        self._read_acks = {
            uid: v
            for uid, v in self._read_acks.items()
            if int(v.get("at") or 0) >= cutoff
        }
        payload = {
            "version": 1,
            "done_marks": self._done_marks,
            "read_acks": self._read_acks,
        }
        blob = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        atomic_write_bytes(self.paths.live_state_file, blob)

    def _flat_watermarks(self, mapping: dict[str, dict[str, int]]) -> dict[str, int]:
        return {uid: int(v.get("ts") or 0) for uid, v in mapping.items() if int(v.get("ts") or 0) > 0}

    def _collect_local_raw_sessions(
        self,
        minfo: dict[str, Any],
        disabled_tools: set[str],
        now_ms: int,
    ) -> list[dict[str, Any]]:
        mid = str(minfo["machine_id"])
        mname = str(minfo["machine_name"])
        mtype = str(minfo.get("machine_type") or "mac")
        cp = self.collector_paths

        raw_sessions: list[dict[str, Any]] = []

        if "claude-magpie" not in disabled_tools:
            raw_sessions.extend(
                _collect_claude_family_live(
                    tool_id="claude-magpie",
                    sessions_root=cp.claude_magpie_sessions_root,
                    projects_root=cp.claude_magpie_projects_root,
                    machine_id=mid,
                    machine_name=mname,
                    machine_type=mtype,
                    now_ms=now_ms,
                    stale_working_ms=self.stale_working_ms,
                    unread_window_ms=self.unread_window_ms,
                    waiting_window_ms=self.waiting_window_ms,
                    custom_clock=self._custom_clock,
                )
            )
        if "claude-desktop" not in disabled_tools:
            raw_sessions.extend(
                _collect_claude_family_live(
                    tool_id="claude-desktop",
                    sessions_root=cp.claude_desktop_sessions_root,
                    projects_root=cp.claude_desktop_projects_root,
                    machine_id=mid,
                    machine_name=mname,
                    machine_type=mtype,
                    now_ms=now_ms,
                    stale_working_ms=self.stale_working_ms,
                    unread_window_ms=self.unread_window_ms,
                    waiting_window_ms=self.waiting_window_ms,
                    custom_clock=self._custom_clock,
                )
            )
        if "codex" not in disabled_tools:
            raw_sessions.extend(
                _collect_codex_live(
                    state_db=cp.codex_state_db,
                    hist_db=cp.codex_hist_db,
                    global_state_path=cp.codex_global_state,
                    locks_dir=cp.codex_locks_dir,
                    machine_id=mid,
                    machine_name=mname,
                    machine_type=mtype,
                    now_ms=now_ms,
                    stale_working_ms=self.stale_working_ms,
                    unread_window_ms=self.unread_window_ms,
                    waiting_window_ms=self.waiting_window_ms,
                )
            )
        if "cursor" not in disabled_tools:
            raw_sessions.extend(
                _collect_cursor_live(
                    gs_db=cp.cursor_gs_db,
                    machine_id=mid,
                    machine_name=mname,
                    machine_type=mtype,
                    now_ms=now_ms,
                    stale_working_ms=self.stale_working_ms,
                    unread_window_ms=self.unread_window_ms,
                    waiting_window_ms=self.waiting_window_ms,
                )
            )
        if "antigravity" not in disabled_tools:
            raw_sessions.extend(
                _collect_antigravity_live(
                    db_paths=cp.antigravity_dbs,
                    presence_dir=cp.antigravity_presence_dir,
                    edge_prev=self._ag_edge_prev,
                    edge_unread=self._ag_edge_unread,
                    machine_id=mid,
                    machine_name=mname,
                    machine_type=mtype,
                    now_ms=now_ms,
                    stale_working_ms=self.stale_working_ms,
                    unread_window_ms=self.unread_window_ms,
                    waiting_window_ms=self.waiting_window_ms,
                )
            )

        raw_sessions.extend(
            _collect_cli_terminal_live(
                ps_provider=self._ps_provider,
                cwd_resolver=self._cwd_resolver,
                machine_id=mid,
                machine_name=mname,
                machine_type=mtype,
                now_ms=now_ms,
                disabled_tools=disabled_tools,
                prev_cli_state=self._cli_proc_state,
            )
        )

        for rec in raw_sessions:
            _apply_subagent_rollup(rec)
        return raw_sessions

    def _write_local_live_shard(
        self,
        minfo: dict[str, Any],
        favorite_tools: list[str],
        local_raw_sessions: list[dict[str, Any]],
        now_ms: int,
    ) -> bool:
        mid = str(minfo["machine_id"])
        shard_body = {
            "schema_version": 1,
            "machine_id": mid,
            "machine_name": str(minfo["machine_name"]),
            "machine_type": str(minfo.get("machine_type") or "mac"),
            "machine_model": str(minfo.get("machine_model") or ""),
            "favorite_tools": favorite_tools,
            "sessions": local_raw_sessions,
            "done_marks": self._flat_watermarks(self._done_marks),
            "read_acks": self._flat_watermarks(self._read_acks),
        }
        # Digest excluding updated_at so identical state doesn't churn disk or iCloud,
        # while still publishing a bounded heartbeat so remote iCloud readers know we're online.
        digest = hashlib.sha256(
            json.dumps(shard_body, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        shard_path = self.paths.live_dir / f"{mid}.json"
        content_unchanged = digest == self._last_live_shard_digest and shard_path.is_file()
        heartbeat_due = (
            self._last_live_shard_write_ms <= 0
            or now_ms < self._last_live_shard_write_ms
            or (now_ms - self._last_live_shard_write_ms) >= self.live_shard_heartbeat_ms
        )
        if content_unchanged and not heartbeat_due:
            if not self._local_peer_shard:
                self._local_peer_shard = dict(
                    shard_body, updated_at=now_ms, revision=self._local_revision
                )
            return False

        if not content_unchanged:
            self._local_revision += 1
        full_payload = dict(
            shard_body, updated_at=now_ms, revision=self._local_revision
        )
        atomic_write_bytes(
            shard_path,
            (json.dumps(full_payload, ensure_ascii=False) + "\n").encode("utf-8"),
        )
        self._last_live_shard_digest = digest
        self._last_live_shard_write_ms = now_ms
        self._local_peer_shard = dict(full_payload)
        if not content_unchanged:
            self._cond.notify_all()
        return True

    def get_local_peer_shard(self) -> dict[str, Any]:
        with self._cond:
            if not self._local_peer_shard:
                self.refresh(sync_icloud=False)
            return dict(self._local_peer_shard)

    def wait_for_local_revision(
        self,
        last_local_revision: int,
        *,
        timeout_sec: float = 12.0,
        stop_event: threading.Event | None = None,
        extra_stop_event: threading.Event | None = None,
    ) -> dict[str, Any] | None:
        deadline = time.monotonic() + max(0.1, float(timeout_sec))
        with self._cond:
            while self._local_revision <= last_local_revision:
                if (stop_event is not None and stop_event.is_set()) or (
                    extra_stop_event is not None and extra_stop_event.is_set()
                ):
                    return None
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._cond.wait(timeout=min(remaining, 0.5))
            if (stop_event is not None and stop_event.is_set()) or (
                extra_stop_event is not None and extra_stop_event.is_set()
            ):
                return None
            return dict(self._local_peer_shard)

    def _read_remote_live_shards(self, local_mid: str) -> list[dict[str, Any]]:
        shards: list[dict[str, Any]] = []
        if not self.paths.live_dir.is_dir():
            return shards
        for fp in sorted(self.paths.live_dir.glob("*.json")):
            if fp.name.startswith(".") or fp.stem == local_mid:
                continue
            try:
                data = json.loads(fp.read_text(encoding="utf-8", errors="ignore"))
                if isinstance(data, dict) and data.get("machine_id"):
                    shards.append(data)
            except Exception as exc:
                logger.debug("Skipping corrupt remote live shard %s: %s", fp, exc)
        return shards

    def _build_machine_entry(
        self,
        *,
        machine_id: str,
        machine_name: str,
        machine_type: str,
        machine_model: str,
        is_local: bool,
        live_online: bool,
        has_live_shard: bool,
        last_live_at: int,
        favorite_tools: list[str],
        effective_sessions: list[dict[str, Any]],
        sync_transport: str = "local",
        lan_paired: bool = False,
        lan_connected: bool = False,
    ) -> dict[str, Any]:
        can_remote_open_lan = (not is_local) and lan_paired and lan_connected
        by_tool: dict[str, list[dict[str, Any]]] = {}
        for s in effective_sessions:
            s_item = dict(s)
            s_item["is_local"] = is_local
            s_item["can_remote_open_lan"] = can_remote_open_lan
            by_tool.setdefault(str(s_item["tool"]), []).append(s_item)

        for t_list in by_tool.values():
            t_list.sort(
                key=lambda x: (
                    STATUS_PRIORITY.get(str(x.get("status") or ""), 9),
                    -int(x.get("status_since") or x.get("updated_at") or 0),
                    -int(x.get("updated_at") or 0),
                )
            )

        fav_set = set(favorite_tools)
        ordered_tool_ids: list[str] = list(favorite_tools)
        for tid in INDEXABLE_TOOL_IDS:
            if tid in by_tool and tid not in fav_set:
                ordered_tool_ids.append(tid)
        for tid in by_tool:
            if tid not in ordered_tool_ids:
                ordered_tool_ids.append(tid)

        tools_out: list[dict[str, Any]] = []
        m_waiting = 0
        m_unread = 0
        m_working = 0
        m_idle_tools = 0

        for tid in ordered_tool_ids:
            sess_list = by_tool.get(tid, [])
            is_fav = tid in fav_set
            if not is_fav and not sess_list:
                continue
            spec = get_tool_spec(tid)
            w_cnt = sum(1 for x in sess_list if x["status"] == "waiting")
            u_cnt = sum(1 for x in sess_list if x["status"] == "unread")
            r_cnt = sum(1 for x in sess_list if x["status"] == "working")
            is_idle = len(sess_list) == 0

            m_waiting += w_cnt
            m_unread += u_cnt
            m_working += r_cnt
            if is_idle and is_fav:
                m_idle_tools += 1

            tools_out.append(
                {
                    "tool": tid,
                    "label": spec.label if spec else get_tool_label(tid),
                    "icon": spec.icon if spec else "",
                    "is_favorite": is_fav,
                    "is_idle": is_idle,
                    "counts": {
                        "waiting": w_cnt,
                        "unread": u_cnt,
                        "working": r_cnt,
                    },
                    "sessions": sess_list,
                }
            )

        return {
            "machine_id": machine_id,
            "machine_name": machine_name,
            "machine_type": normalize_machine_type(
                machine_type,
                machine_model=machine_model,
                machine_name=machine_name,
                machine_id=machine_id,
            ),
            "machine_model": machine_model,
            "is_local": is_local,
            "live_online": live_online,
            "has_live_shard": has_live_shard,
            "last_live_at": int(last_live_at or 0),
            "sync_transport": sync_transport,
            "lan_paired": lan_paired,
            "lan_connected": lan_connected,
            "can_remote_open_lan": can_remote_open_lan,
            "favorite_tools": list(favorite_tools),
            "counts": {
                "waiting": m_waiting,
                "unread": m_unread,
                "working": m_working,
                "idle_tools": m_idle_tools,
            },
            "tools": tools_out,
        }

    def refresh(self, *, sync_icloud: bool = True, force_icloud: bool = False) -> dict[str, Any]:
        """Run a fast, strictly read-only live scan, merge LAN + iCloud shards, and publish SSE updates."""
        now_ms = self._now_ms()
        now_mono = time.monotonic()

        with self._cond:
            minfo = self._get_machine_info()
            prefs = self._get_preferences()
            local_mid = str(minfo["machine_id"])
            disabled_tools = set(prefs.get("disabled_index_tools") or [])
            local_favs = normalize_workbench_tools(prefs.get("workbench_tools"))

            local_raw = self._collect_local_raw_sessions(minfo, disabled_tools, now_ms)
            self._local_sessions_by_uid = {
                str(s["uid"]): dict(s) for s in local_raw if s.get("uid")
            }

            shard_changed = self._write_local_live_shard(
                minfo, local_favs, local_raw, now_ms
            )

            if sync_icloud and not self.local_only and (
                force_icloud
                or shard_changed
                or (now_mono - self._last_icloud_mirror_mono >= LIVE_ICLOUD_MIRROR_INTERVAL_SEC)
            ):
                self._mirror.mirror_live(local_mid)
                self._last_icloud_mirror_mono = now_mono

            icloud_remote_shards = self._read_remote_live_shards(local_mid)
            icloud_by_mid: dict[str, dict[str, Any]] = {}
            for rs in icloud_remote_shards:
                rmid = str(rs.get("machine_id") or "").strip()
                if rmid and rmid != local_mid:
                    icloud_by_mid[rmid] = rs

            lan_by_mid: dict[str, dict[str, Any]] = {}
            if self._lan_peers_provider is not None and not self.local_only:
                try:
                    raw_lan = self._lan_peers_provider() or {}
                    for lmid, linfo in raw_lan.items():
                        if lmid and lmid != local_mid and isinstance(linfo, dict):
                            lan_by_mid[str(lmid)] = linfo
                except Exception as exc:
                    logger.debug("LAN peer shards lookup skipped: %s", exc)

            # Merge done_marks and read_acks across ALL machines (local + LAN + iCloud) via max(ts) per uid
            merged_done: dict[str, int] = dict(self._flat_watermarks(self._done_marks))
            merged_acks: dict[str, int] = dict(self._flat_watermarks(self._read_acks))

            def _absorb_acks(shard_obj: dict[str, Any] | None) -> None:
                if not isinstance(shard_obj, dict):
                    return
                for uid, ts in (shard_obj.get("done_marks") or {}).items():
                    if isinstance(ts, (int, float)) and int(ts) > merged_done.get(str(uid), 0):
                        merged_done[str(uid)] = int(ts)
                for uid, ts in (shard_obj.get("read_acks") or {}).items():
                    if isinstance(ts, (int, float)) and int(ts) > merged_acks.get(str(uid), 0):
                        merged_acks[str(uid)] = int(ts)

            for rs in icloud_by_mid.values():
                _absorb_acks(rs)
            for linfo in lan_by_mid.values():
                _absorb_acks(linfo.get("shard"))

            # Build machine entries: local first, then remote (LAN preferred, iCloud fallback), then legacy
            machines_out: list[dict[str, Any]] = []
            seen_machine_ids: set[str] = {local_mid}
            all_effective_by_uid: dict[str, dict[str, Any]] = {}

            local_effective: list[dict[str, Any]] = []
            for raw_rec in local_raw:
                eff = _finalize_effective_status(
                    raw_rec,
                    merged_done_marks=merged_done,
                    merged_read_acks=merged_acks,
                )
                if eff is not None:
                    eff["is_local"] = True
                    eff["can_remote_open_lan"] = False
                    local_effective.append(eff)
                    all_effective_by_uid[str(eff["uid"])] = eff

            machines_out.append(
                self._build_machine_entry(
                    machine_id=local_mid,
                    machine_name=str(minfo["machine_name"]),
                    machine_type=str(minfo.get("machine_type") or "mac"),
                    machine_model=str(minfo.get("machine_model") or ""),
                    is_local=True,
                    live_online=True,
                    has_live_shard=True,
                    last_live_at=now_ms,
                    favorite_tools=local_favs,
                    effective_sessions=local_effective,
                    sync_transport="local",
                    lan_paired=False,
                    lan_connected=False,
                )
            )

            remote_entries: list[dict[str, Any]] = []
            all_remote_mids = sorted(set(lan_by_mid.keys()) | set(icloud_by_mid.keys()))
            for rmid in all_remote_mids:
                if not rmid or rmid in seen_machine_ids:
                    continue
                seen_machine_ids.add(rmid)

                lan_info = lan_by_mid.get(rmid)
                ic_shard = icloud_by_mid.get(rmid)
                lan_paired = lan_info is not None
                lan_connected = bool(lan_info and lan_info.get("connected"))
                lan_shard = (
                    lan_info.get("shard")
                    if (lan_info and isinstance(lan_info.get("shard"), dict))
                    else None
                )

                # Choose freshest shard: live LAN wins when connected, else newer of cached LAN vs iCloud
                chosen_shard: dict[str, Any] | None = None
                sync_transport = "icloud"
                if lan_connected and lan_shard is not None:
                    chosen_shard = lan_shard
                    sync_transport = "lan"
                elif lan_shard is not None and ic_shard is not None:
                    if int(lan_shard.get("updated_at") or 0) >= int(ic_shard.get("updated_at") or 0):
                        chosen_shard = lan_shard
                    else:
                        chosen_shard = ic_shard
                    sync_transport = "icloud"
                elif ic_shard is not None:
                    chosen_shard = ic_shard
                    sync_transport = "icloud"
                elif lan_shard is not None:
                    chosen_shard = lan_shard
                    sync_transport = "lan_offline"
                else:
                    sync_transport = "lan" if lan_connected else "lan_offline"

                rm_name = str(
                    (chosen_shard or {}).get("machine_name")
                    or (lan_info or {}).get("machine_name")
                    or rmid
                )
                rm_type = str(
                    (chosen_shard or {}).get("machine_type")
                    or (lan_info or {}).get("machine_type")
                    or "mac"
                )
                rm_model = str(
                    (chosen_shard or {}).get("machine_model")
                    or (lan_info or {}).get("machine_model")
                    or ""
                )
                rm_updated = max(
                    int((chosen_shard or {}).get("updated_at") or 0),
                    int((lan_info or {}).get("last_seen_at") or 0) if lan_connected else 0,
                )
                rm_online = lan_connected or (
                    rm_updated > 0 and (now_ms - rm_updated <= REMOTE_ONLINE_STALE_MS)
                )
                rm_favs = normalize_workbench_tools(
                    chosen_shard.get("favorite_tools")
                    if (chosen_shard is not None and "favorite_tools" in chosen_shard)
                    else local_favs
                )

                rm_effective: list[dict[str, Any]] = []
                for raw_rec in (chosen_shard or {}).get("sessions") or []:
                    if not isinstance(raw_rec, dict) or not raw_rec.get("uid"):
                        continue
                    rec_copy = dict(raw_rec)
                    rec_copy.setdefault("machine_id", rmid)
                    rec_copy.setdefault("machine_name", rm_name)
                    rec_copy.setdefault("machine_type", rm_type)
                    _apply_subagent_rollup(rec_copy)
                    # Guard stale remote working state if remote shard itself went silent
                    if (
                        not lan_connected
                        and rec_copy.get("raw_status") == "working"
                        and rm_updated > 0
                        and (now_ms - rm_updated > self.stale_working_ms)
                    ):
                        rec_copy["raw_status"] = "idle"
                    eff = _finalize_effective_status(
                        rec_copy,
                        merged_done_marks=merged_done,
                        merged_read_acks=merged_acks,
                    )
                    if eff is not None:
                        eff["is_local"] = False
                        eff["can_remote_open_lan"] = lan_paired and lan_connected
                        rm_effective.append(eff)
                        all_effective_by_uid[str(eff["uid"])] = eff

                remote_entries.append(
                    self._build_machine_entry(
                        machine_id=rmid,
                        machine_name=rm_name,
                        machine_type=rm_type,
                        machine_model=rm_model,
                        is_local=False,
                        live_online=rm_online,
                        has_live_shard=(chosen_shard is not None) or lan_connected,
                        last_live_at=rm_updated,
                        favorite_tools=rm_favs,
                        effective_sessions=rm_effective,
                        sync_transport=sync_transport,
                        lan_paired=lan_paired,
                        lan_connected=lan_connected,
                    )
                )

            # Include legacy remote machines known from historical shards (so user still sees them)
            if self._known_machines_provider is not None:
                try:
                    for km in self._known_machines_provider() or []:
                        kmid = str(km.get("machine_id") or "").strip()
                        if not kmid or kmid == "shared" or kmid in seen_machine_ids:
                            continue
                        seen_machine_ids.add(kmid)
                        remote_entries.append(
                            self._build_machine_entry(
                                machine_id=kmid,
                                machine_name=str(km.get("machine_name") or kmid),
                                machine_type=str(km.get("machine_type") or "mac"),
                                machine_model=str(km.get("machine_model") or ""),
                                is_local=False,
                                live_online=False,
                                has_live_shard=False,
                                last_live_at=0,
                                favorite_tools=local_favs,
                                effective_sessions=[],
                                sync_transport="legacy",
                                lan_paired=False,
                                lan_connected=False,
                            )
                        )
                except Exception as exc:
                    logger.debug("Known machines lookup skipped: %s", exc)

            remote_entries.sort(
                key=lambda m: (
                    0 if m["lan_connected"] else (1 if m["live_online"] else 2),
                    -m["counts"]["waiting"],
                    -m["counts"]["unread"],
                    -m["counts"]["working"],
                    m["machine_name"].lower(),
                )
            )
            machines_out.extend(remote_entries)

            urgent_waiting = [
                s
                for s in all_effective_by_uid.values()
                if s.get("status") == "waiting"
            ]
            urgent_waiting.sort(
                key=lambda x: (
                    -int(x.get("status_since") or x.get("updated_at") or 0),
                    -int(x.get("updated_at") or 0),
                )
            )

            total_waiting = sum(m["counts"]["waiting"] for m in machines_out)
            total_unread = sum(m["counts"]["unread"] for m in machines_out)
            total_working = sum(m["counts"]["working"] for m in machines_out)
            total_idle_tools = sum(m["counts"]["idle_tools"] for m in machines_out)
            online_machines = sum(1 for m in machines_out if m["live_online"])
            lan_connected_count = sum(1 for m in machines_out if m.get("lan_connected"))
            lan_paired_count = sum(1 for m in machines_out if m.get("lan_paired"))

            mirror_health = self._mirror.get_health()
            has_icloud = not (
                mirror_health.get("local_only")
                or mirror_health.get("icloud_access") == "disabled"
            )
            if lan_connected_count > 0:
                sync_mode = "lan+icloud" if has_icloud else "lan"
            elif has_icloud:
                sync_mode = "icloud"
            else:
                sync_mode = "local_only"

            stable_core = {
                "sync_mode": sync_mode,
                "icloud_status": mirror_health.get("icloud_status", ""),
                "lan_connected_count": lan_connected_count,
                "lan_paired_count": lan_paired_count,
                "favorite_tools": local_favs,
                "summary": {
                    "waiting": total_waiting,
                    "unread": total_unread,
                    "working": total_working,
                    "idle_tools": total_idle_tools,
                    "total_active": total_waiting + total_unread + total_working,
                    "online_machines": online_machines,
                    "total_machines": len(machines_out),
                },
                "urgent_waiting": urgent_waiting,
                "machines": machines_out,
            }
            content_digest = hashlib.sha256(
                json.dumps(stable_core, sort_keys=True, ensure_ascii=False).encode("utf-8")
            ).hexdigest()

            if content_digest != self._snapshot_digest or self._revision == 0:
                self._revision += 1
                self._snapshot_digest = content_digest
                self._cond.notify_all()

            self._all_sessions_by_uid = all_effective_by_uid
            self._last_refresh_mono = now_mono
            self._snapshot = {
                "ok": True,
                "revision": self._revision,
                "generated_at": now_ms,
                **stable_core,
            }
            return dict(self._snapshot)

    def get_snapshot(self, *, max_age_sec: float = 2.0) -> dict[str, Any]:
        with self._cond:
            if (
                not self._snapshot
                or (time.monotonic() - self._last_refresh_mono) >= max_age_sec
            ):
                return self.refresh(sync_icloud=True)
            return dict(self._snapshot)

    def get_session_by_uid(self, uid: str) -> dict[str, Any] | None:
        cleaned = str(uid or "").strip()
        if not cleaned:
            return None
        with self._cond:
            hit = self._local_sessions_by_uid.get(cleaned) or self._all_sessions_by_uid.get(cleaned)
            return dict(hit) if hit is not None else None

    def mark_done(
        self,
        uid: str,
        *,
        updated_at: int = 0,
        undo: bool = False,
        broadcast_lan: bool = True,
    ) -> dict[str, Any]:
        cleaned = str(uid or "").strip()
        if not cleaned:
            return self.get_snapshot(max_age_sec=0)
        watermark = int(updated_at or 0)
        with self._cond:
            if undo:
                self._done_marks.pop(cleaned, None)
            else:
                existing = self._all_sessions_by_uid.get(cleaned) or self._local_sessions_by_uid.get(cleaned)
                watermark = max(
                    int((existing or {}).get("updated_at") or 0),
                    int(updated_at or 0),
                )
                if watermark <= 0:
                    watermark = self._now_ms()
                self._done_marks[cleaned] = {
                    "ts": watermark,
                    "at": self._now_ms(),
                }
                self._ag_edge_unread.pop(cleaned, None)
            self._save_live_state()
            broadcaster = self._lan_ack_broadcaster if broadcast_lan else None
            snap = self.refresh(sync_icloud=True, force_icloud=True)
        if broadcaster is not None:
            try:
                broadcaster(cleaned, "undo_done" if undo else "done", watermark)
            except Exception as exc:
                logger.debug("LAN ack broadcast failed: %s", exc)
        return snap

    def ack_read(
        self, uid: str, *, updated_at: int = 0, broadcast_lan: bool = True
    ) -> dict[str, Any]:
        cleaned = str(uid or "").strip()
        if not cleaned:
            return self.get_snapshot(max_age_sec=0)
        with self._cond:
            existing = self._all_sessions_by_uid.get(cleaned) or self._local_sessions_by_uid.get(cleaned)
            watermark = max(
                int((existing or {}).get("updated_at") or 0),
                int(updated_at or 0),
            )
            if watermark <= 0:
                watermark = self._now_ms()
            self._read_acks[cleaned] = {
                "ts": watermark,
                "at": self._now_ms(),
            }
            self._ag_edge_unread.pop(cleaned, None)
            self._save_live_state()
            broadcaster = self._lan_ack_broadcaster if broadcast_lan else None
            snap = self.refresh(sync_icloud=True, force_icloud=True)
        if broadcaster is not None:
            try:
                broadcaster(cleaned, "read", watermark)
            except Exception as exc:
                logger.debug("LAN read ack broadcast failed: %s", exc)
        return snap

    def notify_preferences_changed(self) -> dict[str, Any]:
        return self.refresh(sync_icloud=True, force_icloud=True)

    def wait_for_revision(
        self,
        last_revision: int,
        *,
        timeout_sec: float = 15.0,
        stop_event: threading.Event | None = None,
    ) -> dict[str, Any] | None:
        """Block until snapshot revision advances past `last_revision`, or return None on timeout/stop."""
        deadline = time.monotonic() + max(0.1, float(timeout_sec))
        with self._cond:
            while self._revision <= last_revision:
                if stop_event is not None and stop_event.is_set():
                    return None
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._cond.wait(timeout=min(remaining, 0.5))
            return dict(self._snapshot)

    def wake_all_waiters(self) -> None:
        with self._cond:
            self._cond.notify_all()


__all__ = [
    "LIVE_ICLOUD_MIRROR_INTERVAL_SEC",
    "LIVE_POLL_INTERVAL_SEC",
    "LiveCollectorPaths",
    "LiveMonitor",
    "STALE_WORKING_MS",
    "STATUS_PRIORITY",
    "UNREAD_WINDOW_MS",
    "WAITING_WINDOW_MS",
]
