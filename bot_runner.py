"""Antigravity <-> Telegram 2-Way Bridge for Linux Servers & Workspaces."""

import asyncio
from dataclasses import dataclass, field
import html
import json
import logging
import os
import re
import shutil
import sqlite3
import sys
from typing import Any, Optional

from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("AntigravityTeleBridge")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SUPPORTED_MODES = ("default", "accept-edits", "auto", "plan")


def _parse_bool(value: Optional[str], default: bool = False) -> bool:
    """Parse boolean environment strings safely."""
    if value is None or value == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _parse_csv_ints(raw: str) -> set[int]:
    """Parse comma-separated integer IDs from an environment string."""
    ids: set[int] = set()
    for part in (raw or "").split(","):
        cleaned = part.strip()
        if not cleaned:
            continue
        try:
            parsed = int(cleaned)
            if parsed != 0:
                ids.add(parsed)
        except ValueError:
            logger.warning("Ignoring invalid chat ID entry: %s", cleaned)
    return ids


def _parse_csv_strings(raw: str) -> set[str]:
    """Parse comma-separated non-empty strings."""
    return {item.strip() for item in (raw or "").split(",") if item.strip()}


def _parse_scan_dirs(raw: str, default_workspace: str) -> list[str]:
    """Parse colon-separated project parent directories."""
    candidates: list[str] = []
    if raw:
        candidates.extend(raw.split(os.pathsep))
    if default_workspace:
        candidates.append(default_workspace)

    resolved: list[str] = []
    seen: set[str] = set()
    for item in candidates:
        cleaned = os.path.abspath(os.path.expanduser(item.strip())) if item.strip() else ""
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            resolved.append(cleaned)
    return resolved


def resolve_agy_bin(configured: str = "") -> str:
    """Locate the agy CLI binary, preferring user CLI installs over system Electron wrappers."""
    if configured:
        expanded = os.path.expanduser(configured.strip())
        if os.path.exists(expanded):
            return expanded
        found = shutil.which(configured.strip())
        if found:
            return found

    for candidate in ("~/.local/bin/agy", "~/.gemini/bin/agy"):
        expanded = os.path.expanduser(candidate)
        if os.path.exists(expanded):
            return expanded

    found_in_path = shutil.which("agy")
    if found_in_path:
        return found_in_path
    return os.path.expanduser("~/.local/bin/agy")


@dataclass
class BridgeConfig:
    """Runtime configuration loaded from environment variables and .env."""

    bot_token: str = ""
    allowed_chat_ids: set[int] = field(default_factory=set)
    agy_bin: str = ""
    app_data_dir: str = "antigravity-cli"
    db_path: str = ""
    state_path: str = ""
    default_workspace: str = ""
    project_scan_dirs: list[str] = field(default_factory=list)
    default_mode: str = ""
    default_model: str = ""
    sandbox: bool = False
    skip_permissions: bool = True
    timeout_seconds: int = 600
    excluded_session_ids: set[str] = field(default_factory=set)


def load_config(env_path: Optional[str] = None) -> BridgeConfig:
    """Load bridge configuration from .env and process environment."""
    target_env = env_path or os.path.join(BASE_DIR, ".env")
    if os.path.exists(target_env):
        load_dotenv(target_env, override=False)

    app_data_dir = (os.getenv("AGY_APP_DATA_DIR") or "antigravity-cli").strip()
    default_ws_raw = os.getenv("DEFAULT_WORKSPACE") or "~/.gemini/antigravity/scratch"
    default_ws = os.path.abspath(os.path.expanduser(default_ws_raw))

    raw_chat_ids = os.getenv("ALLOWED_CHAT_IDS") or os.getenv("ALLOWED_CHAT_ID") or ""
    raw_db = os.getenv("AGY_DB_PATH") or f"~/.gemini/{app_data_dir}/conversation_summaries.db"
    raw_state = os.getenv("STATE_PATH") or os.path.join(BASE_DIR, "state.json")

    raw_timeout = (os.getenv("AGY_TIMEOUT_SECONDS") or "600").strip()
    try:
        timeout_seconds = max(0, int(raw_timeout))
    except ValueError:
        timeout_seconds = 600

    default_mode = (os.getenv("AGY_MODE") or "").strip()
    if default_mode == "default":
        default_mode = ""

    return BridgeConfig(
        bot_token=(os.getenv("TELEGRAM_BOT_TOKEN") or "").strip(),
        allowed_chat_ids=_parse_csv_ints(raw_chat_ids),
        agy_bin=resolve_agy_bin(os.getenv("AGY_BIN") or ""),
        app_data_dir=app_data_dir,
        db_path=os.path.abspath(os.path.expanduser(raw_db)),
        state_path=os.path.abspath(os.path.expanduser(raw_state)),
        default_workspace=default_ws,
        project_scan_dirs=_parse_scan_dirs(os.getenv("PROJECT_SCAN_DIRS") or "", default_ws),
        default_mode=default_mode,
        default_model=(os.getenv("AGY_MODEL") or "").strip(),
        sandbox=_parse_bool(os.getenv("AGY_SANDBOX"), default=False),
        skip_permissions=_parse_bool(os.getenv("AGY_SKIP_PERMISSIONS"), default=True),
        timeout_seconds=timeout_seconds,
        excluded_session_ids=_parse_csv_strings(os.getenv("EXCLUDED_SESSION_IDS") or ""),
    )


# Runtime state shared across handlers
CONFIG: BridgeConfig = load_config()
CHAT_LOCKS: dict[int, asyncio.Lock] = {}
ACTIVE_PROCESSES: dict[int, asyncio.subprocess.Process] = {}


def get_chat_lock(chat_id: int) -> asyncio.Lock:
    """Return a per-chat lock to serialize agent executions."""
    if chat_id not in CHAT_LOCKS:
        CHAT_LOCKS[chat_id] = asyncio.Lock()
    return CHAT_LOCKS[chat_id]


def is_authorized(chat_id: int, config: Optional[BridgeConfig] = None) -> bool:
    """Allow access only to explicitly configured Telegram chat IDs."""
    cfg = config or CONFIG
    return bool(cfg.allowed_chat_ids) and chat_id in cfg.allowed_chat_ids


# ==============================================================================
# DATABASE & SESSION STATE HELPERS
# ==============================================================================

def _parse_workspace_uris(raw_ws: Any, fallback: str) -> str:
    """Extract the primary filesystem folder from a JSON workspace_uris column."""
    if not raw_ws:
        return fallback
    if isinstance(raw_ws, str):
        try:
            parsed = json.loads(raw_ws)
            if isinstance(parsed, list) and parsed:
                return str(parsed[0]).replace("file://", "").strip() or fallback
        except Exception:
            cleaned = raw_ws.replace("file://", "").strip()
            return cleaned or fallback
    return fallback


def _get_db_connection(db_path: str) -> Optional[sqlite3.Connection]:
    """Open a read-only-safe SQLite connection to conversation_summaries.db."""
    if not db_path or not os.path.exists(db_path):
        return None
    try:
        return sqlite3.connect(db_path, timeout=5)
    except Exception as exc:
        logger.error("Không thể mở DB %s: %s", db_path, exc)
        return None


