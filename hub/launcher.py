from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote, urlparse

from .tool_registry import (
    APPROVED_DEEP_LINK_SCHEMES,
    VALID_INDEXABLE_TOOL_IDS,
    get_tool_label,
    get_tool_spec,
)

logger = logging.getLogger("vibe_session_hub.launcher")

SAFE_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
SAFE_TTY_RE = re.compile(r"^/dev/ttys\d{1,5}$")
PROJECT_ROOT = Path(__file__).resolve().parent.parent

TERMINAL_BUNDLE_IDS: dict[str, str] = {
    "iTerm2": "com.googlecode.iterm2",
    "Terminal": "com.apple.Terminal",
    "Ghostty": "com.mitchellh.ghostty",
    "Warp": "dev.warp.Warp-Stable",
    "WezTerm": "com.github.wez.wezterm",
    "Kitty": "net.kovidgoyal.kitty",
    "Alacritty": "org.alacritty",
}

_ITERM2_SWITCH_APPLESCRIPT = """
on run argv
  set targetTty to item 1 of argv
  tell application "iTerm2"
    repeat with w in windows
      repeat with t in tabs of w
        repeat with s in sessions of t
          try
            if (tty of s) is targetTty then
              select t
              select s
              set index of w to 1
              activate
              return "FOUND"
            end if
          end try
        end repeat
      end repeat
    end repeat
  end tell
  return "NOT_FOUND"
end run
""".strip()

_TERMINAL_APP_SWITCH_APPLESCRIPT = """
on run argv
  set targetTty to item 1 of argv
  tell application "Terminal"
    repeat with w in windows
      repeat with t in tabs of w
        try
          if (tty of t) is targetTty then
            set selected of t to true
            set frontmost of w to true
            set index of w to 1
            activate
            return "FOUND"
          end if
        end try
      end repeat
    end repeat
  end tell
  return "NOT_FOUND"
end run
""".strip()


def _bundle_id(tool_id: str) -> str:
    spec = get_tool_spec(tool_id)
    return spec.bundle_id if spec else ""


def _is_safe_http_url(url: str) -> bool:
    if not url or url.startswith("-"):
        return False
    try:
        parsed = urlparse(url)
        return parsed.scheme in ("https", "http") and bool(parsed.netloc)
    except Exception:
        return False


def _is_safe_session_id(session_id: str) -> bool:
    return bool(session_id and SAFE_SESSION_ID_RE.match(session_id))


def _resolve_existing_dir(cwd: str) -> str:
    if not cwd or not os.path.isabs(cwd) or cwd.startswith("-"):
        return ""
    try:
        p = Path(cwd).resolve()
        return str(p) if p.is_dir() else ""
    except OSError:
        return ""


def _run_open(args: list[str]) -> tuple[bool, str]:
    try:
        subprocess.run(args, check=True, timeout=5)
        return True, "ok"
    except Exception as exc:
        logger.debug("Command %s failed: %s", args, exc)
        return False, str(exc)


def _find_bundled_helper(env_var: str, binary_name: str) -> str | None:
    candidates: list[Path] = []
    env_bin = os.environ.get(env_var, "").strip()
    if env_bin:
        candidates.append(Path(env_bin))
    candidates.extend(
        [
            PROJECT_ROOT / "macos" / "bin" / binary_name,
            # Standalone .app bundle layout: Contents/Resources/app/hub -> Contents/MacOS/<binary_name>
            PROJECT_ROOT.parent.parent / "MacOS" / binary_name,
            PROJECT_ROOT.parent
            / "Vibe Session Hub.app"
            / "Contents"
            / "MacOS"
            / binary_name,
            Path("/Applications/Vibe Session Hub.app/Contents/MacOS") / binary_name,
            Path.home()
            / "Applications"
            / "Vibe Session Hub.app"
            / "Contents"
            / "MacOS"
            / binary_name,
        ]
    )
    for c in candidates:
        if c.is_file() and os.access(c, os.X_OK):
            return str(c)
    return None


def _find_send_url_helper() -> str | None:
    return _find_bundled_helper("VIBE_HUB_SEND_URL_BIN", "send_url_to_pid")


def _find_antigravity_opener_helper() -> str | None:
    return _find_bundled_helper(
        "VIBE_HUB_ANTIGRAVITY_OPENER_BIN", "open_antigravity_session"
    )


