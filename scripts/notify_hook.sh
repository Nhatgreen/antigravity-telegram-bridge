#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
PYTHON_BIN="$REPO_DIR/.venv/bin/python3"
if [ ! -x "$PYTHON_BIN" ]; then
    PYTHON_BIN="python3"
fi

# Đọc payload JSON từ stdin của Antigravity Stop hook
PAYLOAD="$(cat || true)"

# Trích xuất thông tin ngắn gọn (không làm fail agent loop nếu lỗi mạng)
MSG="$(
    PAYLOAD_JSON="$PAYLOAD" "$PYTHON_BIN" - <<'PY' 2>/dev/null || true
import html, json, os

raw = os.environ.get("PAYLOAD_JSON", "").strip()
data = json.loads(raw) if raw else {}
reason = html.escape(str(data.get("terminationReason", "DONE")))
cwd = html.escape(str(data.get("cwd", "")))
prompt = (data.get("lastUserInput") or "").strip().replace("\n", " ")
if len(prompt) > 120:
    prompt = prompt[:117] + "..."
err = (data.get("error") or "").strip()

lines = ["🤖 <b>Antigravity đã hoàn tất lượt chạy</b>", f"• <b>Trạng thái:</b> {reason}"]
if cwd:
    lines.append(f"• <b>Thư mục:</b> {cwd}")
if prompt:
    lines.append(f"• <b>Yêu cầu:</b> {html.escape(prompt)}")
if err:
    lines.append(f"• <b>Lỗi:</b> {html.escape(err)}")
print("\n".join(lines))
PY
)"

if [ -n "$MSG" ]; then
    "$PYTHON_BIN" "$REPO_DIR/tele_notify.py" "$MSG" >/dev/null 2>&1 || true
fi

# Hợp đồng Stop hook yêu cầu JSON stdout có trường decision
printf '{"decision":"allow"}\n'