def _row_to_session(row: tuple[Any, ...], fallback_folder: str) -> dict[str, Any]:
    """Convert a DB query row into a normalized session dict."""
    cid, title, ws, lm = row[0], row[1], row[2], row[3] if len(row) > 3 else ""
    folder = _parse_workspace_uris(ws, fallback_folder)
    return {
        "id": cid,
        "title": (title or "").strip() or "Phiên chưa đặt tên",
        "folder": folder,
        "time": lm,
    }


def get_recent_sessions(config: Optional[BridgeConfig] = None, limit: int = 8) -> list[dict[str, Any]]:
    """Return recent Antigravity conversations ordered by last_modified_time."""
    cfg = config or CONFIG
    conn = _get_db_connection(cfg.db_path)
    if not conn:
        return []
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT conversation_id, title, workspace_uris, last_modified_time
            FROM conversation_summaries
            WHERE title != '' AND title IS NOT NULL
            ORDER BY last_modified_time DESC
            LIMIT ?
            """,
            (limit + len(cfg.excluded_session_ids),),
        )
        sessions = []
        for row in cursor.fetchall():
            if row[0] in cfg.excluded_session_ids:
                continue
            sessions.append(_row_to_session(row, cfg.default_workspace))
            if len(sessions) >= limit:
                break
        return sessions
    except Exception as exc:
        logger.error("Lỗi khi truy vấn sessions: %s", exc)
        return []
    finally:
        conn.close()


def get_session_info(cid: str, config: Optional[BridgeConfig] = None) -> Optional[dict[str, Any]]:
    """Fetch metadata for one conversation by ID."""
    cfg = config or CONFIG
    conn = _get_db_connection(cfg.db_path)
    if not conn:
        return None
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT conversation_id, title, workspace_uris, last_modified_time
            FROM conversation_summaries
            WHERE conversation_id = ?
            """,
            (cid,),
        )
        row = cursor.fetchone()
        return _row_to_session(row, cfg.default_workspace) if row else None
    except Exception as exc:
        logger.error("Lỗi khi lấy session %s: %s", cid, exc)
        return None
    finally:
        conn.close()


def get_latest_session_for_project(project_path: str, config: Optional[BridgeConfig] = None) -> Optional[str]:
    """Find the most recent conversation_id associated with project_path."""
    cfg = config or CONFIG
    conn = _get_db_connection(cfg.db_path)
    if not conn:
        return None
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT conversation_id
            FROM conversation_summaries
            WHERE workspace_uris LIKE ? AND title != ''
            ORDER BY last_modified_time DESC
            LIMIT 10
            """,
            (f"%{project_path}%",),
        )
        for (cid,) in cursor.fetchall():
            if cid not in cfg.excluded_session_ids:
                return cid
        return None
    except Exception:
        return None
    finally:
        conn.close()


def get_latest_session_global(config: Optional[BridgeConfig] = None) -> Optional[dict[str, Any]]:
    """Return the most recent conversation across all workspaces."""
    cfg = config or CONFIG
    conn = _get_db_connection(cfg.db_path)
    if not conn:
        return None
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT conversation_id, title, workspace_uris, last_modified_time
            FROM conversation_summaries
            ORDER BY last_modified_time DESC
            LIMIT 10
            """
        )
        for row in cursor.fetchall():
            if row[0] not in cfg.excluded_session_ids:
                return _row_to_session(row, cfg.default_workspace)
        return None
    except Exception as exc:
        logger.error("Lỗi lấy session mới nhất: %s", exc)
        return None
    finally:
        conn.close()


def get_project_id_for_folder(project_path: str, config: Optional[BridgeConfig] = None) -> Optional[str]:
    """Return a known non-default project_id for project_path if present in DB."""
    cfg = config or CONFIG
    conn = _get_db_connection(cfg.db_path)
    if not conn:
        return None
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT project_id
            FROM conversation_summaries
            WHERE workspace_uris LIKE ?
              AND project_id != ''
              AND project_id != 'default-cli-project'
              AND project_id != 'outside-of-project'
            ORDER BY last_modified_time DESC
            LIMIT 1
            """,
            (f"%{project_path}%",),
        )
        row = cursor.fetchone()
        return row[0] if row else None
    except Exception:
        return None
    finally:
        conn.close()


def get_distinct_projects(config: Optional[BridgeConfig] = None) -> list[dict[str, str]]:
    """Discover project directories from Antigravity DB and configured scan dirs."""
    cfg = config or CONFIG
    seen: set[str] = set()
    projects: list[dict[str, str]] = []
    ignored_roots = {os.path.abspath(os.path.expanduser("~")), cfg.default_workspace}

    def add_project_path(raw_path: str) -> None:
        cleaned = os.path.abspath(os.path.expanduser(raw_path.replace("file://", "").strip()))
        if not cleaned or cleaned in seen or cleaned in ignored_roots:
            return
        if not os.path.isdir(cleaned):
            return
        seen.add(cleaned)
        name = os.path.basename(cleaned.rstrip(os.sep)) or cleaned
        projects.append({"name": name, "path": cleaned})

    # 1. Projects recorded in Antigravity history DB
    conn = _get_db_connection(cfg.db_path)
    if conn:
        try:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT DISTINCT workspace_uris
                FROM conversation_summaries
                WHERE workspace_uris IS NOT NULL AND workspace_uris != '' AND workspace_uris != '[]'
                """
            )
            for (ws,) in cursor.fetchall():
                try:
                    ws_list = json.loads(ws)
                    if isinstance(ws_list, list):
                        for p in ws_list:
                            add_project_path(str(p))
                except Exception:
                    add_project_path(str(ws))
        except Exception as exc:
            logger.error("Lỗi khi lấy projects từ DB: %s", exc)
        finally:
            conn.close()

    # 2. First-level subdirectories in configured scan dirs (helpful on fresh servers)
    for parent in cfg.project_scan_dirs:
        if not os.path.isdir(parent):
            continue
        try:
            for entry in os.scandir(parent):
                if entry.is_dir() and not entry.name.startswith(".") and entry.name not in {"__pycache__", "node_modules"}:
                    add_project_path(entry.path)
        except OSError as exc:
            logger.warning("Không thể quét thư mục %s: %s", parent, exc)

    return sorted(projects, key=lambda item: (item["name"].lower(), item["path"].lower()))


def load_state(state_path: Optional[str] = None) -> dict[str, Any]:
    """Load persisted per-chat state from JSON."""
    target = state_path or CONFIG.state_path
    if os.path.exists(target):
        try:
            with open(target, "r", encoding="utf-8") as fh:
                data = json.load(fh)
                return data if isinstance(data, dict) else {}
        except Exception as exc:
            logger.warning("Không đọc được state %s: %s", target, exc)
    return {}