def _find_process_pid(matcher: Callable[[str], bool]) -> int | None:
    try:
        out = subprocess.check_output(
            ["/bin/ps", "-axo", "pid=,command="], text=True, timeout=2
        )
    except Exception as exc:
        logger.debug("ps process scan failed: %s", exc)
        return None
    for line in out.splitlines():
        s = line.strip()
        if not s:
            continue
        parts = s.split(None, 1)
        if len(parts) < 2:
            continue
        pid_str, cmd = parts
        if matcher(cmd):
            try:
                return int(pid_str)
            except ValueError:
                continue
    return None


def _find_claude_magpie_main_pid() -> int | None:
    target_ud = os.path.expanduser("~/Library/Application Support/Claude-Magpie-3p")
    return _find_process_pid(
        lambda cmd: f"--user-data-dir={target_ud}" in cmd
        and "/Contents/MacOS/Claude" in cmd
        and "--type=" not in cmd
    )


def _find_official_claude_main_pid() -> int | None:
    return _find_process_pid(
        lambda cmd: cmd.startswith("/Applications/Claude.app/Contents/MacOS/Claude")
        and "--user-data-dir=" not in cmd
        and "--type=" not in cmd
    )


def _find_cursor_main_pid() -> int | None:
    return _find_process_pid(
        lambda cmd: "/Cursor.app/Contents/MacOS/Cursor" in cmd and "--type=" not in cmd
    )


def _find_antigravity_main_pid() -> int | None:
    return _find_process_pid(
        lambda cmd: "/Antigravity.app/Contents/MacOS/Antigravity" in cmd
        and "--type=" not in cmd
    )


def _resolve_antigravity_exact_title(
    session_id: str,
    fallback_title: str,
    *,
    db_paths: list[Path] | None = None,
) -> str:
    """Look up the freshest full conversation title from Antigravity's local DB.

    Falls back to `conversations_fts.title` when `conversation_summaries.title` is empty,
    and finally to `fallback_title` from Vibe Session Hub's index.
    """
    clean_fallback = re.sub(r"\s+", " ", fallback_title or "").strip()
    if not session_id or not _is_safe_session_id(session_id):
        return clean_fallback

    if db_paths is None:
        db_paths = [
            Path(os.path.expanduser("~/.gemini/antigravity/conversation_summaries.db")),
            Path(
                os.path.expanduser("~/.gemini/antigravity-cli/conversation_summaries.db")
            ),
        ]

    for db_path in db_paths:
        if not db_path.is_file():
            continue
        con: sqlite3.Connection | None = None
        try:
            con = sqlite3.connect(
                f"file:{quote(str(db_path))}?immutable=1", uri=True, timeout=1.0
            )
            row = con.execute(
                "SELECT title FROM conversation_summaries WHERE conversation_id = ? LIMIT 1",
                (session_id,),
            ).fetchone()
            if row and row[0]:
                candidate = re.sub(r"\s+", " ", str(row[0])).strip()
                if candidate:
                    return candidate

            fts_cols = {
                str(col[1])
                for col in con.execute("PRAGMA table_info(conversations_fts)").fetchall()
            }
            if "title" in fts_cols:
                if "chunk_index" in fts_cols:
                    fts_row = con.execute(
                        """
                        SELECT title FROM conversations_fts
                        WHERE conversation_id = ? AND title IS NOT NULL AND title != ''
                        ORDER BY CASE WHEN chunk_index = -1 THEN 0 ELSE 1 END
                        LIMIT 1
                        """,
                        (session_id,),
                    ).fetchone()
                else:
                    fts_row = con.execute(
                        """
                        SELECT title FROM conversations_fts
                        WHERE conversation_id = ? AND title IS NOT NULL AND title != ''
                        LIMIT 1
                        """,
                        (session_id,),
                    ).fetchone()
                if fts_row and fts_row[0]:
                    candidate = re.sub(r"\s+", " ", str(fts_row[0])).strip()
                    if candidate:
                        return candidate
        except Exception as exc:
            logger.debug(
                "Antigravity exact title lookup skipped (%s): %s", db_path, exc
            )
        finally:
            if con is not None:
                try:
                    con.close()
                except Exception:
                    pass

    return clean_fallback


def _run_antigravity_opener_helper(
    session_id: str,
    title: str,
    cwd: str,
) -> dict[str, Any] | None:
    helper = _find_antigravity_opener_helper()
    if not helper:
        return None
    try:
        res = subprocess.run(
            [
                helper,
                "--session-id",
                session_id,
                "--title",
                title,
                "--cwd",
                cwd,
            ],
            capture_output=True,
            text=True,
            timeout=18,
        )
        raw_out = (res.stdout or "").strip()
        if raw_out:
            last_line = raw_out.splitlines()[-1].strip()
            parsed = json.loads(last_line)
            if isinstance(parsed, dict) and "ok" in parsed and "message" in parsed:
                return parsed
        logger.debug(
            "open_antigravity_session returned unexpected output (rc=%s): %s",
            res.returncode,
            (res.stderr or raw_out)[:240],
        )
    except Exception as exc:
        logger.debug("open_antigravity_session execution failed: %s", exc)
    return None


