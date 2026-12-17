from __future__ import annotations

import os
import re
import threading
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response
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


class CreateOrderReq(BaseModel):
    package_id: str


def _vietqr_url(order_code: str, amount_vnd: int) -> str:
    bank_id = os.getenv("VIETQR_BANK_ID", "MB")
    account_no = os.getenv("VIETQR_ACCOUNT_NO", "0000000000")
    account_name = os.getenv("VIETQR_ACCOUNT_NAME", "FORMATKEEP OCR")
    memo = quote(f"NAPXU {order_code}")
    acc_name = quote(account_name)
    return f"https://img.vietqr.io/image/{bank_id}-{account_no}-compact2.png?amount={amount_vnd}&addInfo={memo}&accountName={acc_name}"


@app.get("/api/health")
def health():
    return {"status": "ok", "has_server_gemini_key": bool(os.getenv("GEMINI_API_KEY", "").strip())}


@app.get("/api/account")
def get_account(x_account_id: str | None = Header(default=None)):
    acc = db.ensure_account(x_account_id)
    return {
        **acc,
        "has_server_gemini_key": bool(os.getenv("GEMINI_API_KEY", "").strip()),
    }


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


@app.post("/api/orders")
def create_order(req: CreateOrderReq, x_account_id: str | None = Header(default=None)):
    acc = db.ensure_account(x_account_id)
    try:
        order = db.create_order(acc["account_id"], req.package_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {
        **order,
        "qr_url": _vietqr_url(order["order_code"], order["amount_vnd"]),
        "transfer_memo": f"NAPXU {order['order_code']}",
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
async def payment_webhook(request: Request, x_webhook_secret: str | None = Header(default=None)):
    expected_secret = os.getenv("PAYMENT_WEBHOOK_SECRET", "").strip()
    if expected_secret and x_webhook_secret != expected_secret:
        raise HTTPException(status_code=401, detail="INVALID_WEBHOOK_SECRET")

    payload = await request.json()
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
    raw_bytes = await file.read()
    try:
        pngs = await run_in_threadpool(pdf_bytes_to_page_pngs, raw_bytes, 130, 10)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"PDF không hợp lệ: {exc}") from exc
    return {
        "page_count": len(pngs),
        "pages": [f"data:image/png;base64,{base64.b64encode(p).decode('ascii')}" for _, p in pngs],
    }


@app.post("/api/convert")
async def convert_document(
    file: UploadFile = File(...),
    gemini_api_key: str | None = Form(default=None),
    page_from: int | None = Form(default=None),
    page_to: int | None = Form(default=None),
    x_account_id: str | None = Header(default=None),
):
    acc = db.ensure_account(x_account_id)
    if acc["credits"] <= 0:
        raise HTTPException(status_code=402, detail="Hết lượt chuyển đổi miễn phí. Vui lòng nạp thêm Xu qua VietQR.")

    filename = file.filename or "document.png"
    ext = Path(filename).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(status_code=400, detail=f"Định dạng chưa hỗ trợ: {ext}. Hỗ trợ PDF, PNG, JPG, WEBP.")

    raw_bytes = await file.read()
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="File rỗng, vui lòng chọn file hợp lệ.")

    try:
        ir = await run_in_threadpool(
            process_document, raw_bytes, filename, api_key=gemini_api_key, page_from=page_from, page_to=page_to
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"File ảnh hoặc PDF không hợp lệ: {exc}") from exc
    has_content = any(len(p.blocks) > 0 for p in ir.pages)
    if not has_content:
        raise HTTPException(
            status_code=422,
            detail="Không trích xuất được nội dung từ ảnh ở chế độ Offline. Vui lòng nhập Gemini API Key (góc trên phải) để bật Vision AI.",
        )

    job_id = db.save_job(
        account_id=acc["account_id"],
        filename=filename,
        engine_used=ir.engine_used,
        page_count=len(ir.pages),
        ir_json=ir.model_dump_json(),
    )
    # Chỉ trừ lượt khi chạy Vision AI (hoặc PDF native thành công); không trừ oan nếu fallback offline
    remaining = db.consume_credit(acc["account_id"]) if ir.engine_used == "gemini-vision" else acc["credits"]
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
    with ACTIVE_TASKS_LOCK:
        stale = [
            tid for tid, t in ACTIVE_TASKS.items()
            if t["status"] != "running" and (now - t["updated_at"]) > 1800
        ]
        for tid in stale:
            del ACTIVE_TASKS[tid]


def _run_conversion_task(
    task_id: str,
    account_id: str,
    initial_credits: int,
    raw_bytes: bytes,
    filename: str,
    gemini_api_key: str | None,
    page_from: int | None,
    page_to: int | None,
) -> None:
    pages: list = []
    warnings: list[str] = []
    engine_used = "local-vietocr"

    def on_stage(pno: int, pct: int) -> None:
        with ACTIVE_TASKS_LOCK:
            t = ACTIVE_TASKS.get(task_id)
            if t:
                t["current_page_number"] = pno
                t["current_page_pct"] = pct
                t["updated_at"] = time.monotonic()

    try:
        for pg, pg_engine, warn in iter_document_pages(
            raw_bytes,
            filename,
            api_key=gemini_api_key,
            page_from=page_from,
            page_to=page_to,
            on_page_stage=on_stage,
        ):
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
        remaining = db.consume_credit(account_id) if ir.engine_used == "gemini-vision" else initial_credits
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


@app.post("/api/convert/start")
async def start_convert_job(
    file: UploadFile = File(...),
    gemini_api_key: str | None = Form(default=None),
    page_from: int | None = Form(default=None),
    page_to: int | None = Form(default=None),
    x_account_id: str | None = Header(default=None),
):
    _prune_old_tasks()
    acc = db.ensure_account(x_account_id)
    if acc["credits"] <= 0:
        raise HTTPException(status_code=402, detail="Hết lượt chuyển đổi miễn phí. Vui lòng nạp thêm Xu qua VietQR.")

    filename = file.filename or "document.png"
    ext = Path(filename).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(status_code=400, detail=f"Định dạng chưa hỗ trợ: {ext}. Hỗ trợ PDF, PNG, JPG, WEBP.")

    raw_bytes = await file.read()
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="File rỗng, vui lòng chọn file hợp lệ.")

    try:
        pages_meta = await run_in_threadpool(
            inspect_document_pages, raw_bytes, filename, page_from=page_from, page_to=page_to
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"File ảnh hoặc PDF không hợp lệ: {exc}") from exc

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
            "started_at": now,
            "finished_at": None,
            "updated_at": now,
        }

    worker = threading.Thread(
        target=_run_conversion_task,
        args=(
            task_id,
            acc["account_id"],
            acc["credits"],
            raw_bytes,
            filename,
            gemini_api_key,
            page_from,
            page_to,
        ),
        daemon=True,
    )
    worker.start()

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
def get_jobs(x_account_id: str | None = Header(default=None)):
    acc = db.ensure_account(x_account_id)
    return {"jobs": db.list_jobs(acc["account_id"])}


@app.get("/api/jobs/{job_id}/download/{fmt}")
def download_job(job_id: str, fmt: str):
    job = db.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="JOB_NOT_FOUND")

    ir = DocumentIR.model_validate_json(job["ir_json"])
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


@app.get("/")
def serve_index():
    index_path = FRONTEND_DIR / "index.html"
    if not index_path.exists():
        return {"message": "FormatKeep OCR API running"}
    return FileResponse(index_path)