def save_state(state: dict[str, Any], state_path: Optional[str] = None) -> None:
    """Persist per-chat state to JSON safely."""
    target = state_path or CONFIG.state_path
    try:
        parent = os.path.dirname(target)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(target, "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False, indent=2)
    except Exception as exc:
        logger.error("Lỗi khi lưu state %s: %s", target, exc)


def get_user_session(chat_id: int, config: Optional[BridgeConfig] = None) -> dict[str, Any]:
    """Return active session settings for chat_id, initializing defaults if needed."""
    cfg = config or CONFIG
    state = load_state(cfg.state_path)
    key = str(chat_id)
    entry = state.get(key)
    if isinstance(entry, dict) and entry.get("folder"):
        if entry.get("id") not in cfg.excluded_session_ids:
            return entry

    latest = get_latest_session_global(cfg)
    if latest:
        session = {
            "id": latest["id"],
            "title": latest["title"],
            "folder": latest["folder"],
            "mode": cfg.default_mode,
            "model": cfg.default_model,
        }
    else:
        session = {
            "id": "",
            "title": "Phiên mới",
            "folder": cfg.default_workspace,
            "mode": cfg.default_mode,
            "model": cfg.default_model,
        }
    state[key] = session
    save_state(state, cfg.state_path)
    return session


def set_user_session(
    chat_id: int,
    cid: str,
    title: str = "",
    folder: str = "",
    mode: Optional[str] = None,
    model: Optional[str] = None,
    config: Optional[BridgeConfig] = None,
) -> dict[str, Any]:
    """Update and persist session metadata for chat_id while preserving unspecified options."""
    cfg = config or CONFIG
    state = load_state(cfg.state_path)
    existing = state.get(str(chat_id), {}) if isinstance(state.get(str(chat_id)), dict) else {}

    updated = {
        "id": cid,
        "title": title or existing.get("title") or "Phiên mới",
        "folder": folder or existing.get("folder") or cfg.default_workspace,
        "mode": existing.get("mode", cfg.default_mode) if mode is None else mode,
        "model": existing.get("model", cfg.default_model) if model is None else model,
    }
    state[str(chat_id)] = updated
    save_state(state, cfg.state_path)
    return updated


# ==============================================================================
# AGY HEADLESS EXECUTION & OUTPUT PARSING
# ==============================================================================

def build_subprocess_env() -> dict[str, str]:
    """Prepare environment variables with user bin paths without hardcoded usernames."""
    proc_env = os.environ.copy()
    extra_bins = [
        os.path.expanduser("~/.local/bin"),
        os.path.expanduser("~/.gemini/bin"),
    ]
    current_path = proc_env.get("PATH", "")
    prefix = os.pathsep.join(extra_bins)
    proc_env["PATH"] = f"{prefix}{os.pathsep}{current_path}" if current_path else prefix
    return proc_env


def build_agy_command(
    config: BridgeConfig,
    prompt: str,
    folder: str,
    conversation_id: str = "",
    project_id: Optional[str] = None,
    mode: str = "",
    model: str = "",
) -> list[str]:
    """Build the agy headless command with structured JSON output."""
    cmd = [config.agy_bin, f"--app_data_dir={config.app_data_dir}", "--add-dir", folder]
    if project_id:
        cmd.extend(["--project", project_id])
    if conversation_id and conversation_id not in config.excluded_session_ids:
        cmd.extend(["--conversation", conversation_id])
    if mode and mode != "default":
        cmd.extend(["--mode", mode])
    if model:
        cmd.extend(["--model", model])
    if config.sandbox:
        cmd.append("--sandbox")
    if config.skip_permissions:
        cmd.append("--dangerously-skip-permissions")
    cmd.extend(["-p", prompt, "--output-format", "json"])
    return cmd


def parse_agy_output(stdout_text: str, stderr_text: str, returncode: int) -> dict[str, Any]:
    """Parse agy --output-format json output, falling back safely to raw text."""
    stripped_out = (stdout_text or "").strip()
    stripped_err = (stderr_text or "").strip()

    parsed_obj: Optional[dict[str, Any]] = None
    if stripped_out:
        try:
            candidate = json.loads(stripped_out)
            if isinstance(candidate, dict):
                parsed_obj = candidate
        except json.JSONDecodeError:
            # Handle any extra stdout lines before the final JSON envelope
            for line in reversed(stripped_out.splitlines()):
                line = line.strip()
                if not line.startswith("{"):
                    continue
                try:
                    candidate = json.loads(line)
                    if isinstance(candidate, dict):
                        parsed_obj = candidate
                        break
                except json.JSONDecodeError:
                    continue

    if parsed_obj is not None:
        return {
            "conversation_id": str(parsed_obj.get("conversation_id") or ""),
            "status": str(parsed_obj.get("status") or ("SUCCESS" if returncode == 0 else "ERROR")),
            "response": str(parsed_obj.get("response") or "").strip(),
            "error": str(parsed_obj.get("error") or "").strip(),
            "duration_seconds": parsed_obj.get("duration_seconds"),
            "usage": parsed_obj.get("usage"),
        }

    return {
        "conversation_id": "",
        "status": "SUCCESS" if returncode == 0 else "ERROR",
        "response": stripped_out,
        "error": stripped_err if returncode != 0 or not stripped_out else "",
        "duration_seconds": None,
        "usage": None,
    }


def is_missing_session_error(error_text: str) -> bool:
    """Detect errors indicating that a resumed conversation ID no longer exists."""
    lowered = (error_text or "").lower()
    return any(marker in lowered for marker in ("trajectory not found", "not_found", "conversation not found"))


async def _run_agy_subprocess(cmd: list[str], cwd: str, chat_id: int, timeout_seconds: int) -> tuple[int, str, str]:
    """Run agy subprocess, tracking it for /cancel and enforcing optional timeout."""
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=cwd,
        env=build_subprocess_env(),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    ACTIVE_PROCESSES[chat_id] = proc
    try:
        if timeout_seconds > 0:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_seconds)
        else:
            stdout_b, stderr_b = await proc.communicate()
        return (
            proc.returncode or 0,
            stdout_b.decode("utf-8", errors="replace"),
            stderr_b.decode("utf-8", errors="replace"),
        )
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise
    finally:
        if ACTIVE_PROCESSES.get(chat_id) is proc:
            ACTIVE_PROCESSES.pop(chat_id, None)


def _format_agy_result(parsed: dict[str, Any], agy_bin: str = "") -> str:
    """Format parsed agy result into a clean Markdown/text response."""
    if parsed["response"]:
        if parsed["status"] != "SUCCESS" and parsed["error"]:
            return f"{parsed['response']}\n\n⚠️ **Cảnh báo:** {parsed['error']}"
        return parsed["response"]
    if parsed["error"]:
        if "Electron/Chromium" in parsed["error"]:
            return (
                "⚠️ **AGY_BIN đang trỏ nhầm vào bản Antigravity IDE (Electron)** thay vì Antigravity CLI:\n"
                f"{agy_bin}\n\n"
                "👉 Sếp sửa `AGY_BIN` trong `.env` thành `~/.local/bin/agy` "
                "(hoặc cài CLI bằng `curl -fsSL https://antigravity.google/cli/install.sh | bash`) "
                "rồi chạy `sudo systemctl restart antigravity-bot` ạ."
            )
        return f"⚠️ **Thông báo từ Antigravity ({parsed['status']}):**\n{parsed['error']}"
    return "✅ **Antigravity:** Tác vụ đã hoàn tất thành công!"