def _send_url_to_pid(pid: int, deep_link: str) -> tuple[bool, str]:
    helper = _find_send_url_helper()
    if not helper:
        return False, "未找到 send_url_to_pid 辅助程序，请重新运行 install.sh"
    try:
        res = subprocess.run(
            [helper, str(pid), deep_link],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if res.returncode == 0:
            return True, "ok"
        return False, (res.stderr or res.stdout or f"exit {res.returncode}").strip()
    except Exception as exc:
        logger.debug("send_url_to_pid failed for pid=%s: %s", pid, exc)
        return False, str(exc)


def _resolve_cursor_local_deep_link(session_id: str) -> str:
    if not _is_safe_session_id(session_id):
        return ""
    if session_id.startswith("bc-"):
        return f"cursor://anysphere.cursor-deeplink/background-agent?bcId={session_id}"

    gs_db = Path(
        os.path.expanduser(
            "~/Library/Application Support/Cursor/User/globalStorage/state.vscdb"
        )
    )
    if not gs_db.is_file():
        return f"cursor://anysphere.cursor-deeplink/agent?id={session_id}"

    quoted = quote(str(gs_db))
    con: sqlite3.Connection | None = None
    try:
        try:
            con = sqlite3.connect(f"file:{quoted}?mode=ro", uri=True, timeout=1.5)
        except Exception:
            con = sqlite3.connect(f"file:{quoted}?immutable=1", uri=True, timeout=1.5)

        has_headers = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'composerHeaders'"
        ).fetchone()
        if not has_headers:
            return f"cursor://anysphere.cursor-deeplink/agent?id={session_id}"

        target_id = session_id
        for _ in range(5):
            row = con.execute(
                "SELECT value FROM composerHeaders WHERE composerId = ?",
                (target_id,),
            ).fetchone()
            if row and row[0]:
                raw = (
                    row[0]
                    if isinstance(row[0], str)
                    else row[0].decode("utf-8", "ignore")
                )
                try:
                    jd = json.loads(raw)
                except Exception:
                    jd = {}
                parent_id = str(jd.get("subagentParentId") or "").strip()
                if (
                    parent_id
                    and _is_safe_session_id(parent_id)
                    and parent_id != target_id
                ):
                    target_id = parent_id
                    continue
                return f"cursor://anysphere.cursor-deeplink/agent?id={target_id}"

            kv_row = con.execute(
                "SELECT value FROM cursorDiskKV WHERE key = ?",
                (f"composerData:{target_id}",),
            ).fetchone()
            if kv_row and kv_row[0]:
                raw_kv = (
                    kv_row[0]
                    if isinstance(kv_row[0], str)
                    else kv_row[0].decode("utf-8", "ignore")
                )
                try:
                    kv_jd = json.loads(raw_kv)
                except Exception:
                    kv_jd = {}
                sub_info = kv_jd.get("subagentInfo")
                parent_id = ""
                if isinstance(sub_info, dict):
                    parent_id = str(sub_info.get("parentComposerId") or "").strip()
                if not parent_id:
                    parent_id = str(kv_jd.get("subagentParentId") or "").strip()
                if (
                    parent_id
                    and _is_safe_session_id(parent_id)
                    and parent_id != target_id
                ):
                    target_id = parent_id
                    continue
            break

        # Legacy pre-Agents-Window IDE workspace sessions not present in composerHeaders:
        # return empty so caller opens the workspace folder directly.
        return ""
    except Exception as exc:
        logger.debug("Cursor deep-link lookup fallback for %s: %s", session_id, exc)
        return f"cursor://anysphere.cursor-deeplink/agent?id={session_id}"
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass


def build_native_deep_link(tool: str, session_id: str, external_url: str = "") -> str:
    if external_url:
        return external_url if _is_safe_http_url(external_url) else ""
    if not _is_safe_session_id(session_id):
        return ""
    if tool in ("claude-magpie", "claude-desktop"):
        sid = session_id if session_id.startswith("local_") else f"local_{session_id}"
        return f"claude://claude.ai/epitaxy/{sid}"
    if tool == "codex":
        return f"codex://threads/{session_id}"
    if tool == "grok-bot":
        return f"grokbot://app/v1/agent?id={session_id}"
    if tool == "cursor":
        if session_id.startswith("bc-"):
            return f"cursor://anysphere.cursor-deeplink/background-agent?bcId={session_id}"
        return f"cursor://anysphere.cursor-deeplink/agent?id={session_id}"
    if tool == "gemini":
        if session_id.startswith("c_"):
            return f"googlegemini://conversation/{session_id}"
        return ""
    return ""


