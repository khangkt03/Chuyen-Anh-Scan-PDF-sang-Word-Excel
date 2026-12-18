from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent.parent / "data" / "ocr_saas.db"

PACKAGES = {
    "test_2k": {"id": "test_2k", "name": "Gói Trải Nghiệm 2K", "amount_vnd": 2000, "credits": 2, "badge": "Trải nghiệm 2K"},
    "starter": {"id": "starter", "name": "Gói Khởi Đầu", "amount_vnd": 20000, "credits": 25, "badge": "Dùng thử"},
    "pro": {"id": "pro", "name": "Gói Phổ Thông", "amount_vnd": 50000, "credits": 75, "badge": "Phổ biến"},
    "studio": {"id": "studio", "name": "Gói Văn Phòng", "amount_vnd": 100000, "credits": 200, "badge": "Tiết kiệm"},
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _vn_today() -> str:
    return datetime.now(timezone(timedelta(hours=7))).strftime("%Y-%m-%d")


def get_conn() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def _ensure_column(conn: sqlite3.Connection, table: str, col: str, ddl: str) -> None:
    cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if col not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {ddl}")


def init_db() -> None:
    with get_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS accounts (
                account_id TEXT PRIMARY KEY,
                credits INTEGER NOT NULL DEFAULT 3,
                total_used INTEGER NOT NULL DEFAULT 0,
                google_sub TEXT UNIQUE,
                email TEXT,
                name TEXT,
                avatar_url TEXT,
                is_guest INTEGER NOT NULL DEFAULT 1,
                has_paid INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS guest_trials (
                ip_key TEXT PRIMARY KEY,
                credits INTEGER NOT NULL DEFAULT 3,
                total_used INTEGER NOT NULL DEFAULT 0,
                merged_to_account_id TEXT,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sessions (
                token TEXT PRIMARY KEY,
                account_id TEXT NOT NULL,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL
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
        _ensure_column(conn, "accounts", "google_sub", "google_sub TEXT")
        _ensure_column(conn, "accounts", "email", "email TEXT")
        _ensure_column(conn, "accounts", "name", "name TEXT")
        _ensure_column(conn, "accounts", "avatar_url", "avatar_url TEXT")
        _ensure_column(conn, "accounts", "is_guest", "is_guest INTEGER NOT NULL DEFAULT 1")
        _ensure_column(conn, "accounts", "has_paid", "has_paid INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "accounts", "last_free_reset_date", "last_free_reset_date TEXT")
        _ensure_column(conn, "guest_trials", "last_reset_date", "last_reset_date TEXT")
        _ensure_column(conn, "orders", "payos_order_code", "payos_order_code INTEGER")
        _ensure_column(conn, "orders", "checkout_url", "checkout_url TEXT")
        _ensure_column(conn, "orders", "qr_code", "qr_code TEXT")


def ensure_account(account_id: str | None) -> dict:
    aid = (account_id or "").strip() or f"usr_{uuid.uuid4().hex[:12]}"
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM accounts WHERE account_id = ?", (aid,)).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO accounts (account_id, credits, total_used, is_guest, has_paid, created_at) VALUES (?, 3, 0, 1, 0, ?)",
                (aid, _now_iso()),
            )
            row = conn.execute("SELECT * FROM accounts WHERE account_id = ?", (aid,)).fetchone()
        return dict(row)


def resolve_guest_account(account_id: str | None, ip_key: str) -> dict:
    aid = (account_id or "").strip()
    if aid.startswith("usr_g_"):
        aid = ""
    aid = aid or f"usr_{uuid.uuid4().hex[:12]}"
    now = _now_iso()
    today = _vn_today()
    with get_conn() as conn:
        gt = conn.execute("SELECT * FROM guest_trials WHERE ip_key = ?", (ip_key,)).fetchone()
        if gt is None:
            conn.execute(
                "INSERT INTO guest_trials (ip_key, credits, total_used, last_reset_date, updated_at) VALUES (?, 3, 0, ?, ?)",
                (ip_key, today, now),
            )
            gt = conn.execute("SELECT * FROM guest_trials WHERE ip_key = ?", (ip_key,)).fetchone()
        elif gt["last_reset_date"] != today:
            conn.execute(
                "UPDATE guest_trials SET credits = 3, merged_to_account_id = NULL, last_reset_date = ?, updated_at = ? WHERE ip_key = ?",
                (today, now, ip_key),
            )
            gt = conn.execute("SELECT * FROM guest_trials WHERE ip_key = ?", (ip_key,)).fetchone()

        row = conn.execute("SELECT * FROM accounts WHERE account_id = ?", (aid,)).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO accounts (account_id, credits, total_used, is_guest, has_paid, last_free_reset_date, created_at) VALUES (?, ?, ?, 1, 0, ?, ?)",
                (aid, int(gt["credits"]), int(gt["total_used"]), today, now),
            )
        else:
            conn.execute(
                "UPDATE accounts SET credits = ?, total_used = ?, last_free_reset_date = ? WHERE account_id = ? AND is_guest = 1",
                (int(gt["credits"]), int(gt["total_used"]), today, aid),
            )
        row = conn.execute("SELECT * FROM accounts WHERE account_id = ?", (aid,)).fetchone()
        return dict(row)


def _apply_daily_free_reset(conn: sqlite3.Connection, row: sqlite3.Row) -> sqlite3.Row:
    today = _vn_today()
    if row["last_free_reset_date"] == today:
        return row
    new_credits = max(int(row["credits"]), 3)
    conn.execute(
        "UPDATE accounts SET credits = ?, last_free_reset_date = ? WHERE account_id = ?",
        (new_credits, today, row["account_id"]),
    )
    return conn.execute("SELECT * FROM accounts WHERE account_id = ?", (row["account_id"],)).fetchone()


def get_account_by_session(token: str | None) -> dict | None:
    if not token:
        return None
    with get_conn() as conn:
        sess = conn.execute("SELECT * FROM sessions WHERE token = ?", (token,)).fetchone()
        if not sess:
            return None
        if sess["expires_at"] < _now_iso():
            conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
            return None
        row = conn.execute("SELECT * FROM accounts WHERE account_id = ?", (sess["account_id"],)).fetchone()
        if not row:
            return None
        row = _apply_daily_free_reset(conn, row)
        return dict(row)


def login_or_create_google_account(
    google_sub: str,
    email: str,
    name: str,
    avatar_url: str,
    ip_key: str | None = None,
) -> tuple[dict, str]:
    now = _now_iso()
    today = _vn_today()
    expires = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()
    token = uuid.uuid4().hex + uuid.uuid4().hex
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM accounts WHERE google_sub = ?", (google_sub,)).fetchone()
        if row is None:
            aid = f"usr_g_{uuid.uuid4().hex[:12]}"
            conn.execute(
                """
                INSERT INTO accounts (account_id, credits, total_used, google_sub, email, name, avatar_url, is_guest, has_paid, last_free_reset_date, created_at)
                VALUES (?, 0, 0, ?, ?, ?, ?, 0, 0, ?, ?)
                """,
                (aid, google_sub, email, name, avatar_url, today, now),
            )
        else:
            aid = row["account_id"]
            conn.execute(
                "UPDATE accounts SET email = ?, name = ?, avatar_url = ?, is_guest = 0 WHERE account_id = ?",
                (email, name, avatar_url, aid),
            )
            _apply_daily_free_reset(conn, conn.execute("SELECT * FROM accounts WHERE account_id = ?", (aid,)).fetchone())

        if ip_key:
            gt = conn.execute("SELECT * FROM guest_trials WHERE ip_key = ?", (ip_key,)).fetchone()
            if gt and not gt["merged_to_account_id"] and int(gt["credits"]) > 0:
                rem = int(gt["credits"])
                conn.execute(
                    "UPDATE accounts SET credits = credits + ? WHERE account_id = ?",
                    (rem, aid),
                )
                conn.execute(
                    "UPDATE guest_trials SET credits = 0, merged_to_account_id = ?, updated_at = ? WHERE ip_key = ?",
                    (aid, now, ip_key),
                )

        conn.execute(
            "INSERT INTO sessions (token, account_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
            (token, aid, now, expires),
        )
        acc = conn.execute("SELECT * FROM accounts WHERE account_id = ?", (aid,)).fetchone()
        return dict(acc), token


def delete_session(token: str | None) -> None:
    if not token:
        return
    with get_conn() as conn:
        conn.execute("DELETE FROM sessions WHERE token = ?", (token,))


def consume_credit(account_id: str, ip_key: str | None = None) -> int:
    with get_conn() as conn:
        cur = conn.execute(
            "UPDATE accounts SET credits = credits - 1, total_used = total_used + 1 WHERE account_id = ? AND credits > 0",
            (account_id,),
        )
        if cur.rowcount == 0:
            raise ValueError("OUT_OF_CREDITS")
        row = conn.execute("SELECT credits, is_guest FROM accounts WHERE account_id = ?", (account_id,)).fetchone()
        if int(row["is_guest"]) == 1 and ip_key:
            conn.execute(
                "UPDATE guest_trials SET credits = MAX(0, credits - 1), total_used = total_used + 1, updated_at = ? WHERE ip_key = ?",
                (_now_iso(), ip_key),
            )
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


def get_order_by_payos_code(payos_order_code: int) -> dict | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM orders WHERE payos_order_code = ?", (payos_order_code,)).fetchone()
        return dict(row) if row else None


def set_order_payos_info(order_code: str, payos_order_code: int, checkout_url: str | None, qr_code: str | None) -> None:
    with get_conn() as conn:
        conn.execute(
            "UPDATE orders SET payos_order_code = ?, checkout_url = ?, qr_code = ? WHERE order_code = ?",
            (payos_order_code, checkout_url, qr_code, order_code),
        )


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
            "UPDATE accounts SET credits = credits + ?, has_paid = 1 WHERE account_id = ?",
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