async def execute_agy(prompt: str, chat_id: int, config: Optional[BridgeConfig] = None) -> str:
    """Execute one prompt via agy CLI and persist the resulting conversation ID."""
    cfg = config or CONFIG
    if not os.path.exists(cfg.agy_bin):
        return f"❌ Không tìm thấy Antigravity CLI (`agy`) tại `{cfg.agy_bin}`. Sếp kiểm tra lại `AGY_BIN` trong `.env` nhé."

    session = get_user_session(chat_id, cfg)
    cid = session.get("id", "")
    cwd = session.get("folder") or cfg.default_workspace
    mode = session.get("mode", cfg.default_mode)
    model = session.get("model", cfg.default_model)

    if not os.path.isdir(cwd):
        cwd = cfg.default_workspace
        os.makedirs(cwd, exist_ok=True)

    project_id = get_project_id_for_folder(cwd, cfg)
    cmd = build_agy_command(
        cfg,
        prompt=prompt,
        folder=cwd,
        conversation_id=cid,
        project_id=project_id,
        mode=mode,
        model=model,
    )
    logger.info("Chạy agy | chat=%s | cid=%s | cwd=%s | mode=%s | model=%s", chat_id, cid or "NEW", cwd, mode or "default", model or "default")

    try:
        rc, stdout_text, stderr_text = await _run_agy_subprocess(cmd, cwd, chat_id, cfg.timeout_seconds)
        parsed = parse_agy_output(stdout_text, stderr_text, rc)

        # Retry as a fresh conversation if the stored conversation_id was deleted or missing
        if cid and is_missing_session_error(parsed["error"] or stderr_text):
            logger.warning("Phiên %s không tồn tại; tự động tạo phiên mới trong %s", cid, cwd)
            retry_cmd = build_agy_command(
                cfg,
                prompt=prompt,
                folder=cwd,
                conversation_id="",
                project_id=project_id,
                mode=mode,
                model=model,
            )
            rc, stdout_text, stderr_text = await _run_agy_subprocess(retry_cmd, cwd, chat_id, cfg.timeout_seconds)
            parsed = parse_agy_output(stdout_text, stderr_text, rc)
            cid = ""

        new_cid = parsed["conversation_id"] or cid
        if new_cid:
            current_title = session.get("title", "")
            if not cid or current_title in {"", "Phiên mới"} or current_title.startswith("Phiên mới:"):
                clean_title = f"[Telegram] {prompt[:40]}"
            else:
                clean_title = current_title
            set_user_session(chat_id, new_cid, clean_title, cwd, mode=mode, model=model, config=cfg)

        return _format_agy_result(parsed, cfg.agy_bin)
    except asyncio.TimeoutError:
        return f"⏱️ **Quá thời gian chờ ({cfg.timeout_seconds}s).** Em đã dừng lệnh hiện tại để tránh treo server."
    except asyncio.CancelledError:
        return "🛑 Tác vụ đã được hủy."
    except Exception as exc:
        logger.error("Lỗi thực thi agy: %s", exc, exc_info=True)
        return f"❌ **Lỗi thực thi Antigravity:** {exc}"


# ==============================================================================
# TELEGRAM HTML FORMATTER & MESSAGE HELPERS
# ==============================================================================

_FENCE_RE = re.compile(r"```([a-zA-Z0-9_+-]*)[ \t]*\n?(.*?)```", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^\s)]+)\)")
_BOLD_STAR_RE = re.compile(r"\*\*(.+?)\*\*", re.DOTALL)
_BOLD_UNDER_RE = re.compile(r"(?<!\w)__(.+?)__(?!\w)", re.DOTALL)
_STRIKE_RE = re.compile(r"~~(.+?)~~", re.DOTALL)
_ITALIC_STAR_RE = re.compile(r"(?<!\*)\*(?!\s)([^*\n]+?)(?<!\s)\*(?!\*)")
_ITALIC_UNDER_RE = re.compile(r"(?<!\w)_(?!\s)([^_\n]+?)(?<!\s)_(?!\w)")
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*$", re.MULTILINE)
_QUOTE_RE = re.compile(r"^\s*&gt;\s?(.*)$", re.MULTILINE)
_BULLET_RE = re.compile(r"^\s*[-*]\s+(.+)$", re.MULTILINE)
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def strip_html_tags(text: str) -> str:
    """Convert Telegram HTML back to clean plain text for fallback delivery."""
    return html.unescape(_HTML_TAG_RE.sub("", text))


def split_markdown_chunks(text: str, max_len: int = 3200) -> list[str]:
    """Split Markdown into chunks <= max_len while preserving fenced code blocks."""
    raw = (text or "").strip()
    if not raw:
        return ["(Tác vụ đã hoàn tất)"]
    if len(raw) <= max_len:
        return [raw]

    chunks: list[str] = []
    current_lines: list[str] = []
    current_len = 0
    open_fence_lang: Optional[str] = None

    for line in raw.splitlines():
        stripped = line.lstrip()
        # Handle single lines longer than max_len
        if len(line) > max_len:
            if current_lines:
                chunk_text = "\n".join(current_lines)
                if open_fence_lang is not None:
                    chunk_text += "\n```"
                chunks.append(chunk_text)
                current_lines = [f"```{open_fence_lang}"] if open_fence_lang is not None else []
                current_len = len(current_lines[0]) if current_lines else 0
            for idx in range(0, len(line), max_len):
                piece = line[idx : idx + max_len]
                if idx + max_len < len(line):
                    chunks.append(piece)
                else:
                    current_lines.append(piece)
                    current_len += len(piece) + 1
            continue

        line_cost = len(line) + (1 if current_lines else 0)
        if current_lines and current_len + line_cost > max_len:
            chunk_text = "\n".join(current_lines)
            if open_fence_lang is not None:
                chunk_text += "\n```"
            chunks.append(chunk_text)
            current_lines = [f"```{open_fence_lang}"] if open_fence_lang is not None else []
            current_len = len(current_lines[0]) if current_lines else 0

        current_lines.append(line)
        current_len += len(line) + 1

        if stripped.startswith("```"):
            if open_fence_lang is None:
                open_fence_lang = stripped[3:].strip()
            else:
                open_fence_lang = None

    if current_lines:
        chunk_text = "\n".join(current_lines)
        if open_fence_lang is not None:
            chunk_text += "\n```"
        chunks.append(chunk_text)

    return chunks or ["(Tác vụ đã hoàn tất)"]