def copy_to_clipboard(text: str) -> None:
    try:
        subprocess.run(
            ["/usr/bin/pbcopy"],
            input=text[:32000].encode("utf-8"),
            check=False,
            timeout=2,
        )
    except Exception as exc:
        logger.debug("pbcopy failed: %s", exc)


def _open_claude_magpie(session_id: str, cwd: str, title: str) -> dict[str, Any]:
    deep_link = build_native_deep_link("claude-magpie", session_id)
    if not deep_link:
        return {"ok": False, "message": "无效的会话 ID", "action": "blocked"}

    pid = _find_claude_magpie_main_pid()
    cold_started = False
    if pid is None:
        launcher_app = os.path.expanduser("~/Applications/Claude Magpie.app")
        if not os.path.isdir(launcher_app):
            launcher_app = "/Applications/Claude Magpie.app"
        if not os.path.isdir(launcher_app):
            return {"ok": False, "message": "未找到 Claude Magpie.app", "action": "error"}
        ok_launch, msg_launch = _run_open(["/usr/bin/open", "-a", launcher_app])
        if not ok_launch:
            return {"ok": False, "message": msg_launch, "action": "error"}
        cold_started = True
        for _ in range(28):
            time.sleep(0.25)
            pid = _find_claude_magpie_main_pid()
            if pid is not None:
                break
        if pid is not None:
            time.sleep(1.0)

    if pid is None:
        return {
            "ok": False,
            "message": "等待 Claude Magpie 主进程启动超时",
            "action": "error",
        }

    ok, msg = _send_url_to_pid(pid, deep_link)
    return {
        "ok": ok,
        "message": "已唤起 Claude Magpie 并定位到该会话" if ok else f"定位失败: {msg}",
        "action": "deep_link_pid",
        "target": deep_link,
        "pid": pid,
        "cold_started": cold_started,
    }


def _open_claude_desktop(session_id: str, cwd: str, title: str) -> dict[str, Any]:
    deep_link = build_native_deep_link("claude-desktop", session_id)
    if not deep_link:
        return {"ok": False, "message": "无效的会话 ID", "action": "blocked"}
    pid = _find_official_claude_main_pid()
    if pid is not None:
        ok, _ = _send_url_to_pid(pid, deep_link)
        if ok:
            return {
                "ok": True,
                "message": "已唤起 Claude 官方桌面端并定位会话",
                "action": "deep_link_pid",
                "target": deep_link,
            }
    ok, msg = _run_open(
        ["/usr/bin/open", "-b", _bundle_id("claude-desktop"), deep_link]
    )
    return {
        "ok": ok,
        "message": "已唤起 Claude 官方桌面端并定位会话" if ok else msg,
        "action": "deep_link",
        "target": deep_link,
    }


def _open_bundle_deep_link(
    tool: str, session_id: str, success_message: str
) -> dict[str, Any]:
    deep_link = build_native_deep_link(tool, session_id)
    if not deep_link:
        return {"ok": False, "message": "无效的会话 ID", "action": "blocked"}
    ok, msg = _run_open(["/usr/bin/open", "-b", _bundle_id(tool), deep_link])
    return {
        "ok": ok,
        "message": success_message if ok else msg,
        "action": "deep_link",
        "target": deep_link,
    }


def _open_codex(session_id: str, cwd: str, title: str) -> dict[str, Any]:
    return _open_bundle_deep_link("codex", session_id, "已唤起 Codex 桌面端并定位会话")


def _open_grok_bot(session_id: str, cwd: str, title: str) -> dict[str, Any]:
    return _open_bundle_deep_link(
        "grok-bot", session_id, "已唤起 Grok Bot 桌面端并定位会话"
    )


ANTIGRAVITY_FOCUS_URL = "antigravity://focus"
ANTIGRAVITY_APP_PATH = "/Applications/Antigravity.app"


