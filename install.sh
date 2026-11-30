#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

echo "======================================================="
echo "   CÀI ĐẶT ANTIGRAVITY <-> TELEGRAM BRIDGE (SERVER)   "
echo "======================================================="
echo ""

# 1. Kiểm tra Python 3
if ! command -v python3 >/dev/null 2>&1; then
    echo "❌ Không tìm thấy python3. Vui lòng cài Python 3.10+ trước."
    exit 1
fi

# 2. Tạo virtual environment & cài dependencies
if [ ! -d ".venv" ]; then
    echo "📦 Đang tạo Python virtual environment (.venv)..."
    python3 -m venv .venv
fi

echo "📥 Đang cài đặt thư viện từ requirements.txt..."
.venv/bin/pip install --upgrade pip >/dev/null
.venv/bin/pip install -r requirements.txt

# 3. Dò tìm agy CLI (ưu tiên ~/.local/bin/agy trước để tránh lấy nhầm launcher IDE /usr/bin/agy)
DETECTED_AGY=""
for candidate in "$HOME/.local/bin/agy" "$HOME/.gemini/bin/agy"; do
    if [ -x "$candidate" ]; then
        DETECTED_AGY="$candidate"
        break
    fi
done
if [ -z "$DETECTED_AGY" ]; then
    DETECTED_AGY="$(command -v agy || true)"
fi

if [ -n "$DETECTED_AGY" ]; then
    echo "✅ Đã tìm thấy agy tại: $DETECTED_AGY"
    if ! timeout 3 "$DETECTED_AGY" --help </dev/null 2>&1 | grep -q -- "--output-format"; then
        echo "⚠️  CẢNH BÁO: '$DETECTED_AGY' không giống Antigravity CLI (có thể là launcher Antigravity IDE Electron)!"
        echo "    Hãy cài Antigravity CLI bằng: curl -fsSL https://antigravity.google/cli/install.sh | bash"
    fi
else
    echo "⚠️  Chưa tìm thấy 'agy' trong ~/.local/bin/agy hoặc PATH."
    echo "    Bạn vẫn có thể cấu hình AGY_BIN sau trong .env."
fi

# 4. Thiết lập file .env
WRITE_ENV=true
if [ -f ".env" ]; then
    read -r -p "ℹ️  Đã có file .env. Bạn có muốn ghi đè cấu hình mới? [y/N]: " OVERWRITE
    if [[ ! "${OVERWRITE:-n}" =~ ^[Yy]$ ]]; then
        WRITE_ENV=false
        echo "⏭️  Giữ nguyên file .env hiện tại."
    fi
fi

if [ "$WRITE_ENV" = true ]; then
    echo ""
    while true; do
        read -r -p "👉 1. Nhập Telegram Bot Token (từ @BotFather): " BOT_TOKEN
        BOT_TOKEN="$(echo "$BOT_TOKEN" | xargs)"
        [ -n "$BOT_TOKEN" ] && break
        echo "⚠️  Bot Token không được để trống!"
    done

    while true; do
        read -r -p "👉 2. Nhập Telegram User/Chat ID được phép (từ @userinfobot, nhiều ID cách nhau dấu phẩy): " CHAT_IDS
        CHAT_IDS="$(echo "$CHAT_IDS" | xargs)"
        [ -n "$CHAT_IDS" ] && break
        echo "⚠️  Chat ID không được để trống để đảm bảo bảo mật!"
    done

    echo "👉 3. Chọn chế độ dữ liệu Antigravity trên máy này:"
    echo "      1) antigravity-cli (Khuyên dùng cho Linux Server headless)"
    echo "      2) antigravity     (Nếu có chạy Antigravity Desktop App và muốn đồng bộ UI)"
    read -r -p "   Chọn [1/2, mặc định 1]: " MODE_CHOICE
    if [ "${MODE_CHOICE:-1}" = "2" ]; then
        APP_DATA_DIR="antigravity"
    else
        APP_DATA_DIR="antigravity-cli"
    fi

    DEFAULT_WS="$HOME/.gemini/antigravity/scratch"
    read -r -p "👉 4. Workspace mặc định [Enter = $DEFAULT_WS]: " INPUT_WS
    DEFAULT_WS="${INPUT_WS:-$DEFAULT_WS}"

    DEFAULT_SCAN="$HOME/projects:$DEFAULT_WS"
    read -r -p "👉 5. Các thư mục chứa dự án để quét ở /projects [Enter = $DEFAULT_SCAN]: " INPUT_SCAN
    PROJECT_SCAN="${INPUT_SCAN:-$DEFAULT_SCAN}"

    read -r -p "👉 6. Bật sandbox cho agy (--sandbox)? [y/N]: " SANDBOX_CHOICE
    if [[ "${SANDBOX_CHOICE:-n}" =~ ^[Yy]$ ]]; then
        AGY_SANDBOX="true"
    else
        AGY_SANDBOX="false"
    fi

    cat <<EOF > .env