def markdown_to_telegram_html(text: str) -> str:
    """Convert standard Markdown output into clean, safe Telegram HTML."""
    code_blocks: list[tuple[str, str]] = []
    inline_codes: list[str] = []

    def _stash_block(match: re.Match[str]) -> str:
        idx = len(code_blocks)
        lang = match.group(1) or ""
        body = match.group(2).strip("\n")
        code_blocks.append((lang, body))
        return f"\x00CODEBLOCK{idx}\x00"

    def _stash_inline(match: re.Match[str]) -> str:
        idx = len(inline_codes)
        inline_codes.append(match.group(1))
        return f"\x00INLINECODE{idx}\x00"

    working = _FENCE_RE.sub(_stash_block, text or "")
    working = _INLINE_CODE_RE.sub(_stash_inline, working)
    working = html.escape(working, quote=False)

    working = _BULLET_RE.sub(r"• \1", working)
    working = _LINK_RE.sub(
        lambda m: f'<a href="{html.escape(html.unescape(m.group(2)), quote=True)}">{m.group(1)}</a>',
        working,
    )
    working = _BOLD_STAR_RE.sub(r"<b>\1</b>", working)
    working = _BOLD_UNDER_RE.sub(r"<b>\1</b>", working)
    working = _STRIKE_RE.sub(r"<s>\1</s>", working)
    working = _ITALIC_STAR_RE.sub(r"<i>\1</i>", working)
    working = _ITALIC_UNDER_RE.sub(r"<i>\1</i>", working)
    working = _HEADING_RE.sub(
        lambda m: f"<b>{m.group(1).replace('<b>', '').replace('</b>', '')}</b>",
        working,
    )
    working = _QUOTE_RE.sub(
        lambda m: f"▎ <i>{m.group(1).replace('<i>', '').replace('</i>', '')}</i>",
        working,
    )

    for idx, code in enumerate(inline_codes):
        working = working.replace(f"\x00INLINECODE{idx}\x00", f"<code>{html.escape(code, quote=False)}</code>")

    for idx, (lang, body) in enumerate(code_blocks):
        escaped_body = html.escape(body, quote=False)
        if lang and re.fullmatch(r"[a-zA-Z0-9_+-]+", lang):
            replacement = f'<pre><code class="language-{lang}">{escaped_body}</code></pre>'
        else:
            replacement = f"<pre>{escaped_body}</pre>"
        working = working.replace(f"\x00CODEBLOCK{idx}\x00", replacement)

    return working


async def safe_edit_or_reply(update: Update, html_text: str, reply_markup: Optional[InlineKeyboardMarkup] = None) -> None:
    """Safely edit a callback message or send a new HTML reply with clean plain-text fallback."""
    plain_text = strip_html_tags(html_text)
    if update.callback_query:
        try:
            await update.callback_query.edit_message_text(html_text, parse_mode="HTML", reply_markup=reply_markup)
            return
        except BadRequest as exc:
            if "Message is not modified" in str(exc):
                return
            try:
                await update.callback_query.edit_message_text(plain_text, reply_markup=reply_markup)
                return
            except Exception:
                pass
        except Exception:
            pass

    target = update.effective_message or update.message
    if not target:
        return
    try:
        await target.reply_text(html_text, parse_mode="HTML", reply_markup=reply_markup)
    except Exception:
        await target.reply_text(plain_text, reply_markup=reply_markup)


async def send_smart_reply(update: Update, text: str, status_msg: Any = None, is_markdown: bool = True) -> None:
    """Send long responses cleanly in Telegram HTML chunks with plain-text fallback."""
    if status_msg:
        try:
            await status_msg.delete()
        except Exception:
            pass

    target = update.effective_message or update.message
    if not target:
        return

    raw_chunks = split_markdown_chunks(text, max_len=3200)
    for chunk in raw_chunks:
        html_chunk = markdown_to_telegram_html(chunk) if is_markdown else chunk
        if len(html_chunk) > 4096:
            html_chunk = strip_html_tags(html_chunk)[:4096]
            try:
                await target.reply_text(html_chunk)
                continue
            except Exception as exc:
                logger.error("Lỗi gửi tin nhắn Telegram: %s", exc)
                continue
        try:
            await target.reply_text(html_chunk, parse_mode="HTML")
        except Exception:
            try:
                await target.reply_text(strip_html_tags(html_chunk)[:4096])
            except Exception as exc:
                logger.error("Lỗi gửi tin nhắn Telegram: %s", exc)


# ==============================================================================
# TELEGRAM COMMAND HANDLERS
# ==============================================================================

async def _guard_auth(update: Update) -> Optional[int]:
    """Check authorization and return chat_id if authorized, else None."""
    chat = update.effective_chat
    if not chat:
        return None
    if not is_authorized(chat.id):
        logger.warning("Từ chối truy cập trái phép từ chat_id=%s", chat.id)
        if update.effective_message and not update.callback_query:
            await update.effective_message.reply_text("⛔ Bạn không có quyền truy cập bot này.")
        return None
    return chat.id


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /start command."""
    chat_id = await _guard_auth(update)
    if chat_id is None:
        return

    session = get_user_session(chat_id)
    folder = session.get("folder", CONFIG.default_workspace)
    folder_name = os.path.basename(folder.rstrip(os.sep)) or folder
    mode_display = session.get("mode") or "default"
    model_display = session.get("model") or "mặc định"
    title_display = session.get("title", "Phiên mới")

    welcome_text = (
        "👑 <b>Chào Sếp! Em là Antigravity Server Bot.</b>\n\n"
        f"📌 <b>Phiên hiện tại:</b> {html.escape(title_display)}\n"
        f"📁 <b>Dự án:</b> {html.escape(folder_name)}\n"
        f"📂 <b>Thư mục:</b> {html.escape(folder)}\n"
        f"⚙️ <b>Chế độ:</b> {html.escape(mode_display)}  •  <b>Model:</b> {html.escape(model_display)}\n"
        f"⚡ <b>Data dir:</b> {html.escape(CONFIG.app_data_dir)}\n\n"
        "Sếp nhắn yêu cầu trực tiếp vào đây, em sẽ chạy qua Antigravity CLI trên server và gửi kết quả lại cho Sếp.\n\n"
        "👇 <b>Lệnh nhanh:</b>\n"
        "• /projects — Chọn thư mục dự án trên server\n"
        "• /sessions — Chọn phiên chat gần đây\n"
        "• /new — Bắt đầu phiên mới (hoặc /new kèm đường dẫn)\n"
        "• /cd — Chuyển nhanh sang thư mục bất kỳ\n"
        "• /mode hoặc /model — Đổi chế độ chạy &amp; model\n"
        "• /cancel — Dừng tác vụ đang chạy\n"
        "• /status — Kiểm tra trạng thái server"
    )

    keyboard = [
        [
            InlineKeyboardButton("📁 Danh sách Projects", callback_data="nav:projects"),
            InlineKeyboardButton("📋 Các phiên gần đây", callback_data="nav:sessions"),
        ],
        [
            InlineKeyboardButton("➕ Tạo phiên mới", callback_data="nav:new"),
            InlineKeyboardButton("🔄 Đồng bộ phiên mới nhất", callback_data="nav:sync"),
        ],
        [
            InlineKeyboardButton("⚙️ Đổi Mode", callback_data="nav:mode"),
            InlineKeyboardButton("🖥️ Trạng thái Server", callback_data="nav:status"),
        ],
    ]
    await safe_edit_or_reply(update, welcome_text, InlineKeyboardMarkup(keyboard))


async def sync_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Sync with the latest conversation in Antigravity DB."""
    chat_id = await _guard_auth(update)
    if chat_id is None:
        return

    latest = get_latest_session_global()
    if not latest:
        await safe_edit_or_reply(
            update,
            f"⚠️ Chưa có phiên nào trong <b>{html.escape(CONFIG.db_path)}</b>.\n"
            "Sếp có thể nhắn tin trực tiếp hoặc dùng /new để khởi tạo phiên đầu tiên.",
            InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Quay lại Menu", callback_data="nav:start")]]),
        )
        return

    updated = set_user_session(chat_id, latest["id"], latest["title"], latest["folder"])
    folder_name = os.path.basename(updated["folder"].rstrip(os.sep)) or updated["folder"]
    msg = (
        "🔄 <b>ĐÃ ĐỒNG BỘ PHIÊN GẦN NHẤT</b>\n\n"
        f"📌 <b>Tiêu đề:</b> {html.escape(updated['title'])}\n"
        f"📁 <b>Dự án:</b> {html.escape(folder_name)}\n"
        f"📂 <b>Thư mục:</b> {html.escape(updated['folder'])}\n"
        f"🆔 <b>Conversation ID:</b> <code>{html.escape(updated['id'])}</code>"
    )
    keyboard = [[
        InlineKeyboardButton("➕ Tạo phiên mới", callback_data="nav:new"),
        InlineKeyboardButton("📁 Xem Projects", callback_data="nav:projects"),
    ]]
    await safe_edit_or_reply(update, msg, InlineKeyboardMarkup(keyboard))


