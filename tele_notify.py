"""One-way Telegram notification helper (importable module or standalone CLI)."""

import html
import os
import re
import sys
from typing import Optional

from dotenv import load_dotenv
import requests

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _resolve_target_chat_id(explicit_chat_id: Optional[str] = None) -> str:
    """Resolve destination Telegram chat ID from argument or environment."""
    if explicit_chat_id:
        return explicit_chat_id.strip()
    raw = os.getenv("TELEGRAM_CHAT_ID") or os.getenv("ALLOWED_CHAT_IDS") or os.getenv("ALLOWED_CHAT_ID") or ""
    first = raw.split(",")[0].strip()
    return first


def notify_telegram(
    message: str,
    parse_mode: Optional[str] = "HTML",
    bot_token: Optional[str] = None,
    chat_id: Optional[str] = None,
    env_path: Optional[str] = None,
) -> bool:
    """Send a one-way notification to the configured Telegram chat."""
    target_env = env_path or os.path.join(BASE_DIR, ".env")
    if os.path.exists(target_env):
        load_dotenv(target_env, override=False)

    token = (bot_token or os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
    target_chat = _resolve_target_chat_id(chat_id)

    if not token or token == "your_telegram_bot_token_here":
        print("[Lỗi] TELEGRAM_BOT_TOKEN chưa được cấu hình hợp lệ.", file=sys.stderr)
        return False
    if not target_chat or target_chat == "your_telegram_user_id_here":
        print("[Lỗi] ALLOWED_CHAT_IDS chưa được cấu hình hợp lệ.", file=sys.stderr)
        return False

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload: dict[str, str] = {"chat_id": target_chat, "text": message[:4000]}
    if parse_mode:
        payload["parse_mode"] = parse_mode

    try:
        response = requests.post(url, json=payload, timeout=10)
        res_data = response.json()
        if res_data.get("ok"):
            return True

        # Retry as clean plain text if formatting caused a Telegram 400 error
        if parse_mode and response.status_code == 400:
            payload.pop("parse_mode", None)
            if parse_mode.upper() == "HTML":
                payload["text"] = html.unescape(_HTML_TAG_RE.sub("", payload["text"]))
            retry = requests.post(url, json=payload, timeout=10)
            if retry.json().get("ok"):
                return True

        print(f"[Lỗi] Telegram API: {res_data.get('description')}", file=sys.stderr)
        return False
    except Exception as exc:
        print(f"[Lỗi] Không gửi được Telegram notification: {exc}", file=sys.stderr)
        return False


if __name__ == "__main__":
    text = " ".join(sys.argv[1:]).strip() if len(sys.argv) > 1 else (
        "🚀 <b>Antigravity Server Notification</b>\nKiểm tra gửi thông báo từ tele_notify.py thành công!"
    )
    ok = notify_telegram(text)
    sys.exit(0 if ok else 1)
