# FormatKeep OCR Studio

Hệ thống chuyển đổi **Ảnh / Scan / PDF → Word (.docx) & Excel (.xlsx)** giữ nguyên bố cục, bảng gộp ô (`rowspan`/`colspan`), tiêu đề 2 cột và tiếng Việt UTF-8, tích hợp sẵn hệ thống **tính lượt dùng (Credits) & thanh toán tự động VietQR**.

## Chạy nhanh tại máy (Local)
1. Nhấp đúp [Run_OCR_Studio.bat](Run_OCR_Studio.bat) (hoặc chạy `uvicorn app.main:app --port 8088` trong `backend/`).
2. Trình duyệt mở `http://127.0.0.1:8088`.
3. Mặc định có **3 lượt miễn phí**. Để nhận diện bảng gộp ô & tiêu đề 2 cột chuẩn 99%, bấm nút góc trên phải nhập **Gemini API Key** (hoặc điền vào `.env` khi deploy lên server).

## Cấu hình thu tiền online (PayOS / SePay + VietQR)
1. Copy `.env.example` thành `.env` và điền:
   - `GEMINI_API_KEY=...`
   - `VIETQR_BANK_ID=MB` (hoặc VCB, TCB, ACB...)
   - `VIETQR_ACCOUNT_NO=...`
   - `VIETQR_ACCOUNT_NAME=...`
   - `PAYMENT_WEBHOOK_SECRET=...`
   - `ALLOW_DEMO_PAYMENT=false` (khi chạy thật online)
2. Trỏ Webhook của **SePay / PayOS** về: `POST https://domain-cua-ban/api/payment/webhook`. Hệ thống tự đối chiếu mã `OCRxxxxxx` trong nội dung chuyển khoản và cộng lượt ngay lập tức.
