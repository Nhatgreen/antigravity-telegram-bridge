# Antigravity Telegram Bridge (Server Edition)

Cầu nối 2 chiều giữa **Telegram Bot** và **Antigravity CLI (`agy`)** dành cho Linux Server (hỗ trợ cả server headless lẫn đồng bộ với Antigravity Desktop App).

## ✨ Tính năng chính

- **Chạy 2 chiều qua Telegram Long-Polling:** Không cần mở port, không cần domain/HTTPS webhook trên server.
- **Bảo mật theo Chat/User ID:** Chỉ phản hồi các ID được khai báo trong `ALLOWED_CHAT_IDS`.
- **Quản lý Project & Session trực quan:**
  - Tự động lấy danh sách project từ lịch sử `conversation_summaries.db` **và** quét thư mục trong `PROJECT_SCAN_DIRS` (hữu ích trên server mới chưa có lịch sử).
  - Bắt chính xác `conversation_id` từ JSON output của `agy --output-format json`.
- **Điều khiển linh hoạt từ xa:** Đổi thư mục làm việc (`/cd`), đổi execution mode (`/mode`), đổi model (`/model`), hủy tác vụ đang chạy (`/cancel`), xem tình trạng server (`/status`).
- **Thông báo 1 chiều & Hook:** Kèm `tele_notify.py` và mẫu `Stop` hook (`scripts/notify_hook.sh`) để tự bắn thông báo về Telegram khi agent làm xong việc.

---

## 📁 Cấu trúc thư mục

```text
antigravity-telegram-bridge/
├── bot_runner.py                       # Bot Telegram 2 chiều gọi agy headless
├── tele_notify.py                      # Module / CLI gửi thông báo 1 chiều
├── install.sh                          # Script cài .venv, cấu hình .env & systemd
├── requirements.txt                    # Thư viện Python cần thiết
├── .env.example                        # Mẫu biến môi trường (không chứa secret)
├── .gitignore                          # Chặn .env, state.json, .venv, logs
├── deploy/
│   ├── antigravity-bot.service.template
│   └── hooks.example.json
├── scripts/
│   └── notify_hook.sh
└── tests/
    └── test_bot_runner.py
```

---

## 🚀 Cài đặt trên Linux Server

### 1. Điều kiện tiên quyết
- Đã cài **Python 3.10+** (`python3`, `python3-venv`) và **Antigravity CLI (`agy`)**.
- **Quan trọng:** Chạy `agy` ít nhất một lần trên terminal của server để hoàn tất đăng nhập tài khoản trước khi bật bot chạy nền:
  ```bash
  agy
  ```
- Đã tạo bot qua `@BotFather` để lấy **Bot Token**, và lấy **User ID** của bạn qua `@userinfobot`.

### 2. Clone repo và chạy trình cài đặt
```bash
git clone https://github.com/Nhatgreen/antigravity-telegram-bridge.git
cd antigravity-telegram-bridge
chmod +x install.sh scripts/notify_hook.sh
./install.sh
```

Script `./install.sh` sẽ tự động:
1. Tạo môi trường ảo `.venv` và cài `requirements.txt`.
2. Hỏi các thông số cần thiết để tạo file `.env` (`chmod 600`).
3. Sinh file `deploy/antigravity-bot.service` theo đúng user và đường dẫn trên server.
4. Hỗ trợ cài và bật service `antigravity-bot` chạy nền 24/7 bằng `systemd`.

---

## 📱 Các lệnh trên Telegram

| Lệnh | Công dụng |
| :--- | :--- |
| `/start` | Mở menu chính và xem trạng thái kết nối |
| `/projects` | Chọn thư mục dự án trên server |
| `/sessions` | Chọn phiên hội thoại gần đây để tiếp tục |
| `/sync` | Đồng bộ nhanh với phiên mới nhất trong database |
| `/new [path]` | Tạo phiên hội thoại mới (tùy chọn đường dẫn) |
| `/cd <path>` | Chuyển workspace sang thư mục bất kỳ trên server |
| `/current` | Xem phiên, workspace, mode, model đang dùng |
| `/mode` | Đổi mode (`default`, `accept-edits`, `auto`, `plan`) |
| `/model [slug\|list\|default]` | Xem danh sách hoặc đổi model |
| `/cancel` | Dừng tác vụ `agy` đang chạy |
| `/status` | Kiểm tra tình trạng `agy`, DB, sandbox, timeout |
| `/help` | Xem hướng dẫn nhanh |

---

## 🔧 Ghi chú cấu hình Server

- **`AGY_APP_DATA_DIR`**:
  - Đặt `antigravity-cli` *(mặc định)* nếu server chỉ chạy CLI headless.
  - Đặt `antigravity` nếu bạn có mở Antigravity Desktop App trên máy đó và muốn đồng bộ phiên chat lên giao diện.
- **`AGY_SANDBOX` & `AGY_SKIP_PERMISSIONS`**:
  - Bot chạy không có giao diện terminal tương tác nên mặc định bật `AGY_SKIP_PERMISSIONS=true` để lệnh không bị treo chờ bấm xác nhận.
  - Nếu muốn giới hạn lệnh terminal an toàn hơn trên server, đặt `AGY_SANDBOX=true` hoặc giới hạn `AGY_MODE=accept-edits` / `plan`.

---

## 🔄 Cập nhật phiên bản mới trên server

```bash
cd /duong/dan/toi/antigravity-telegram-bridge
git pull
.venv/bin/pip install -r requirements.txt
sudo systemctl restart antigravity-bot
```

Xem log realtime:
```bash
journalctl -u antigravity-bot -f
```