def _wake_antigravity_via_focus() -> tuple[bool, str, bool]:
    """Wake, unminimize, and focus Antigravity via `antigravity://focus`.

    Returns `(ok, message, cold_started)`.
    """
    pid = _find_antigravity_main_pid()
    was_running = pid is not None
    if pid is not None:
        ok_pid, _ = _send_url_to_pid(pid, ANTIGRAVITY_FOCUS_URL)
        if ok_pid:
            return True, "ok", False

    bundle = _bundle_id("antigravity")
    ok, msg = _run_open(["/usr/bin/open", "-b", bundle, ANTIGRAVITY_FOCUS_URL])
    if not ok and os.path.isdir(ANTIGRAVITY_APP_PATH):
        ok, msg = _run_open(
            ["/usr/bin/open", "-a", ANTIGRAVITY_APP_PATH, ANTIGRAVITY_FOCUS_URL]
        )
    return ok, msg, not was_running


def _open_antigravity(
    session_id: str,
    cwd: str,
    title: str,
    *,
    defer_native_ui: bool = False,
) -> dict[str, Any]:
    exact_title = _resolve_antigravity_exact_title(session_id, title)
    if defer_native_ui:
        return {
            "ok": True,
            "action": "native_antigravity_open",
            "target": ANTIGRAVITY_FOCUS_URL,
            "native_payload": {
                "tool": "antigravity",
                "session_id": session_id,
                "title": exact_title,
                "cwd": cwd,
            },
            "message": "正在唤起 Antigravity 并定位会话…",
        }

    helper_result = _run_antigravity_opener_helper(
        session_id=session_id,
        title=exact_title,
        cwd=cwd,
    )
    if helper_result is not None:
        return helper_result

    if exact_title:
        copy_to_clipboard(exact_title)
    ok, msg, cold_started = _wake_antigravity_via_focus()
    return {
        "ok": ok,
        "message": "已唤起 Antigravity 窗口并复制会话标题（按 ⌘K 粘贴回车定位）"
        if ok
        else msg,
        "action": "focus_and_copy",
        "target": ANTIGRAVITY_FOCUS_URL,
        "cold_started": cold_started,
    }


def _open_cursor(session_id: str, cwd: str, title: str) -> dict[str, Any]:
    bundle = _bundle_id("cursor")
    deep_link = _resolve_cursor_local_deep_link(session_id)
    if deep_link:
        was_running = _find_cursor_main_pid() is not None
        open_cmd = ["/usr/bin/open", "-b", bundle, deep_link]
        ok, msg = _run_open(open_cmd)
        if not ok and os.path.isdir("/Applications/Cursor.app"):
            open_cmd = ["/usr/bin/open", "-a", "/Applications/Cursor.app", deep_link]
            ok, msg = _run_open(open_cmd)
        if ok and not was_running:
            for _ in range(16):
                time.sleep(0.2)
                if _find_cursor_main_pid() is not None:
                    break
            time.sleep(1.8)
            _run_open(open_cmd)
        return {
            "ok": ok,
            "message": "已唤起 Cursor 并精准打开对应会话" if ok else msg,
            "action": "deep_link",
            "target": deep_link,
            "cold_started": not was_running,
        }
    if title:
        copy_to_clipboard(title)
    target_dir = _resolve_existing_dir(cwd)
    cmd = ["/usr/bin/open", "-b", bundle]
    if target_dir:
        cmd.extend(["--", target_dir])
    ok, msg = _run_open(cmd)
    if not ok and os.path.isdir("/Applications/Cursor.app"):
        fallback_cmd = ["/usr/bin/open", "-a", "/Applications/Cursor.app"]
        if target_dir:
            fallback_cmd.extend(["--", target_dir])
        ok, msg = _run_open(fallback_cmd)
    return {
        "ok": ok,
        "message": "已打开 Cursor 早期历史工作区（会话标题已复制，可在历史中粘贴定位）"
        if ok
        else msg,
        "action": "open_workspace",
        "target": target_dir or "Cursor.app",
    }


def _open_gemini(session_id: str, cwd: str, title: str) -> dict[str, Any]:
    bundle = _bundle_id("gemini")
    deep_link = build_native_deep_link("gemini", session_id)
    if deep_link:
        ok, msg = _run_open(["/usr/bin/open", "-b", bundle, deep_link])
        if ok:
            return {
                "ok": True,
                "message": "已唤起 Gemini 桌面端并定位到该会话",
                "action": "deep_link",
                "target": deep_link,
            }
        web_id = session_id.removeprefix("c_")
        if _is_safe_session_id(web_id):
            web_url = f"https://gemini.google.com/app/{web_id}"
            ok_w, msg_w = _run_open(["/usr/bin/open", "--", web_url])
            return {
                "ok": ok_w,
                "message": "未检测到 Gemini 桌面端，已在浏览器打开该 Gemini 会话"
                if ok_w
                else msg_w,
                "action": "open_url",
                "target": web_url,
            }
    if title:
        copy_to_clipboard(title)
    ok, msg = _run_open(["/usr/bin/open", "-b", bundle])
    return {
        "ok": ok,
        "message": "已打开 Gemini 桌面端（会话标题已复制）" if ok else msg,
        "action": "open_app",
        "target": "Gemini.app",
    }


