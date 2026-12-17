from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent.parent / "data" / "ocr_saas.db"

PACKAGES = {
    "starter": {"id": "starter", "name": "Gói Khởi Đầu", "amount_vnd": 20000, "credits": 25, "badge": "Dùng thử"},
    "pro": {"id": "pro", "name": "Gói Phổ Thông", "amount_vnd": 50000, "credits": 75, "badge": "Phổ biến"},
    "studio": {"id": "studio", "name": "Gói Văn Phòng", "amount_vnd": 100000, "credits": 200, "badge": "Tiết kiệm"},
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_conn() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with get_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS accounts (
                account_id TEXT PRIMARY KEY,
                credits INTEGER NOT NULL DEFAULT 3,
                total_used INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS orders (
                order_code TEXT PRIMARY KEY,
                account_id TEXT NOT NULL,
                package_id TEXT NOT NULL,
                amount_vnd INTEGER NOT NULL,
                credits_to_add INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'PENDING',
                created_at TEXT NOT NULL,
                paid_at TEXT
            );
            CREATE TABLE IF NOT EXISTS jobs (
                job_id TEXT PRIMARY KEY,
                account_id TEXT NOT NULL,
                filename TEXT NOT NULL,
                engine_used TEXT NOT NULL,
                page_count INTEGER NOT NULL,
                ir_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            """
        )


def ensure_account(account_id: str | None) -> dict:
    aid = (account_id or "").strip() or f"usr_{uuid.uuid4().hex[:12]}"
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM accounts WHERE account_id = ?", (aid,)).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO accounts (account_id, credits, total_used, created_at) VALUES (?, 3, 0, ?)",
                (aid, _now_iso()),
            )
            row = conn.execute("SELECT * FROM accounts WHERE account_id = ?", (aid,)).fetchone()
        return dict(row)


def consume_credit(account_id: str) -> int:
    with get_conn() as conn:
        cur = conn.execute(
            "UPDATE accounts SET credits = credits - 1, total_used = total_used + 1 WHERE account_id = ? AND credits > 0",
            (account_id,),
        )
        if cur.rowcount == 0:
            raise ValueError("OUT_OF_CREDITS")
        row = conn.execute("SELECT credits FROM accounts WHERE account_id = ?", (account_id,)).fetchone()
        return int(row["credits"])


def create_order(account_id: str, package_id: str) -> dict:
    pkg = PACKAGES.get(package_id)
    if not pkg:
        raise ValueError("INVALID_PACKAGE")
    ensure_account(account_id)
    order_code = f"OCR{uuid.uuid4().hex[:6].upper()}"
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO orders (order_code, account_id, package_id, amount_vnd, credits_to_add, status, created_at)
            VALUES (?, ?, ?, ?, ?, 'PENDING', ?)
            """,
            (order_code, account_id, package_id, pkg["amount_vnd"], pkg["credits"], _now_iso()),
        )
        row = conn.execute("SELECT * FROM orders WHERE order_code = ?", (order_code,)).fetchone()
        return dict(row)


def get_order(order_code: str) -> dict | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM orders WHERE order_code = ?", (order_code,)).fetchone()
        return dict(row) if row else None


def mark_order_paid(order_code: str, paid_amount: int | None = None) -> dict | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM orders WHERE order_code = ?", (order_code,)).fetchone()
        if not row:
            return None
        if row["status"] == "PAID":
            return dict(row)
        if paid_amount is not None and paid_amount < int(row["amount_vnd"]):
            raise ValueError("INSUFFICIENT_AMOUNT")
        conn.execute(
            "UPDATE orders SET status = 'PAID', paid_at = ? WHERE order_code = ?",
            (_now_iso(), order_code),
        )
        conn.execute(
            "UPDATE accounts SET credits = credits + ? WHERE account_id = ?",
            (int(row["credits_to_add"]), row["account_id"]),
        )
        updated = conn.execute("SELECT * FROM orders WHERE order_code = ?", (order_code,)).fetchone()
        return dict(updated)


def save_job(account_id: str, filename: str, engine_used: str, page_count: int, ir_json: str) -> str:
    job_id = uuid.uuid4().hex[:12]
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO jobs (job_id, account_id, filename, engine_used, page_count, ir_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (job_id, account_id, filename, engine_used, page_count, ir_json, _now_iso()),
        )
    return job_id


def get_job(job_id: str) -> dict | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        return dict(row) if row else None


def list_jobs(account_id: str, limit: int = 10) -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT job_id, filename, engine_used, page_count, created_at FROM jobs WHERE account_id = ? ORDER BY created_at DESC LIMIT ?",
            (account_id, limit),
        ).fetchall()
        return [dict(r) for r in rows]