TELEGRAM_BOT_TOKEN="$BOT_TOKEN"
ALLOWED_CHAT_IDS="$CHAT_IDS"
AGY_BIN="$DETECTED_AGY"
AGY_APP_DATA_DIR="$APP_DATA_DIR"
DEFAULT_WORKSPACE="$DEFAULT_WS"
PROJECT_SCAN_DIRS="$PROJECT_SCAN"
AGY_MODE=""
AGY_MODEL=""
AGY_SANDBOX="$AGY_SANDBOX"
AGY_SKIP_PERMISSIONS="true"
AGY_TIMEOUT_SECONDS="600"
STATE_PATH=""
EXCLUDED_SESSION_IDS=""
EOF
    chmod 600 .env
    echo "✅ Đã lưu .env (chmod 600)."
fi

# 5. Sinh file systemd service theo đúng user và đường dẫn hiện tại
CURRENT_USER="$(id -un)"
PYTHON_BIN="$SCRIPT_DIR/.venv/bin/python3"
RENDERED_SERVICE="$SCRIPT_DIR/deploy/antigravity-bot.service"

sed \
    -e "s|{{USER}}|$CURRENT_USER|g" \
    -e "s|{{HOME}}|$HOME|g" \
    -e "s|{{WORKDIR}}|$SCRIPT_DIR|g" \
    -e "s|{{PYTHON_BIN}}|$PYTHON_BIN|g" \
    "$SCRIPT_DIR/deploy/antigravity-bot.service.template" > "$RENDERED_SERVICE"

echo ""
echo "✅ Đã tạo file systemd tại: $RENDERED_SERVICE"

# 6. Kiểm tra xác thực agy
source .env 2>/dev/null || true
TARGET_DATA_DIR="${AGY_APP_DATA_DIR:-antigravity-cli}"
if [ ! -d "$HOME/.gemini/$TARGET_DATA_DIR" ]; then
    echo "⚠️  Lưu ý: Chưa thấy thư mục ~/.gemini/$TARGET_DATA_DIR."
    echo "    Hãy chạy 'agy' một lần trên terminal server để đăng nhập tài khoản Google trước khi chat qua Telegram."
fi

# 7. Tùy chọn cài đặt systemd service
echo ""
read -r -p "🚀 Bạn có muốn cài và khởi chạy systemd service (cần sudo) ngay bây giờ? [y/N]: " INSTALL_SVC
if [[ "${INSTALL_SVC:-n}" =~ ^[Yy]$ ]]; then
    sudo cp "$RENDERED_SERVICE" /etc/systemd/system/antigravity-bot.service
    sudo systemctl daemon-reload
    sudo systemctl enable --now antigravity-bot
    echo "✅ Service antigravity-bot đã được kích hoạt!"
    sudo systemctl status antigravity-bot --no-pager -n 10 || true
else
    echo ""
    echo "📌 Khi sẵn sàng chạy nền 24/7, chạy các lệnh sau:"
    echo "   sudo cp \"$RENDERED_SERVICE\" /etc/systemd/system/antigravity-bot.service"
    echo "   sudo systemctl daemon-reload"
    echo "   sudo systemctl enable --now antigravity-bot"
    echo ""
    echo "Hoặc chạy thử trực tiếp:"
    echo "   $PYTHON_BIN \"$SCRIPT_DIR/bot_runner.py\""
fi