def _normalize_cli_tty(raw_tty: str) -> str:
    cleaned = str(raw_tty or "").strip()
    if not cleaned:
        return ""
    if not cleaned.startswith("/dev/") and cleaned.startswith("ttys"):
        cleaned = f"/dev/{cleaned}"
    if not SAFE_TTY_RE.match(cleaned):
        return ""
    return cleaned


def _find_tmux_binary() -> str | None:
    which = shutil.which("tmux")
    if which and os.access(which, os.X_OK):
        return which
    for candidate in ("/opt/homebrew/bin/tmux", "/usr/local/bin/tmux", "/usr/bin/tmux"):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def _is_terminal_running(terminal_name: str) -> bool:
    patterns: dict[str, tuple[str, ...]] = {
        "iTerm2": ("/iterm.app/", "/iterm2.app/"),
        "Terminal": ("/terminal.app/contents/macos/terminal",),
        "Ghostty": ("/ghostty.app/",),
        "Warp": ("/warp.app/",),
        "WezTerm": ("/wezterm.app/",),
        "Kitty": ("/kitty.app/",),
        "Alacritty": ("/alacritty.app/",),
    }
    needles = patterns.get(terminal_name)
    if not needles:
        return False
    return (
        _find_process_pid(lambda cmd: any(n in cmd.lower() for n in needles))
        is not None
    )


