from __future__ import annotations

import contextlib
import gc
import hashlib
import hmac
import json
import os
import re
import tempfile
import threading
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote
from urllib.request import Request as UrlRequest, urlopen

from fastapi import FastAPI, File, Form, Header, HTTPException, Request, Response, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import db
from .engine.docx_builder import build_docx_bytes
from .engine.schema import DocumentIR
from .engine.vision_ocr import inspect_document_pages, iter_document_pages, pdf_bytes_to_page_pngs, process_document
from .engine.xlsx_builder import build_xlsx_bytes

FRONTEND_DIR = Path(__file__).resolve().parent.parent.parent / "frontend"
ENV_FILE = Path(__file__).resolve().parent.parent.parent / ".env"
if ENV_FILE.exists():
    for _line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        _line = _line.strip()
        if _line and not _line.startswith("#") and "=" in _line:
            _k, _v = _line.split("=", 1)
            os.environ.setdefault(_k.strip(), _v.strip())
ALLOWED_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tiff", ".pdf"}
_OCR_JOB_SEM = threading.Semaphore(1)


def _is_low_ram() -> bool:
    return os.getenv("LOW_RAM_MODE", "").strip().lower() in ("1", "true", "yes")


def _cleanup_temp(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except PermissionError:
        gc.collect()
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


async def _save_upload_to_temp(file: UploadFile, suffix: str) -> Path:
    fd, tmp_name = tempfile.mkstemp(prefix="vietocr_", suffix=suffix or ".bin")
    tmp_path = Path(tmp_name)
    total = 0
    try:
        with os.fdopen(fd, "wb") as out:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                total += len(chunk)
    except Exception:
        _cleanup_temp(tmp_path)
        raise
    finally:
        await file.close()
    if total == 0:
        _cleanup_temp(tmp_path)
        raise HTTPException(status_code=400, detail="File rỗng, vui lòng chọn file hợp lệ.")
    return tmp_path


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init_db()
    yield


app = FastAPI(title="FormatKeep OCR Studio", version="1.0.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


SESSION_COOKIE = "vo_session"
FREE_PAGE_LIMIT = 10


class CreateOrderReq(BaseModel):
    package_id: str


class GoogleAuthReq(BaseModel):
    id_token: str | None = None
    demo_email: str | None = None
    demo_name: str | None = None


def _client_ip(request: Request) -> str:
    xff = request.headers.get("x-forwarded-for", "").strip()
    if xff:
        return xff.split(",")[0].strip()
    return (request.client.host if request.client else None) or "127.0.0.1"


def _resolve_actor(request: Request, x_account_id: str | None) -> tuple[dict, str]:
    ip = _client_ip(request)
    token = request.cookies.get(SESSION_COOKIE)
    acc = db.get_account_by_session(token)
    if acc:
        return acc, ip
    return db.resolve_guest_account(x_account_id, ip), ip


def _public_account_payload(acc: dict) -> dict:
    is_guest = bool(acc.get("is_guest", 1))
    has_paid = bool(acc.get("has_paid", 0))
    return {
        "account_id": acc["account_id"],
        "credits": int(acc["credits"]),
        "total_used": int(acc["total_used"]),
        "is_guest": is_guest,
        "is_authenticated": not is_guest,
        "has_paid": has_paid,
        "free_page_limit": None if has_paid else FREE_PAGE_LIMIT,
        "email": acc.get("email"),
        "name": acc.get("name"),
        "avatar_url": acc.get("avatar_url"),
        "has_server_gemini_key": bool(os.getenv("GEMINI_API_KEY", "").strip()),
    }


BANK_NAMES = {
    "970422": "MB Bank (Quân Đội)",
    "MB": "MB Bank (Quân Đội)",
    "970436": "Vietcombank",
    "VCB": "Vietcombank",
    "970407": "Techcombank",
    "TCB": "Techcombank",
    "970415": "VietinBank",
    "ICB": "VietinBank",
    "970418": "BIDV",
    "BIDV": "BIDV",
    "970416": "ACB",
    "ACB": "ACB",
    "970432": "VPBank",
    "VPB": "VPBank",
}


def _vietqr_url(
    order_code: str,
    amount_vnd: int,
    template: str = "qr_only",
    bank_id: str | None = None,
    account_no: str | None = None,
    account_name: str | None = None,
) -> str:
    b_id = (bank_id or os.getenv("VIETQR_BANK_ID", "MB")).strip()
    acc_no = (account_no or os.getenv("VIETQR_ACCOUNT_NO", "0000000000")).strip()
    acc_name = quote((account_name or os.getenv("VIETQR_ACCOUNT_NAME", "FORMATKEEP OCR")).strip())
    memo = quote(f"NAPXU {order_code}")
    return f"https://img.vietqr.io/image/{b_id}-{acc_no}-{template}.png?amount={amount_vnd}&addInfo={memo}&accountName={acc_name}"


@app.get("/api/health")
def health():
    return {"status": "ok", "has_server_gemini_key": bool(os.getenv("GEMINI_API_KEY", "").strip())}


@app.get("/api/auth/config")
def get_auth_config():
    client_id = os.getenv("GOOGLE_CLIENT_ID", "").strip()
    return {
        "google_client_id": client_id,
        "allow_demo_auth": os.getenv("ALLOW_DEMO_PAYMENT", "true").lower() == "true" and not client_id,
    }


@app.post("/api/auth/google")
async def auth_google(req: GoogleAuthReq, request: Request, response: Response):
    client_id = os.getenv("GOOGLE_CLIENT_ID", "").strip()
    ip = _client_ip(request)

    if req.id_token:
        def _verify() -> dict:
            with urlopen(f"https://oauth2.googleapis.com/tokeninfo?id_token={quote(req.id_token)}", timeout=10) as resp:
                return json.loads(resp.read().decode("utf-8"))

        try:
            info = await run_in_threadpool(_verify)
        except Exception as exc:
            raise HTTPException(status_code=401, detail=f"Token Google không hợp lệ: {exc}") from exc

        if client_id and info.get("aud") != client_id:
            raise HTTPException(status_code=401, detail="Token Google không khớp GOOGLE_CLIENT_ID.")
        if str(info.get("email_verified", "")).lower() != "true" or not info.get("sub"):
            raise HTTPException(status_code=401, detail="Tài khoản Google chưa xác minh email.")

        google_sub = str(info["sub"])
        email = str(info.get("email", ""))
        name = str(info.get("name") or email.split("@")[0])
        avatar_url = str(info.get("picture") or "")
    elif os.getenv("ALLOW_DEMO_PAYMENT", "true").lower() == "true" and not client_id:
        email = (req.demo_email or "demo@gmail.com").strip().lower()
        name = (req.demo_name or email.split("@")[0]).strip()
        google_sub = f"demo_{email}"
        avatar_url = ""
    else:
        raise HTTPException(status_code=400, detail="Thiếu Google id_token.")

    acc, token = db.login_or_create_google_account(
        google_sub=google_sub,
        email=email,
        name=name,
        avatar_url=avatar_url,
        ip_key=ip,
    )
    response.set_cookie(
        key=SESSION_COOKIE,
        value=token,
        httponly=True,
        samesite="lax",
        max_age=30 * 86400,
    )
    return _public_account_payload(acc)


@app.post("/api/auth/logout")
def auth_logout(request: Request, response: Response, x_account_id: str | None = Header(default=None)):
    db.delete_session(request.cookies.get(SESSION_COOKIE))
    response.delete_cookie(SESSION_COOKIE)
    guest = db.resolve_guest_account(x_account_id, _client_ip(request))
    return _public_account_payload(guest)


@app.get("/api/account")
def get_account(request: Request, x_account_id: str | None = Header(default=None)):
    acc, _ = _resolve_actor(request, x_account_id)
    return _public_account_payload(acc)


@app.get("/api/packages")
def list_packages():
    return {
        "packages": list(db.PACKAGES.values()),
        "allow_demo_payment": os.getenv("ALLOW_DEMO_PAYMENT", "true").lower() == "true",
        "bank": {
            "bank_id": os.getenv("VIETQR_BANK_ID", "MB"),
            "account_no": os.getenv("VIETQR_ACCOUNT_NO", "0000000000"),
            "account_name": os.getenv("VIETQR_ACCOUNT_NAME", "FORMATKEEP OCR"),
        },
    }


def _payos_sign(data: dict, checksum_key: str) -> str:
    sorted_keys = sorted(data.keys())
    raw = "&".join(f"{k}={'' if data[k] is None else data[k]}" for k in sorted_keys)
    return hmac.new(checksum_key.encode("utf-8"), raw.encode("utf-8"), hashlib.sha256).hexdigest()


def _create_payos_payment_link(order: dict, base_url: str) -> dict | None:
    cid = os.getenv("PAYOS_CLIENT_ID", "").strip()
    api_key = os.getenv("PAYOS_API_KEY", "").strip()
    checksum = os.getenv("PAYOS_CHECKSUM_KEY", "").strip()
    if not (cid and api_key and checksum):
        return None
    payos_code = int(time.time() * 1000) % 900000000 + 100000000
    amount = int(order["amount_vnd"])
    desc = f"NAPXU {order['order_code']}"
    ret_url = base_url.rstrip("/") + "/"
    sign_payload = {
        "amount": amount,
        "cancelUrl": ret_url,
        "description": desc,
        "orderCode": payos_code,
        "returnUrl": ret_url,
    }
    body = {**sign_payload, "signature": _payos_sign(sign_payload, checksum)}
    req = UrlRequest(
        "https://api-merchant.payos.vn/v2/payment-requests",
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "x-client-id": cid,
            "x-api-key": api_key,
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        },
        method="POST",
    )
    with urlopen(req, timeout=10) as resp:
        res = json.loads(resp.read().decode("utf-8"))
    if str(res.get("code")) != "00" or not isinstance(res.get("data"), dict):
        raise RuntimeError(res.get("desc") or "PAYOS_CREATE_FAILED")
    pdata = res["data"]
    return {
        "payos_order_code": payos_code,
        "checkout_url": pdata.get("checkoutUrl"),
        "qr_code": pdata.get("qrCode"),
        "account_number": pdata.get("accountNumber"),
        "account_name": pdata.get("accountName"),
        "bin": pdata.get("bin"),
    }


@app.post("/api/orders")
def create_order(req: CreateOrderReq, request: Request, x_account_id: str | None = Header(default=None)):
    acc, _ = _resolve_actor(request, x_account_id)
    if acc.get("is_guest", 1):
        raise HTTPException(status_code=401, detail="AUTH_REQUIRED: Vui lòng đăng nhập Google trước khi mua gói.")
    try:
        order = db.create_order(acc["account_id"], req.package_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    bank_code = os.getenv("VIETQR_BANK_ID", "MB").strip()
    display_account_no = os.getenv("VIETQR_ACCOUNT_NO", "0000000000").strip()
    display_account_name = os.getenv("VIETQR_ACCOUNT_NAME", "TRAN DUY KHANG").strip()
    qr_url = _vietqr_url(order["order_code"], order["amount_vnd"], template="qr_only", bank_id=bank_code, account_no=display_account_no, account_name=display_account_name)
    qr_download_url = _vietqr_url(order["order_code"], order["amount_vnd"], template="compact2", bank_id=bank_code, account_no=display_account_no, account_name=display_account_name)
    checkout_url = None
    payos_code = None
    try:
        payos_info = _create_payos_payment_link(order, str(request.base_url))
        if payos_info:
            payos_code = payos_info["payos_order_code"]
            checkout_url = payos_info["checkout_url"]
            qr_code = payos_info["qr_code"]
            db.set_order_payos_info(order["order_code"], payos_code, checkout_url, qr_code)
            if payos_info.get("account_number"):
                bank_code = str(payos_info.get("bin") or bank_code).strip()
                display_account_no = str(payos_info["account_number"]).strip()
                display_account_name = str(payos_info.get("account_name") or display_account_name).strip()
                qr_url = _vietqr_url(order["order_code"], order["amount_vnd"], template="qr_only", bank_id=bank_code, account_no=display_account_no, account_name=display_account_name)
                qr_download_url = _vietqr_url(order["order_code"], order["amount_vnd"], template="compact2", bank_id=bank_code, account_no=display_account_no, account_name=display_account_name)
            elif qr_code:
                qr_url = f"https://api.qrserver.com/v1/create-qr-code/?size=280x280&data={quote(qr_code)}"
                qr_download_url = qr_url
    except Exception as exc:
        print(f"[PayOS] Fallback to VietQR.io ({type(exc).__name__}): {exc}")
    return {
        **order,
        "qr_url": qr_url,
        "qr_download_url": qr_download_url,
        "checkout_url": checkout_url,
        "payos_order_code": payos_code,
        "bank_id": bank_code,
        "bank_name": BANK_NAMES.get(bank_code.upper(), bank_code),
        "account_no": display_account_no,
        "account_name": display_account_name,
        "transfer_memo": f"NAPXU {order['order_code']}",
        "expires_in_sec": 900,
    }


@app.get("/api/orders/{order_code}")
def get_order_status(order_code: str):
    order = db.get_order(order_code)
    if not order:
        raise HTTPException(status_code=404, detail="ORDER_NOT_FOUND")
    acc = db.ensure_account(order["account_id"])
    return {**order, "account_credits": acc["credits"]}


@app.post("/api/orders/{order_code}/demo-confirm")
def demo_confirm_order(order_code: str):
    if os.getenv("ALLOW_DEMO_PAYMENT", "true").lower() != "true":
        raise HTTPException(status_code=403, detail="DEMO_PAYMENT_DISABLED")
    order = db.mark_order_paid(order_code)
    if not order:
        raise HTTPException(status_code=404, detail="ORDER_NOT_FOUND")
    acc = db.ensure_account(order["account_id"])
    return {**order, "account_credits": acc["credits"]}


@app.post("/api/payment/webhook")
async def payment_webhook(
    request: Request,
    x_webhook_secret: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
):
    payload = await request.json()

    # Branch 1: PayOS signed webhook ({ code, success, data: {...}, signature })
    payos_checksum = os.getenv("PAYOS_CHECKSUM_KEY", "").strip()
    if isinstance(payload.get("data"), dict) and payload.get("signature"):
        if not payos_checksum:
            raise HTTPException(status_code=401, detail="PAYOS_CHECKSUM_NOT_CONFIGURED")
        expected_sig = _payos_sign(payload["data"], payos_checksum)
        if not hmac.compare_digest(expected_sig, str(payload.get("signature", ""))):
            raise HTTPException(status_code=401, detail="INVALID_PAYOS_SIGNATURE")
        if str(payload.get("code", "")) != "00" and not payload.get("success"):
            return {"ok": True, "ignored": True}
        pdata = payload["data"]
        order = None
        if pdata.get("orderCode") is not None:
            order = db.get_order_by_payos_code(int(pdata["orderCode"]))
        if not order:
            m = re.search(r"(OCR[A-Z0-9]{6})", str(pdata.get("description", "")).upper())
            if m:
                order = db.get_order(m.group(1))
        if not order:
            # PayOS sends a signed verification ping (e.g. orderCode=123) when saving Webhook URL
            return {"ok": True, "ignored": True, "reason": "order_not_found"}
        paid_amt = int(pdata["amount"]) if pdata.get("amount") is not None else None
        updated = db.mark_order_paid(order["order_code"], paid_amount=paid_amt)
        return {"ok": True, "order": updated}

    # Branch 2: SePay / generic VietQR webhook
    expected_secret = os.getenv("PAYMENT_WEBHOOK_SECRET", "").strip()
    if expected_secret:
        auth_token = ""
        if authorization and authorization.lower().startswith("apikey "):
            auth_token = authorization.split(" ", 1)[1].strip()
        if x_webhook_secret != expected_secret and auth_token != expected_secret:
            raise HTTPException(status_code=401, detail="INVALID_WEBHOOK_SECRET")

    text_blob = " ".join(
        str(payload.get(k, ""))
        for k in ("content", "description", "orderCode", "order_code", "addInfo", "memo")
    )
    match = re.search(r"(OCR[A-Z0-9]{6})", text_blob.upper())
    if not match:
        raise HTTPException(status_code=400, detail="ORDER_CODE_NOT_FOUND_IN_WEBHOOK")

    order_code = match.group(1)
    amount = payload.get("transferAmount") or payload.get("amount")
    paid_amount = int(amount) if amount is not None else None
    try:
        order = db.mark_order_paid(order_code, paid_amount=paid_amount)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not order:
        raise HTTPException(status_code=404, detail="ORDER_NOT_FOUND")
    return {"ok": True, "order": order}


@app.post("/api/preview-pdf")
async def preview_pdf(file: UploadFile = File(...)):
    import base64
    ext = Path(file.filename or "doc.pdf").suffix.lower() or ".pdf"
    tmp_path = await _save_upload_to_temp(file, ext)
    try:
        dpi = 100 if _is_low_ram() else 130
        max_p = 6 if _is_low_ram() else 10
        pngs = await run_in_threadpool(pdf_bytes_to_page_pngs, None, dpi, max_p, None, None, tmp_path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"PDF không hợp lệ: {exc}") from exc
    finally:
        _cleanup_temp(tmp_path)
    return {
        "page_count": len(pngs),
        "pages": [f"data:image/png;base64,{base64.b64encode(p).decode('ascii')}" for _, p in pngs],
    }


@app.post("/api/convert")
async def convert_document(
    request: Request,
    file: UploadFile = File(...),
    gemini_api_key: str | None = Form(default=None),
    page_from: int | None = Form(default=None),
    page_to: int | None = Form(default=None),
    x_account_id: str | None = Header(default=None),
):
    acc, ip_key = _resolve_actor(request, x_account_id)
    if acc["credits"] <= 0:
        msg = (
            "OUT_OF_FREE_TRIALS: Hết 3 lượt miễn phí. Vui lòng đăng nhập Google để mua gói tiếp tục."
            if acc.get("is_guest", 1)
            else "Hết lượt chuyển đổi. Vui lòng nạp thêm Xu qua VietQR."
        )
        raise HTTPException(status_code=402, detail=msg)

    filename = file.filename or "document.png"
    ext = Path(filename).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(status_code=400, detail=f"Định dạng chưa hỗ trợ: {ext}. Hỗ trợ PDF, PNG, JPG, WEBP.")

    tmp_path = await _save_upload_to_temp(file, ext)
    try:
        try:
            ir = await run_in_threadpool(
                process_document, None, filename, gemini_api_key, "gemini-2.5-flash", page_from, page_to, tmp_path
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"File ảnh hoặc PDF không hợp lệ: {exc}") from exc
    finally:
        _cleanup_temp(tmp_path)
    has_content = any(len(p.blocks) > 0 for p in ir.pages)
    if not has_content:
        raise HTTPException(
            status_code=422,
            detail="Không trích xuất được nội dung từ ảnh ở chế độ Offline. Vui lòng nhập Gemini API Key (góc trên phải) để bật Vision AI.",
        )

    if not acc.get("has_paid", 0) and len(ir.pages) > FREE_PAGE_LIMIT:
        raise HTTPException(
            status_code=400,
            detail=f"Gói miễn phí giới hạn tối đa {FREE_PAGE_LIMIT} trang mỗi lần (hiện có {len(ir.pages)} trang). Vui lòng chọn khoảng ≤ {FREE_PAGE_LIMIT} trang hoặc đăng nhập mua gói.",
        )

    job_id = db.save_job(
        account_id=acc["account_id"],
        filename=filename,
        engine_used=ir.engine_used,
        page_count=len(ir.pages),
        ir_json=ir.model_dump_json(),
    )
    remaining = db.consume_credit(acc["account_id"], ip_key=ip_key)
    return {
        "job_id": job_id,
        "filename": filename,
        "engine_used": ir.engine_used,
        "warnings": ir.warnings,
        "page_count": len(ir.pages),
        "credits_remaining": remaining,
        "ir": ir.model_dump(),
    }


ACTIVE_TASKS: dict[str, dict] = {}
ACTIVE_TASKS_LOCK = threading.Lock()


def _prune_old_tasks() -> None:
    now = time.monotonic()
    low_ram = _is_low_ram()
    max_age = 180 if low_ram else 1800
    with ACTIVE_TASKS_LOCK:
        stale = [
            tid for tid, t in ACTIVE_TASKS.items()
            if t["status"] != "running" and (now - t["updated_at"]) > max_age
        ]
        for tid in stale:
            del ACTIVE_TASKS[tid]
        if low_ram:
            finished = sorted(
                ((t["updated_at"], tid) for tid, t in ACTIVE_TASKS.items() if t["status"] != "running"),
                reverse=True,
            )
            for _, tid in finished[5:]:
                del ACTIVE_TASKS[tid]


def _run_conversion_task(
    task_id: str,
    account_id: str,
    ip_key: str,
    initial_credits: int,
    tmp_path: Path,
    filename: str,
    gemini_api_key: str | None,
    page_from: int | None,
    page_to: int | None,
) -> None:
    pages: list = []
    warnings: list[str] = []
    engine_used = "local-vietocr"

    def _check_control() -> bool:
        """Return True if cancelled; block while paused."""
        while True:
            with ACTIVE_TASKS_LOCK:
                t = ACTIVE_TASKS.get(task_id)
                if not t:
                    return True
                if t.get("cancel_requested"):
                    t["status"] = "cancelled"
                    t["finished_at"] = time.monotonic()
                    t["updated_at"] = t["finished_at"]
                    return True
                if not t.get("pause_requested"):
                    if t["status"] == "paused":
                        t["status"] = "running"
                        t["updated_at"] = time.monotonic()
                    return False
                if t["status"] != "paused":
                    t["status"] = "paused"
                    t["updated_at"] = time.monotonic()
            time.sleep(0.25)

    def on_stage(pno: int, pct: int) -> None:
        with ACTIVE_TASKS_LOCK:
            t = ACTIVE_TASKS.get(task_id)
            if t:
                t["current_page_number"] = pno
                t["current_page_pct"] = pct
                t["updated_at"] = time.monotonic()

    try:
        if _check_control():
            return
        sem_ctx = _OCR_JOB_SEM if _is_low_ram() else contextlib.nullcontext()
        with sem_ctx:
            for pg, pg_engine, warn in iter_document_pages(
                None,
                filename,
                api_key=gemini_api_key,
                page_from=page_from,
                page_to=page_to,
                on_page_stage=on_stage,
                file_path=tmp_path,
            ):
                if _check_control():
                    return
                pages.append(pg)
                if pg_engine == "pdf-native":
                    engine_used = "pdf-native"
                elif pg_engine == "local-vietocr-fallback":
                    engine_used = "local-vietocr-fallback"
                elif engine_used != "local-vietocr-fallback":
                    engine_used = pg_engine
                if warn:
                    warnings.append(warn)
                with ACTIVE_TASKS_LOCK:
                    t = ACTIVE_TASKS.get(task_id)
                    if t:
                        t["completed_pages"].append(pg.model_dump())
                        t["engine_used"] = engine_used
                        if warn:
                            t["warnings"].append(warn)
                        t["current_page_pct"] = 100
                        t["updated_at"] = time.monotonic()
                if _check_control():
                    return

        has_content = any(len(p.blocks) > 0 for p in pages)
        if not has_content:
            with ACTIVE_TASKS_LOCK:
                t = ACTIVE_TASKS.get(task_id)
                if t:
                    t["status"] = "error"
                    t["error"] = "Không trích xuất được nội dung từ ảnh ở chế độ Offline. Vui lòng nhập Gemini API Key (góc trên phải) để bật Vision AI."
                    t["updated_at"] = time.monotonic()
            return

        ir = DocumentIR(
            title=Path(filename).stem,
            font_name="Times New Roman",
            engine_used=engine_used,
            warnings=warnings,
            pages=pages,
        )
        job_id = db.save_job(
            account_id=account_id,
            filename=filename,
            engine_used=ir.engine_used,
            page_count=len(ir.pages),
            ir_json=ir.model_dump_json(),
        )
        remaining = db.consume_credit(account_id, ip_key=ip_key)
        with ACTIVE_TASKS_LOCK:
            t = ACTIVE_TASKS.get(task_id)
            if t:
                t["status"] = "done"
                t["job_id"] = job_id
                t["credits_remaining"] = remaining
                t["current_page_pct"] = 100
                t["finished_at"] = time.monotonic()
                t["updated_at"] = t["finished_at"]
    except Exception as exc:
        with ACTIVE_TASKS_LOCK:
            t = ACTIVE_TASKS.get(task_id)
            if t:
                t["status"] = "error"
                t["error"] = f"Chuyển đổi thất bại: {exc}"
                t["finished_at"] = time.monotonic()
                t["updated_at"] = t["finished_at"]
    finally:
        _cleanup_temp(tmp_path)


@app.post("/api/convert/start")
async def start_convert_job(
    request: Request,
    file: UploadFile = File(...),
    gemini_api_key: str | None = Form(default=None),
    page_from: int | None = Form(default=None),
    page_to: int | None = Form(default=None),
    x_account_id: str | None = Header(default=None),
):
    _prune_old_tasks()
    acc, ip_key = _resolve_actor(request, x_account_id)
    if acc["credits"] <= 0:
        msg = (
            "OUT_OF_FREE_TRIALS: Hết 3 lượt miễn phí. Vui lòng đăng nhập Google để mua gói tiếp tục."
            if acc.get("is_guest", 1)
            else "Hết lượt chuyển đổi. Vui lòng nạp thêm Xu qua VietQR."
        )
        raise HTTPException(status_code=402, detail=msg)

    filename = file.filename or "document.png"
    ext = Path(filename).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(status_code=400, detail=f"Định dạng chưa hỗ trợ: {ext}. Hỗ trợ PDF, PNG, JPG, WEBP.")

    tmp_path = await _save_upload_to_temp(file, ext)
    try:
        try:
            pages_meta = await run_in_threadpool(
                inspect_document_pages, None, filename, page_from, page_to, tmp_path
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"File ảnh hoặc PDF không hợp lệ: {exc}") from exc

        if not acc.get("has_paid", 0) and len(pages_meta) > FREE_PAGE_LIMIT:
            raise HTTPException(
                status_code=400,
                detail=f"Gói miễn phí giới hạn tối đa {FREE_PAGE_LIMIT} trang mỗi lần (hiện có {len(pages_meta)} trang). Vui lòng chọn khoảng ≤ {FREE_PAGE_LIMIT} trang hoặc đăng nhập mua gói.",
            )
    except Exception:
        _cleanup_temp(tmp_path)
        raise

    task_id = uuid.uuid4().hex[:14]
    now = time.monotonic()
    with ACTIVE_TASKS_LOCK:
        ACTIVE_TASKS[task_id] = {
            "task_id": task_id,
            "status": "running",
            "filename": filename,
            "total_pages": len(pages_meta),
            "pages_meta": pages_meta,
            "completed_pages": [],
            "current_page_number": pages_meta[0]["page_number"] if pages_meta else 1,
            "current_page_pct": 5,
            "engine_used": "gemini-vision" if (gemini_api_key or os.getenv("GEMINI_API_KEY", "").strip()) else "local-vietocr",
            "warnings": [],
            "job_id": None,
            "credits_remaining": acc["credits"],
            "error": None,
            "cancel_requested": False,
            "pause_requested": False,
            "started_at": now,
            "finished_at": None,
            "updated_at": now,
        }

    try:
        worker = threading.Thread(
            target=_run_conversion_task,
            args=(
                task_id,
                acc["account_id"],
                ip_key,
                acc["credits"],
                tmp_path,
                filename,
                gemini_api_key,
                page_from,
                page_to,
            ),
            daemon=True,
        )
        worker.start()
    except Exception:
        _cleanup_temp(tmp_path)
        raise

    return {
        "task_id": task_id,
        "filename": filename,
        "total_pages": len(pages_meta),
        "pages_meta": pages_meta,
    }


@app.get("/api/convert/{task_id}/progress")
def get_convert_progress(task_id: str, after: int = 0):
    with ACTIVE_TASKS_LOCK:
        t = ACTIVE_TASKS.get(task_id)
        if not t:
            raise HTTPException(status_code=404, detail="TASK_NOT_FOUND")
        completed = t["completed_pages"]
        safe_after = max(0, min(after, len(completed)))
        new_pages = list(completed[safe_after:])
        end_ts = t["finished_at"] or time.monotonic()
        return {
            "task_id": task_id,
            "status": t["status"],
            "total_pages": t["total_pages"],
            "completed_count": len(completed),
            "current_page_number": t["current_page_number"],
            "current_page_pct": t["current_page_pct"],
            "elapsed_ms": int((end_ts - t["started_at"]) * 1000),
            "engine_used": t["engine_used"],
            "warnings": list(t["warnings"]),
            "new_pages": new_pages,
            "job_id": t["job_id"],
            "credits_remaining": t["credits_remaining"],
            "error": t["error"],
        }


def _update_task_control(task_id: str, **flags: bool) -> dict:
    with ACTIVE_TASKS_LOCK:
        t = ACTIVE_TASKS.get(task_id)
        if not t:
            raise HTTPException(status_code=404, detail="TASK_NOT_FOUND")
        if t["status"] in ("done", "error", "cancelled"):
            return {"task_id": task_id, "status": t["status"]}
        t.update(flags)
        if flags.get("cancel_requested"):
            t["status"] = "cancelled"
        elif flags.get("pause_requested") is True:
            t["status"] = "paused"
        elif flags.get("pause_requested") is False:
            t["status"] = "running"
        t["updated_at"] = time.monotonic()
        return {"task_id": task_id, "status": t["status"]}


@app.post("/api/convert/{task_id}/cancel")
def cancel_convert_job(task_id: str):
    return _update_task_control(task_id, cancel_requested=True)


@app.post("/api/convert/{task_id}/pause")
def pause_convert_job(task_id: str):
    return _update_task_control(task_id, pause_requested=True)


@app.post("/api/convert/{task_id}/resume")
def resume_convert_job(task_id: str):
    return _update_task_control(task_id, pause_requested=False)


SAMPLE_DIR = Path(__file__).resolve().parent.parent.parent / "Mẫu để test"
SAMPLES = {
    "cong-van": "mau-cong-van-giai-trinh-ho-so-xac-minh-hd-mua-ban-thuc-te.webp",
    "phieu-khao-sat": "thumb_1200_1694.png",
}


@app.get("/api/samples/{sample_id}")
def get_sample_file(sample_id: str):
    fname = SAMPLES.get(sample_id)
    if not fname:
        raise HTTPException(status_code=404, detail="SAMPLE_NOT_FOUND")
    p = SAMPLE_DIR / fname
    if not p.exists():
        raise HTTPException(status_code=404, detail="SAMPLE_FILE_MISSING")
    return FileResponse(p, filename=fname)


@app.get("/api/jobs")
def get_jobs(request: Request, x_account_id: str | None = Header(default=None)):
    acc, _ = _resolve_actor(request, x_account_id)
    return {"jobs": db.list_jobs(acc["account_id"])}


@app.get("/api/jobs/{job_id}/download/{fmt}")
def download_job(job_id: str, fmt: str, font: str | None = None, size: float | None = None):
    job = db.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="JOB_NOT_FOUND")

    ir = DocumentIR.model_validate_json(job["ir_json"])
    if font and font.strip():
        ir.font_name = font.strip()[:60]
    if size is not None:
        ir.font_size = max(8.0, min(36.0, float(size)))
    stem = Path(job["filename"]).stem or "document"
    if fmt == "docx":
        data = build_docx_bytes(ir)
        media = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        out_name = f"{stem}.docx"
    elif fmt == "xlsx":
        data = build_xlsx_bytes(ir)
        media = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        out_name = f"{stem}.xlsx"
    else:
        raise HTTPException(status_code=400, detail="INVALID_FORMAT")

    encoded = quote(out_name)
    return Response(
        content=data,
        media_type=media,
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{encoded}"},
    )


if FRONTEND_DIR.exists():
    app.mount("/assets", StaticFiles(directory=FRONTEND_DIR), name="assets")


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        '<rect width="32" height="32" rx="7" fill="#0F766E"/>'
        '<text x="16" y="21" text-anchor="middle" font-family="Arial,sans-serif" '
        'font-size="14" font-weight="700" fill="#FFFFFF">VO</text></svg>'
    )
    return Response(content=svg, media_type="image/svg+xml")


@app.head("/", include_in_schema=False)
def head_index():
    return Response(status_code=200)


@app.get("/")
def serve_index():
    index_path = FRONTEND_DIR / "index.html"
    if not index_path.exists():
        return {"message": "FormatKeep OCR API running"}
    return FileResponse(index_path)
