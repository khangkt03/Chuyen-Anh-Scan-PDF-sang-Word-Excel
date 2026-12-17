# VietOCR Studio — Trần Duy Khang

Hệ thống chuyển đổi **Ảnh / Scan / PDF → Word (.docx) & Excel (.xlsx)** giữ nguyên bố cục, bảng gộp ô (`rowspan`/`colspan`), tiêu đề 2 cột và tiếng Việt UTF-8, tích hợp **Đăng nhập Google**, **giới hạn lượt miễn phí (3 lượt/ngày, tối đa 10 trang/lần)** & **thanh toán tự động VietQR**.

---

## 1. Thông tin Hạ tầng & Tài khoản (Lưu trữ để khôi phục khi đổi máy)

| Hạng mục | Chi tiết |
| :--- | :--- |
| **GitHub Repo** | `https://github.com/khangkt03/Chuyen-Anh-Scan-PDF-sang-Word-Excel` (Tài khoản GitHub: `khangkt03`) |
| **Live App (Render)** | `https://vietocr-studio.onrender.com/` |
| **Render Dashboard** | `https://dashboard.render.com/web/srv-dchmuvqjnfac73bfak80` (Đăng nhập bằng GitHub `khangkt03` / Email `duykhangkt03@gmail.com`) |
| **Runtime & Gói** | **Docker** ([Dockerfile](Dockerfile) + [render.yaml](render.yaml)), Render gói **Free** (`$0/tháng`, `0.1 CPU`, `512 MB RAM`, tự ngủ sau 15 phút không truy cập) |
| **Database** | **SQLite** lưu tại `backend/data/ocr_saas.db` (tự tạo khi app khởi động). *Lưu ý: Trên Render Free chưa gắn Persistent Disk nên dữ liệu DB sẽ reset sau mỗi lần redeploy.* |
| **Google Login (OAuth 2.0)** | Dùng **Google Identity Services (GIS)** trong **Google Cloud Console** → Project `My First Project` (`organic-dryad-485103-i7`), tài khoản Google quản lý: `hahamh03@gmail.com`.<br>Authorized JavaScript origins:<br>• `http://127.0.0.1:8088`<br>• `http://localhost:8088`<br>• `https://vietocr-studio.onrender.com` |

---

## 2. Cấu hình Biến môi trường (`.env` ở Local & Render → Environment)

Copy [.env.example](.env.example) thành `.env` khi chạy trên máy mới (hoặc điền trong tab **Environment** trên Render Dashboard):

```env
# Google Sign-In Client ID (lấy tại Google Cloud Console -> Google Auth Platform -> Clients)
GOOGLE_CLIENT_ID=<client-id>.apps.googleusercontent.com

# Gemini Vision API Key (tùy chọn - có thể nhập trực tiếp trên giao diện web)
GEMINI_API_KEY=

# Cấu hình ngân hàng nhận VietQR
VIETQR_BANK_ID=MB
VIETQR_ACCOUNT_NO=0000000000
VIETQR_ACCOUNT_NAME=TEN CHU TAI KHOAN

# Bảo mật Webhook SePay / PayOS (để trống nếu test local)
PAYMENT_WEBHOOK_SECRET=

# Đặt false khi thu tiền thật online
ALLOW_DEMO_PAYMENT=true
```

> **Lưu ý bảo mật:** File `.env` và `backend/data/*.db` đã được đưa vào `.gitignore`, không bao giờ push lên GitHub.

---

## 3. Cài đặt & Chạy lại từ đầu trên máy mới

```powershell
git clone https://github.com/khangkt03/Chuyen-Anh-Scan-PDF-sang-Word-Excel.git
cd Chuyen-Anh-Scan-PDF-sang-Word-Excel

# Tạo môi trường ảo Python 3.12+
python -m venv .venv
.\.venv\Scripts\pip install -r backend\requirements.txt

# Tạo file .env từ mẫu và điền GOOGLE_CLIENT_ID
copy .env.example .env

# Chạy server local (http://127.0.0.1:8088)
cd backend
..\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8088
```

Hoặc nhấp đúp [Run_OCR_Studio.bat](Run_OCR_Studio.bat) sau khi đã cài `.venv`.

### Chạy kiểm thử tự động
```powershell
cd backend
..\.venv\Scripts\python.exe -m pytest -q
```

---

## 4. Thu tiền online tự động (VietQR Webhook)
Trỏ Webhook của **SePay / PayOS** về:
`POST https://vietocr-studio.onrender.com/api/payment/webhook`
(kèm header `X-Webhook-Secret` khớp với `PAYMENT_WEBHOOK_SECRET`). Hệ thống tự đối chiếu mã `OCRxxxxxx` trong nội dung chuyển khoản và cộng lượt ngay lập tức.