def _run_osascript(script: str, args: list[str], timeout: float = 4.0) -> tuple[bool, str]:
    try:
        res = subprocess.run(
            ["/usr/bin/osascript", "-", *args],
            input=script,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if res.returncode == 0:
            return True, (res.stdout or "").strip()
        return False, (res.stderr or res.stdout or f"exit {res.returncode}").strip()
    except Exception as exc:
        logger.debug("osascript failed: %s", exc)
        return False, str(exc)


def _switch_iterm2_tty(tty_path: str) -> tuple[bool, str]:
    if not _is_terminal_running("iTerm2"):
        return False, "not_running"
    ok, out = _run_osascript(_ITERM2_SWITCH_APPLESCRIPT, [tty_path])
    return (ok and out.strip() == "FOUND"), out


def _switch_terminal_app_tty(tty_path: str) -> tuple[bool, str]:
    if not _is_terminal_running("Terminal"):
        return False, "not_running"
    ok, out = _run_osascript(_TERMINAL_APP_SWITCH_APPLESCRIPT, [tty_path])
    return (ok and out.strip() == "FOUND"), out


def _activate_terminal_host_for_tty(client_tty: str = "", preferred_terminal: str = "") -> str:
    """Bring the macOS terminal window hosting `client_tty` (or preferred/running terminal) to front."""
    norm_client_tty = _normalize_cli_tty(client_tty)
    if norm_client_tty:
        ok_it, _ = _switch_iterm2_tty(norm_client_tty)
        if ok_it:
            return "iTerm2"
        ok_tm, _ = _switch_terminal_app_tty(norm_client_tty)
        if ok_tm:
            return "Terminal"

    if preferred_terminal and preferred_terminal in TERMINAL_BUNDLE_IDS:
        ok, _ = _run_open(["/usr/bin/open", "-b", TERMINAL_BUNDLE_IDS[preferred_terminal]])
        if ok:
            return preferred_terminal

    for term_name, bundle_id in TERMINAL_BUNDLE_IDS.items():
        if _is_terminal_running(term_name):
            ok, _ = _run_open(["/usr/bin/open", "-b", bundle_id])
            if ok:
                return term_name
    return ""


def _switch_tmux_pane_for_tty(tty_path: str) -> tuple[bool, str, str]:
    """If `tty_path` is a live tmux pane, select its window/pane and return `(True, target, client_tty)`."""
    tmux_bin = _find_tmux_binary()
    if not tmux_bin:
        return False, "", ""
    try:
        panes_out = subprocess.check_output(
            [
                tmux_bin,
                "list-panes",
                "-a",
                "-F",
                "#{pane_tty}\t#{session_name}\t#{window_index}\t#{pane_id}",
            ],
            text=True,
            timeout=3,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        return False, "", ""

    matched_session = ""
    matched_window = ""
    matched_pane = ""
    for line in panes_out.splitlines():
        parts = line.split("\t")
        if len(parts) < 4:
            continue
        p_tty, s_name, w_idx, p_id = (p.strip() for p in parts[:4])
        if p_tty == tty_path:
            matched_session = s_name
            matched_window = w_idx
            matched_pane = p_id
            break

    if not matched_pane or not matched_session:
        return False, "", ""

    target_win = f"{matched_session}:{matched_window}"
    try:
        subprocess.run(
            [tmux_bin, "select-window", "-t", target_win],
            check=False,
            timeout=3,
            stderr=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
        )
        subprocess.run(
            [tmux_bin, "select-pane", "-t", matched_pane],
            check=False,
            timeout=3,
            stderr=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
        )
    except Exception as exc:
        logger.debug("tmux pane selection failed for %s: %s", tty_path, exc)
        return False, "", ""

    client_tty = ""
    try:
        clients_out = subprocess.check_output(
            [tmux_bin, "list-clients", "-F", "#{client_tty}\t#{client_session}"],
            text=True,
            timeout=3,
            stderr=subprocess.DEVNULL,
        )
        first_client_tty = ""
        first_client_session = ""
        for line in clients_out.splitlines():
            parts = line.split("\t")
            if len(parts) < 2:
                continue
            c_tty, c_sess = parts[0].strip(), parts[1].strip()
            if not first_client_tty and c_tty:
                first_client_tty = c_tty
                first_client_session = c_sess
            if c_sess == matched_session and c_tty:
                client_tty = c_tty
                break
        if not client_tty and first_client_tty:
            client_tty = first_client_tty
            if first_client_session != matched_session:
                subprocess.run(
                    [tmux_bin, "switch-client", "-c", client_tty, "-t", matched_session],
                    check=False,
                    timeout=3,
                    stderr=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                )
    except Exception:
        pass

    return True, f"{target_win}.{matched_pane}", client_tty


def open_cli_terminal_session(
    *,
    session_id: str,
    cwd: str = "",
    title: str = "",
    cli_tty: str = "",
    cli_pid: int | None = None,
    cli_terminal: str = "",
) -> dict[str, Any]:
    """Explicit-click switch straight to a local CLI agent's terminal pane/tab."""
    del session_id, cwd, title, cli_pid  # validated via strict TTY path only
    tty_path = _normalize_cli_tty(cli_tty)
    if not tty_path:
        return {
            "ok": False,
            "message": "无效的终端 TTY 路径，无法切换 CLI 会话",
            "action": "blocked",
        }

    term_hint = str(cli_terminal or "").strip()

    # 1. tmux pane switch + focus host terminal window
    if term_hint == "tmux" or not term_hint:
        switched, tmux_target, client_tty = _switch_tmux_pane_for_tty(tty_path)
        if switched:
            host_app = _activate_terminal_host_for_tty(client_tty=client_tty)
            suffix = f" 并切到 {host_app}" if host_app else ""
            return {
                "ok": True,
                "action": "cli_tmux_switch",
                "target": tmux_target or tty_path,
                "message": f"已切换 tmux 窗格（{tmux_target or tty_path}）{suffix}",
            }

    # 2. iTerm2 exact TTY tab/session selection
    if term_hint in ("iTerm2", ""):
        ok_it, _ = _switch_iterm2_tty(tty_path)
        if ok_it:
            return {
                "ok": True,
                "action": "cli_iterm2_switch",
                "target": tty_path,
                "message": f"已切换到 iTerm2 对应会话标签页（{tty_path}）",
            }

    # 3. macOS Terminal.app exact TTY tab selection
    if term_hint in ("Terminal", ""):
        ok_tm, _ = _switch_terminal_app_tty(tty_path)
        if ok_tm:
            return {
                "ok": True,
                "action": "cli_terminal_switch",
                "target": tty_path,
                "message": f"已切换到 Terminal 对应会话标签页（{tty_path}）",
            }

    # 4. Activate detected terminal app bundle (Ghostty / Warp / WezTerm / Kitty / Alacritty / fallback)
    if term_hint in TERMINAL_BUNDLE_IDS:
        ok_act, msg_act = _run_open(["/usr/bin/open", "-b", TERMINAL_BUNDLE_IDS[term_hint]])
        return {
            "ok": ok_act,
            "action": "cli_activate_terminal",
            "target": tty_path,
            "message": f"已唤起 {term_hint}（目标终端 {tty_path}）"
            if ok_act
            else msg_act,
        }

    # 5. Last resort: activate whichever known terminal app is currently running
    activated = _activate_terminal_host_for_tty()
    if activated:
        return {
            "ok": True,
            "action": "cli_activate_terminal",
            "target": tty_path,
            "message": f"已唤起 {activated}（目标终端 {tty_path}）",
        }

    ok_def, msg_def = _run_open(["/usr/bin/open", "-b", TERMINAL_BUNDLE_IDS["Terminal"]])
    return {
        "ok": ok_def,
        "action": "cli_activate_terminal",
        "target": tty_path,
        "message": f"已唤起 Terminal（目标终端 {tty_path}）" if ok_def else msg_def,
    }


LauncherFn = Callable[[str, str, str], dict[str, Any]]

_TOOL_LAUNCHERS: dict[str, LauncherFn] = {
    "claude-magpie": _open_claude_magpie,
    "claude-desktop": _open_claude_desktop,
    "codex": _open_codex,
    "grok-bot": _open_grok_bot,
    "antigravity": _open_antigravity,
    "cursor": _open_cursor,
    "gemini": _open_gemini,
}


def open_verified_session_locally(
    session: dict[str, Any],
    *,
    defer_native_ui: bool = False,
) -> dict[str, Any]:
    tool = str(session.get("tool") or "")
    session_id = str(session.get("session_id") or "")
    cwd = str(session.get("cwd") or "")
    title = str(session.get("title") or "")
    external_url = str(session.get("external_url") or "")

    if external_url:
        if not _is_safe_http_url(external_url):
            return {
                "ok": False,
                "message": "仅允许打开 http/https 外部会话链接",
                "action": "blocked",
            }
        ok, msg = _run_open(["/usr/bin/open", "--", external_url])
        return {
            "ok": ok,
            "message": msg,
            "action": "open_url",
            "target": external_url,
        }

    if str(session.get("runtime_kind") or "") == "cli":
        return open_cli_terminal_session(
            session_id=session_id,
            cwd=cwd,
            title=title,
            cli_tty=str(session.get("cli_tty") or ""),
            cli_pid=session.get("cli_pid"),
            cli_terminal=str(session.get("cli_terminal") or ""),
        )

    if tool == "antigravity":
        return _open_antigravity(
            session_id, cwd, title, defer_native_ui=defer_native_ui
        )

    handler = _TOOL_LAUNCHERS.get(tool)
    if handler is None:
        return {"ok": False, "message": f"不支持的工具类型: {tool}", "action": "none"}
    return handler(session_id, cwd, title)


def open_tool_app_locally(tool: str) -> dict[str, Any]:
    """Open or bring to front an approved local AI coding desktop application."""
    cleaned = str(tool or "").strip()
    if cleaned not in VALID_INDEXABLE_TOOL_IDS:
        return {
            "ok": False,
            "message": f"不支持直接唤起该工具: {cleaned or '(空)'}",
            "action": "blocked",
        }
    label = get_tool_label(cleaned)

    if cleaned == "claude-magpie":
        launcher_app = os.path.expanduser("~/Applications/Claude Magpie.app")
        if not os.path.isdir(launcher_app):
            launcher_app = "/Applications/Claude Magpie.app"
        if os.path.isdir(launcher_app):
            ok, msg = _run_open(["/usr/bin/open", "-a", launcher_app])
            return {
                "ok": ok,
                "message": f"已打开 {label}" if ok else msg,
                "action": "open_app",
                "target": launcher_app,
            }
        return {"ok": False, "message": "未找到 Claude Magpie.app", "action": "error"}

    if cleaned == "antigravity":
        ok, msg, _ = _wake_antigravity_via_focus()
        return {
            "ok": ok,
            "message": f"已打开 {label}" if ok else msg,
            "action": "open_app",
            "target": ANTIGRAVITY_FOCUS_URL,
        }

    bundle = _bundle_id(cleaned)
    if bundle:
        ok, msg = _run_open(["/usr/bin/open", "-b", bundle])
        if not ok and cleaned == "cursor" and os.path.isdir("/Applications/Cursor.app"):
            ok, msg = _run_open(["/usr/bin/open", "-a", "/Applications/Cursor.app"])
        return {
            "ok": ok,
            "message": f"已打开 {label}" if ok else msg,
            "action": "open_app",
            "target": bundle,
        }

    return {"ok": False, "message": f"未配置 {label} 的启动入口", "action": "none"}


__all__ = [
    "APPROVED_DEEP_LINK_SCHEMES",
    "SAFE_SESSION_ID_RE",
    "SAFE_TTY_RE",
    "TERMINAL_BUNDLE_IDS",
    "build_native_deep_link",
    "copy_to_clipboard",
    "open_cli_terminal_session",
    "open_tool_app_locally",
    "open_verified_session_locally",
]