async def sessions_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Display recent sessions as inline buttons."""
    chat_id = await _guard_auth(update)
    if chat_id is None:
        return

    sessions = get_recent_sessions(limit=8)
    if not sessions:
        await safe_edit_or_reply(
            update,
            "⚠️ Chưa tìm thấy phiên nào trong database.\nSếp hãy dùng /projects hoặc nhắn tin để tạo phiên mới nhé.",
            InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Quay lại Menu", callback_data="nav:start")]]),
        )
        return

    current_id = get_user_session(chat_id).get("id")
    keyboard = []
    for s in sessions:
        prefix = "✅ " if s["id"] == current_id else "📌 "
        folder_name = os.path.basename(s["folder"].rstrip(os.sep)) if s["folder"] else "General"
        keyboard.append([InlineKeyboardButton(f"{prefix}[{folder_name}] {s['title'][:28]}", callback_data=f"s:{s['id']}")])

    keyboard.append([
        InlineKeyboardButton("📁 Xem Projects", callback_data="nav:projects"),
        InlineKeyboardButton("🔄 Làm mới", callback_data="nav:sessions"),
    ])
    await safe_edit_or_reply(update, "📋 <b>CÁC PHIÊN GẦN ĐÂY CỦA ANTIGRAVITY</b>\n\nChọn phiên muốn tiếp tục:", InlineKeyboardMarkup(keyboard))


async def projects_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Display discovered project directories as inline buttons."""
    chat_id = await _guard_auth(update)
    if chat_id is None:
        return

    projects = get_distinct_projects()
    if not projects:
        await safe_edit_or_reply(
            update,
            "⚠️ Chưa tìm thấy thư mục dự án nào.\n"
            "Sếp có thể gửi lệnh /cd kèm đường dẫn thư mục, hoặc cập nhật <b>PROJECT_SCAN_DIRS</b> trong file <b>.env</b>.",
            InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Quay lại Menu", callback_data="nav:start")]]),
        )
        return

    context.application.bot_data["projects"] = projects
    keyboard = []
    row = []
    for idx, proj in enumerate(projects):
        row.append(InlineKeyboardButton(f"📁 {proj['name']}", callback_data=f"p:{idx}"))
        if len(row) == 2:
            keyboard.append(row)
            row = []
    if row:
        keyboard.append(row)

    keyboard.append([InlineKeyboardButton("📋 Xem các phiên gần đây", callback_data="nav:sessions")])
    await safe_edit_or_reply(update, "📁 <b>DANH SÁCH DỰ ÁN TRÊN SERVER</b>\n\nSếp chọn dự án muốn làm việc:", InlineKeyboardMarkup(keyboard))


async def current_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show currently selected conversation and workspace."""
    chat_id = await _guard_auth(update)
    if chat_id is None:
        return

    session = get_user_session(chat_id)
    folder = session.get("folder", CONFIG.default_workspace)
    folder_name = os.path.basename(folder.rstrip(os.sep)) or folder
    cid = session.get("id")
    cid_html = f"<code>{html.escape(cid)}</code>" if cid else "<i>Chưa tạo (sẽ tạo ở tin nhắn tới)</i>"
    msg = (
        "🎯 <b>THÔNG TIN PHIÊN HIỆN TẠI</b>\n\n"
        f"📌 <b>Tiêu đề:</b> {html.escape(session.get('title', 'Phiên mới'))}\n"
        f"📁 <b>Dự án:</b> {html.escape(folder_name)}\n"
        f"📂 <b>Thư mục:</b> {html.escape(folder)}\n"
        f"🆔 <b>Conversation ID:</b> {cid_html}\n"
        f"⚙️ <b>Mode:</b> {html.escape(session.get('mode') or 'default')}\n"
        f"🤖 <b>Model:</b> {html.escape(session.get('model') or 'mặc định')}"
    )
    keyboard = [[
        InlineKeyboardButton("📋 Đổi phiên", callback_data="nav:sessions"),
        InlineKeyboardButton("📁 Đổi Project", callback_data="nav:projects"),
    ]]
    await safe_edit_or_reply(update, msg, InlineKeyboardMarkup(keyboard))


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show server runtime health and configuration diagnostics."""
    chat_id = await _guard_auth(update)
    if chat_id is None:
        return

    agy_exists = "✅ Sẵn sàng" if os.path.exists(CONFIG.agy_bin) else "❌ Không tìm thấy"
    db_exists = "✅ Có" if os.path.exists(CONFIG.db_path) else "⚪ Chưa tạo (sẽ có sau lượt chạy đầu)"
    running = "🔄 Đang xử lý 1 tác vụ" if chat_id in ACTIVE_PROCESSES else "🟢 Đang rảnh"

    msg = (
        "🖥️ <b>TRẠNG THÁI SERVER BRIDGE</b>\n\n"
        f"• <b>Trạng thái bot:</b> {running}\n"
        f"• <b>CLI agy:</b> {agy_exists} ({html.escape(CONFIG.agy_bin)})\n"
        f"• <b>App Data Dir:</b> {html.escape(CONFIG.app_data_dir)}\n"
        f"• <b>SQLite DB:</b> {db_exists}\n"
        f"• <b>Sandbox:</b> {CONFIG.sandbox}  •  <b>Auto-skip permissions:</b> {CONFIG.skip_permissions}\n"
        f"• <b>Timeout:</b> {CONFIG.timeout_seconds}s"
    )
    await safe_edit_or_reply(update, msg, InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Quay lại Menu", callback_data="nav:start")]]))


async def new_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Start a fresh conversation in the current or specified directory."""
    chat_id = await _guard_auth(update)
    if chat_id is None:
        return

    session = get_user_session(chat_id)
    folder = session.get("folder") or CONFIG.default_workspace

    if context.args:
        custom_path = os.path.abspath(os.path.expanduser(" ".join(context.args)))
        if not os.path.isdir(custom_path):
            await safe_edit_or_reply(update, f"❌ Thư mục không tồn tại trên server: {html.escape(custom_path)}")
            return
        folder = custom_path

    folder_name = os.path.basename(folder.rstrip(os.sep)) or folder
    set_user_session(chat_id, "", f"Phiên mới: {folder_name}", folder)
    await safe_edit_or_reply(
        update,
        f"✨ <b>Đã chuyển sang phiên mới!</b>\n"
        f"📁 <b>Dự án:</b> {html.escape(folder_name)}\n"
        f"📂 <b>Thư mục:</b> {html.escape(folder)}\n\n"
        "👉 Mời Sếp gửi yêu cầu đầu tiên ạ.",
    )


async def cd_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Change working directory on the server and reset conversation context."""
    chat_id = await _guard_auth(update)
    if chat_id is None:
        return

    if not context.args:
        current_folder = get_user_session(chat_id).get("folder", CONFIG.default_workspace)
        await safe_edit_or_reply(
            update,
            f"📂 <b>Thư mục hiện tại:</b> {html.escape(current_folder)}\n"
            "Cách dùng: <code>/cd /duong/dan/thu/muc</code>",
        )
        return

    target_path = os.path.abspath(os.path.expanduser(" ".join(context.args)))
    if not os.path.isdir(target_path):
        await safe_edit_or_reply(update, f"❌ Không tìm thấy thư mục: {html.escape(target_path)}")
        return

    folder_name = os.path.basename(target_path.rstrip(os.sep)) or target_path
    set_user_session(chat_id, "", f"Phiên mới: {folder_name}", target_path)
    await safe_edit_or_reply(
        update,
        f"✅ <b>Đã chuyển workspace sang:</b>\n{html.escape(target_path)}\n<i>(Đã mở phiên mới tại thư mục này)</i>",
    )


async def mode_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Switch execution mode via argument or inline buttons."""
    chat_id = await _guard_auth(update)
    if chat_id is None:
        return

    if context.args:
        chosen = context.args[0].strip()
        if chosen not in SUPPORTED_MODES:
            await safe_edit_or_reply(update, f"❌ Mode không hợp lệ. Chọn một trong: {', '.join(SUPPORTED_MODES)}")
            return
        session = get_user_session(chat_id)
        mode_val = "" if chosen == "default" else chosen
        set_user_session(chat_id, session.get("id", ""), session.get("title", ""), session.get("folder", ""), mode=mode_val)
        await safe_edit_or_reply(update, f"✅ Đã đổi execution mode sang: <b>{html.escape(chosen)}</b>")
        return

    current_mode = get_user_session(chat_id).get("mode") or "default"
    keyboard = [
        [
            InlineKeyboardButton(f"{'✅ ' if current_mode == m else ''}{m}", callback_data=f"mode:{m}")
            for m in SUPPORTED_MODES[:2]
        ],
        [
            InlineKeyboardButton(f"{'✅ ' if current_mode == m else ''}{m}", callback_data=f"mode:{m}")
            for m in SUPPORTED_MODES[2:]
        ],
    ]
    await safe_edit_or_reply(
        update,
        f"⚙️ <b>Chọn Execution Mode</b> (hiện tại: <b>{html.escape(current_mode)}</b>):",
        InlineKeyboardMarkup(keyboard),
    )


async def model_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Set or view the active model slug."""
    chat_id = await _guard_auth(update)
    if chat_id is None:
        return

    session = get_user_session(chat_id)
    if not context.args:
        current_model = session.get("model") or "mặc định"
        await safe_edit_or_reply(
            update,
            f"🤖 <b>Model hiện tại:</b> {html.escape(current_model)}\n\n"
            "• Đặt model: <code>/model gemini-4-hydrogen-medium</code>\n"
            "• Quay về mặc định: /model default\n"
            "• Xem danh sách model: /model list",
        )
        return

    arg = context.args[0].strip()
    if arg == "list":
        if not os.path.exists(CONFIG.agy_bin):
            await safe_edit_or_reply(update, "❌ Không tìm thấy CLI agy.")
            return
        proc = await asyncio.create_subprocess_exec(
            CONFIG.agy_bin,
            "models",
            env=build_subprocess_env(),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout_b, stderr_b = await proc.communicate()
        out = stdout_b.decode("utf-8", errors="replace").strip() or stderr_b.decode("utf-8", errors="replace").strip()
        await send_smart_reply(update, f"🤖 **Danh sách model khả dụng:**\n```\n{out[:3500]}\n```")
        return

    new_model = "" if arg in {"default", "reset"} else arg
    set_user_session(chat_id, session.get("id", ""), session.get("title", ""), session.get("folder", ""), model=new_model)
    await safe_edit_or_reply(update, f"✅ Đã đặt model: <b>{html.escape(new_model or 'mặc định')}</b>")


async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Terminate the currently running agy process for this chat."""
    chat_id = await _guard_auth(update)
    if chat_id is None:
        return

    proc = ACTIVE_PROCESSES.get(chat_id)
    if not proc:
        await safe_edit_or_reply(update, "🟢 Hiện không có tác vụ nào đang chạy.")
        return

    try:
        proc.terminate()
        await safe_edit_or_reply(update, "🛑 Đã gửi tín hiệu dừng tác vụ Antigravity đang chạy.")
    except Exception as exc:
        await safe_edit_or_reply(update, f"⚠️ Không thể dừng tác vụ: {html.escape(str(exc))}")


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show bot usage guide."""
    chat_id = await _guard_auth(update)
    if chat_id is None:
        return

    help_text = (
        "📖 <b>HƯỚNG DẪN SỬ DỤNG ANTIGRAVITY SERVER BOT</b>\n\n"
        "• /projects — Danh sách thư mục dự án\n"
        "• /sessions — Chọn phiên chat có sẵn\n"
        "• /sync — Đồng bộ với phiên mới nhất\n"
        "• /new — Bắt đầu phiên chat mới (hoặc /new kèm đường dẫn)\n"
        "• /cd — Đổi sang thư mục bất kỳ trên server\n"
        "• /current — Xem phiên &amp; workspace hiện tại\n"
        "• /mode — Chọn chế độ thực thi (default, accept-edits, auto, plan)\n"
        "• /model — Xem hoặc đổi model\n"
        "• /cancel — Dừng lệnh agy đang chạy\n"
        "• /status — Kiểm tra tình trạng bridge trên server\n\n"
        "👉 Nhắn tin văn bản bất kỳ để gửi thẳng vào Antigravity."
    )
    await safe_edit_or_reply(update, help_text)


# ==============================================================================
# CALLBACK & TEXT MESSAGE HANDLERS
# ==============================================================================

async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Route inline keyboard button callbacks."""
    query = update.callback_query
    try:
        await query.answer()
    except Exception:
        pass

    chat_id = await _guard_auth(update)
    if chat_id is None:
        return

    data = query.data or ""
    nav_routes = {
        "nav:start": start_command,
        "nav:sync": sync_command,
        "nav:sessions": sessions_command,
        "nav:projects": projects_command,
        "nav:current": current_command,
        "nav:new": new_command,
        "nav:mode": mode_command,
        "nav:status": status_command,
    }
    if data in nav_routes:
        await nav_routes[data](update, context)
        return

    if data.startswith("mode:"):
        chosen = data[5:]
        if chosen in SUPPORTED_MODES:
            session = get_user_session(chat_id)
            mode_val = "" if chosen == "default" else chosen
            set_user_session(chat_id, session.get("id", ""), session.get("title", ""), session.get("folder", ""), mode=mode_val)
            await safe_edit_or_reply(update, f"✅ Đã đổi execution mode sang: <b>{html.escape(chosen)}</b>")
        return

    if data.startswith("s:"):
        cid = data[2:]
        info = get_session_info(cid)
        if not info:
            await safe_edit_or_reply(update, "❌ Không tìm thấy thông tin phiên này trong database.")
            return
        set_user_session(chat_id, info["id"], info["title"], info["folder"])
        folder_name = os.path.basename(info["folder"].rstrip(os.sep)) or info["folder"]
        msg = (
            "✅ <b>ĐÃ KẾT NỐI VÀO PHIÊN</b>\n\n"
            f"📌 <b>Tiêu đề:</b> {html.escape(info['title'])}\n"
            f"📁 <b>Dự án:</b> {html.escape(folder_name)}\n"
            f"📂 <b>Thư mục:</b> {html.escape(info['folder'])}"
        )
        keyboard = [[
            InlineKeyboardButton("📋 Đổi phiên khác", callback_data="nav:sessions"),
            InlineKeyboardButton("📁 Xem Projects", callback_data="nav:projects"),
        ]]
        await safe_edit_or_reply(update, msg, InlineKeyboardMarkup(keyboard))
        return

    if data.startswith("p:") or data.startswith("pnew:"):
        is_new = data.startswith("pnew:")
        try:
            idx = int(data.split(":", 1)[1])
            projects = context.application.bot_data.get("projects") or get_distinct_projects()
            selected = projects[idx]
        except Exception:
            await safe_edit_or_reply(update, "❌ Danh sách dự án đã thay đổi, Sếp chạy lại /projects nhé.")
            return

        proj_path, proj_name = selected["path"], selected["name"]
        if is_new:
            set_user_session(chat_id, "", f"Phiên mới: {proj_name}", proj_path)
            await safe_edit_or_reply(
                update,
                f"✨ <b>Đã mở phiên mới cho dự án {html.escape(proj_name)}!</b>\n"
                f"📂 <b>Thư mục:</b> {html.escape(proj_path)}\n\n"
                "👉 Mời Sếp gửi yêu cầu đầu tiên ạ.",
            )
            return

        latest_cid = get_latest_session_for_project(proj_path)
        keyboard = []
        if latest_cid:
            keyboard.append([InlineKeyboardButton(f"🔄 Tiếp tục phiên gần nhất ({proj_name})", callback_data=f"s:{latest_cid}")])
        keyboard.append([InlineKeyboardButton(f"➕ Bắt đầu phiên mới ({proj_name})", callback_data=f"pnew:{idx}")])
        keyboard.append([InlineKeyboardButton("🔙 Quay lại danh sách", callback_data="nav:projects")])
        await safe_edit_or_reply(
            update,
            f"📁 <b>DỰ ÁN: {html.escape(proj_name)}</b>\n"
            f"📂 <b>Thư mục:</b> {html.escape(proj_path)}\n\n"
            "Sếp chọn cách làm việc:",
            InlineKeyboardMarkup(keyboard),
        )


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Forward incoming Telegram text prompts to agy and stream status back."""
    chat_id = await _guard_auth(update)
    if chat_id is None:
        return

    text = update.effective_message.text.strip() if update.effective_message and update.effective_message.text else ""
    if not text:
        return

    lock = get_chat_lock(chat_id)
    if lock.locked():
        await update.effective_message.reply_text("⏳ Em đang xử lý yêu cầu trước của Sếp. Đợi xong lượt này hoặc bấm /cancel nếu muốn hủy ạ.")
        return

    async with lock:
        session = get_user_session(chat_id)
        session_title = session.get("title", "Phiên mới")
        try:
            status_msg = await update.effective_message.reply_text(f"⏳ Antigravity đang xử lý trong phiên: {session_title}...")
        except Exception:
            status_msg = None

        is_running = True

        async def keep_typing() -> None:
            while is_running:
                try:
                    await context.bot.send_chat_action(chat_id=chat_id, action="typing")
                except Exception:
                    pass
                await asyncio.sleep(4)

        typing_task = asyncio.create_task(keep_typing())
        try:
            result = await execute_agy(text, chat_id)
        finally:
            is_running = False
            typing_task.cancel()

        await send_smart_reply(update, result, status_msg=status_msg)


async def global_error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Log unhandled exceptions without crashing the polling loop."""
    logger.error("Lỗi không mong muốn: %s", context.error, exc_info=context.error)


def main() -> None:
    """Start the Telegram bot long-polling loop."""
    global CONFIG
    CONFIG = load_config()

    if not CONFIG.bot_token:
        print("❌ Lỗi: TELEGRAM_BOT_TOKEN chưa được cấu hình trong .env")
        sys.exit(1)
    if not CONFIG.allowed_chat_ids:
        print("❌ Lỗi: ALLOWED_CHAT_IDS chưa được cấu hình trong .env (bắt buộc để bảo vệ server)")
        sys.exit(1)

    logger.info("🚀 Antigravity Server Telegram Bridge đang khởi động...")
    logger.info("   - Allowed Chat IDs: %s", sorted(CONFIG.allowed_chat_ids))
    logger.info("   - Antigravity CLI: %s", CONFIG.agy_bin)
    logger.info("   - App Data Dir: %s", CONFIG.app_data_dir)
    logger.info("   - DB Path: %s", CONFIG.db_path)

    app = ApplicationBuilder().token(CONFIG.bot_token).build()
    for name, handler in (
        ("start", start_command),
        ("sync", sync_command),
        ("projects", projects_command),
        ("project", projects_command),
        ("sessions", sessions_command),
        ("session", sessions_command),
        ("current", current_command),
        ("status", status_command),
        ("new", new_command),
        ("cd", cd_command),
        ("mode", mode_command),
        ("model", model_command),
        ("cancel", cancel_command),
        ("help", help_command),
    ):
        app.add_handler(CommandHandler(name, handler))

    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.TEXT & (~filters.COMMAND), handle_message))
    app.add_error_handler(global_error_handler)
    app.run_polling()


if __name__ == "__main__":
    main()
