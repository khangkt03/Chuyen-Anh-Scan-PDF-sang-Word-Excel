from pathlib import Path
from fastapi.testclient import TestClient

from app import db
from app.main import app


def test_account_vietqr_webhook_and_real_sample_convert(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test_ocr.db")
    monkeypatch.setenv("GEMINI_API_KEY", "")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "")
    with TestClient(app) as client:
        # 1. Frontend & health
        assert client.get("/").status_code == 200
        assert client.get("/api/health").status_code == 200

        # 2. New account starts with 3 free credits
        acc = client.get("/api/account").json()
        aid = acc["account_id"]
        assert acc["credits"] == 3

        # 3. Guest cannot create order without Google login; login transfers remaining 3 credits once
        guest_order = client.post("/api/orders", json={"package_id": "starter"}, headers={"X-Account-Id": aid})
        assert guest_order.status_code == 401

        login_res = client.post(
            "/api/auth/google",
            json={"demo_email": "khang@gmail.com", "demo_name": "Khang"},
        )
        assert login_res.status_code == 200
        g_acc = login_res.json()
        assert g_acc["is_authenticated"] is True
        assert g_acc["credits"] == 3

        # Create VietQR order & simulate PayOS/SePay webhook
        order = client.post(
            "/api/orders",
            json={"package_id": "starter"},
        ).json()
        assert order["amount_vnd"] == 20000
        assert "img.vietqr.io" in order["qr_url"]

        wh = client.post(
            "/api/payment/webhook",
            json={"content": f"Thanh toan {order['transfer_memo']}", "transferAmount": 20000},
        )
        assert wh.status_code == 200
        assert client.get("/api/account").json()["credits"] == 28

        # 4. Convert real sample image (.webp) & download both .docx and .xlsx
        sample = Path(r"D:\Project\OCR Project\Mẫu để test\mau-cong-van-giai-trinh-ho-so-xac-minh-hd-mua-ban-thuc-te.webp")
        with sample.open("rb") as f:
            res = client.post(
                "/api/convert",
                files={"file": (sample.name, f, "image/webp")},
                headers={"X-Account-Id": aid},
            )
        assert res.status_code == 200
        payload = res.json()
        # Every successful conversion deducts 1 credit
        assert payload["credits_remaining"] == 27
        job_id = payload["job_id"]
        assert payload["page_count"] == 1

        docx_res = client.get(f"/api/jobs/{job_id}/download/docx")
        assert docx_res.status_code == 200
        assert docx_res.content[:2] == b"PK"

        xlsx_res = client.get(f"/api/jobs/{job_id}/download/xlsx")
        assert xlsx_res.status_code == 200
        assert xlsx_res.content[:2] == b"PK"


def test_convert_corrupt_files_return_400_and_preserve_credits(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test_ocr_corrupt.db")
    monkeypatch.setenv("GEMINI_API_KEY", "")
    with TestClient(app) as client:
        acc = client.get("/api/account").json()
        aid = acc["account_id"]
        assert acc["credits"] == 3

        for fname, mime, payload in (
            ("corrupt.png", "image/png", b"not-a-valid-png"),
            ("corrupt.webp", "image/webp", b"RIFF\x00\x00\x00\x00WEBPcorrupt"),
            ("corrupt.pdf", "application/pdf", b"%PDF-broken-stream"),
        ):
            res = client.post(
                "/api/convert",
                files={"file": (fname, payload, mime)},
                headers={"X-Account-Id": aid},
            )
            assert res.status_code == 400, f"Expected HTTP 400 for {fname}, got {res.status_code}: {res.text}"

        after = client.get("/api/account", headers={"X-Account-Id": aid}).json()
        assert after["credits"] == 3


def test_convert_both_real_samples_offline_e2e_and_no_credit_deduction(tmp_path, monkeypatch):
    from io import BytesIO
    from docx import Document
    from openpyxl import load_workbook

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test_ocr_samples.db")
    monkeypatch.setenv("GEMINI_API_KEY", "")
    sample_dir = Path(r"D:\Project\OCR Project\Mẫu để test")

    with TestClient(app) as client:
        acc = client.get("/api/account").json()
        aid = acc["account_id"]
        assert acc["credits"] == 3

        # Sample 1: Official letter
        cong_van = sample_dir / "mau-cong-van-giai-trinh-ho-so-xac-minh-hd-mua-ban-thuc-te.webp"
        with cong_van.open("rb") as f:
            res1 = client.post(
                "/api/convert",
                files={"file": (cong_van.name, f, "image/webp")},
                headers={"X-Account-Id": aid},
            )
        assert res1.status_code == 200
        p1 = res1.json()
        assert p1["engine_used"] == "local-vietocr"
        assert p1["credits_remaining"] == 2
        blocks1 = p1["ir"]["pages"][0]["blocks"]
        assert any(b["type"] == "header_columns" for b in blocks1)
        assert any(b["type"] == "table" and len(b["rows"]) == 4 for b in blocks1)

        wb1 = load_workbook(BytesIO(client.get(f"/api/jobs/{p1['job_id']}/download/xlsx").content))
        assert "A4:D4" in [str(r) for r in wb1["Bang_1"].merged_cells.ranges]

        # Sample 2: Survey form
        khao_sat = sample_dir / "thumb_1200_1694.png"
        with khao_sat.open("rb") as f:
            res2 = client.post(
                "/api/convert",
                files={"file": (khao_sat.name, f, "image/png")},
                headers={"X-Account-Id": aid},
            )
        assert res2.status_code == 200
        p2 = res2.json()
        assert p2["engine_used"] == "local-vietocr"
        assert p2["credits_remaining"] == 1
        # Clearing X-Account-Id cookie/header still keeps IP-tracked 1 credit (no 3-credit reset)
        assert client.get("/api/account").json()["credits"] == 1
        blocks2 = p2["ir"]["pages"][0]["blocks"]
        assert not any(b["type"] == "header_columns" for b in blocks2)
        tables2 = [b for b in blocks2 if b["type"] == "table"]
        assert len(tables2) == 3

        doc2 = Document(BytesIO(client.get(f"/api/jobs/{p2['job_id']}/download/docx").content))
        assert len(doc2.tables) >= 3
        wb2 = load_workbook(BytesIO(client.get(f"/api/jobs/{p2['job_id']}/download/xlsx").content))
        for idx in (1, 2, 3):
            merged = [str(r) for r in wb2[f"Bang_{idx}"].merged_cells.ranges]
            assert "A1:A2" in merged and "B1:B2" in merged and "C1:G1" in merged


def test_guest_10_page_limit_and_logout(tmp_path, monkeypatch):
    import pymupdf as fitz

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test_limit.db")
    monkeypatch.setenv("GEMINI_API_KEY", "")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "")

    doc = fitz.open()
    for i in range(11):
        p = doc.new_page()
        p.insert_text((72, 72), f"Trang {i + 1}")
    pdf_11 = doc.tobytes()
    doc.close()

    with TestClient(app) as client:
        res = client.post("/api/convert/start", files={"file": ("11p.pdf", pdf_11, "application/pdf")})
        assert res.status_code == 400
        assert "10 trang" in res.json()["detail"]

        # Login + Logout flow
        r_in = client.post("/api/auth/google", json={"demo_email": "u@gmail.com", "demo_name": "U"})
        assert r_in.status_code == 200
        assert r_in.json()["is_authenticated"] is True

        r_out = client.post("/api/auth/logout")
        assert r_out.status_code == 200
        assert r_out.json()["is_authenticated"] is False

        # Daily reset: simulate previous day -> guest & logged-in credits reset to 3
        with db.get_conn() as conn:
            conn.execute("UPDATE guest_trials SET credits = 0, last_reset_date = '2026-01-01'")
            conn.execute("UPDATE accounts SET credits = 0, last_free_reset_date = '2026-01-01'")
        assert client.get("/api/account").json()["credits"] == 3


def test_convert_accepts_over_20mb_file(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test_large.db")
    monkeypatch.setenv("GEMINI_API_KEY", "")
    sample = Path(r"D:\Project\OCR Project\Mẫu để test\thumb_1200_1694.png")
    large_png = sample.read_bytes() + (b"\x00" * (21 * 1024 * 1024))
    assert len(large_png) > 20 * 1024 * 1024

    with TestClient(app) as client:
        acc = client.get("/api/account").json()
        res = client.post(
            "/api/convert",
            files={"file": ("large_sample.png", large_png, "image/png")},
            headers={"X-Account-Id": acc["account_id"]},
        )
        assert res.status_code == 200
        assert res.json()["filename"] == "large_sample.png"


def test_preview_pdf_and_topcv_cv_layout_preservation(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test_cv.db")
    monkeypatch.setenv("GEMINI_API_KEY", "")
    cv_pdf = Path(r"C:\Users\khang\OneDrive\Máy tính\Game\Tran-Duy-Khang-TopCV.vn-021226.165814.pdf")
    if not cv_pdf.exists():
        return

    with TestClient(app) as client:
        with cv_pdf.open("rb") as f:
            prev_res = client.post("/api/preview-pdf", files={"file": (cv_pdf.name, f, "application/pdf")})
        assert prev_res.status_code == 200
        prev_data = prev_res.json()
        assert prev_data["page_count"] == 2
        assert len(prev_data["pages"]) == 2
        assert prev_data["pages"][0].startswith("data:image/png;base64,")

        acc = client.get("/api/account").json()
        with cv_pdf.open("rb") as f:
            conv_res = client.post(
                "/api/convert",
                files={"file": (cv_pdf.name, f, "application/pdf")},
                headers={"X-Account-Id": acc["account_id"]},
            )
        assert conv_res.status_code == 200
        ir = conv_res.json()["ir"]
        assert ir["engine_used"] == "pdf-native"
        p1_blocks = ir["pages"][0]["blocks"]
        p2_blocks = ir["pages"][1]["blocks"]

        # Bold headings with divider rule & 2-col education row
        assert any(b["type"] == "paragraph" and b.get("bottom_border") and any(r["bold"] for r in b["runs"]) for b in p1_blocks)
        assert any(
            b["type"] == "table" and not b.get("bordered")
            and any("FPT University" in "".join(r["text"] for r in c.get("runs", [])) for row in b["rows"] for c in row)
            and any("2022 - 2025" in "".join(r["text"] for r in c.get("runs", [])) for row in b["rows"] for c in row)
            for b in p1_blocks
        )
        # Page 2 KỸ NĂNG unified 4-row table (API. merged into Lập trình & Cơ sở dữ liệu row)
        assert any(
            b["type"] == "table" and len(b["rows"]) == 4
            and "REST API." in "".join(r["text"] for r in b["rows"][1][1]["runs"])
            for b in p2_blocks
        )

        # Page range filter (page 2 only)
        with cv_pdf.open("rb") as f:
            r2 = client.post(
                "/api/convert",
                files={"file": (cv_pdf.name, f, "application/pdf")},
                data={"page_from": "2", "page_to": "2"},
                headers={"X-Account-Id": acc["account_id"]},
            )
        assert r2.status_code == 200
        assert r2.json()["page_count"] == 1
        assert r2.json()["ir"]["pages"][0]["page_number"] == 2


def test_luu_ban_nhap_landscape_2col_pages_4_to_6(tmp_path, monkeypatch):
    from io import BytesIO
    from docx import Document
    from docx.enum.section import WD_ORIENT

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test_luu_ban.db")
    monkeypatch.setenv("GEMINI_API_KEY", "")
    pdf = Path(r"D:\Project\OCR Project\Mẫu để test\luu-ban-nhap-tu-dong-5-3.pdf")
    if not pdf.exists():
        return

    with TestClient(app) as client:
        acc = client.get("/api/account").json()
        with pdf.open("rb") as f:
            res = client.post(
                "/api/convert",
                files={"file": (pdf.name, f, "application/pdf")},
                data={"page_from": "4", "page_to": "6"},
                headers={"X-Account-Id": acc["account_id"]},
            )
        assert res.status_code == 200
        payload = res.json()
        assert payload["page_count"] == 3
        pages = payload["ir"]["pages"]
        for p in pages:
            assert p["orientation"] == "landscape"
            assert any(b["type"] == "columns" for b in p["blocks"])

        # Verify Page 5 left & right columns are independent (not smashed into 1 line)
        col_blk = next(b for b in pages[1]["blocks"] if b["type"] == "columns")
        left_texts = [" ".join(r["text"] for r in b.get("runs", [])) for b in col_blk["left_blocks"] if b["type"] == "paragraph"]
        assert any("LỜI GIỚI THIỆU" in t for t in left_texts)
        assert not any(t.count("LỜI GIỚI THIỆU") > 1 for t in left_texts)

        # Verify .docx preserves Landscape orientation
        docx_bytes = client.get(f"/api/jobs/{payload['job_id']}/download/docx").content
        doc = Document(BytesIO(docx_bytes))
        assert doc.sections[0].orientation == WD_ORIENT.LANDSCAPE


def test_streaming_convert_start_and_progress(tmp_path, monkeypatch):
    import time

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test_stream.db")
    monkeypatch.setenv("GEMINI_API_KEY", "")
    pdf = Path(r"D:\Project\OCR Project\Mẫu để test\luu-ban-nhap-tu-dong-5-3.pdf")
    if not pdf.exists():
        return

    with TestClient(app) as client:
        acc = client.get("/api/account").json()
        with pdf.open("rb") as f:
            start_res = client.post(
                "/api/convert/start",
                files={"file": (pdf.name, f, "application/pdf")},
                data={"page_from": "4", "page_to": "5"},
                headers={"X-Account-Id": acc["account_id"]},
            )
        assert start_res.status_code == 200
        start_data = start_res.json()
        assert start_data["total_pages"] == 2
        assert [m["page_number"] for m in start_data["pages_meta"]] == [4, 5]
        assert all(m["orientation"] == "landscape" for m in start_data["pages_meta"])

        task_id = start_data["task_id"]
        collected_pages = []
        seen_intermediate_progress = False
        deadline = time.monotonic() + 90.0
        final_prog = None
        while time.monotonic() < deadline:
            prog_res = client.get(f"/api/convert/{task_id}/progress?after={len(collected_pages)}")
            assert prog_res.status_code == 200
            prog = prog_res.json()
            if prog["new_pages"]:
                collected_pages.extend(prog["new_pages"])
            if prog["status"] == "running":
                seen_intermediate_progress = True
                time.sleep(0.25)
                continue
            final_prog = prog
            break

        assert final_prog is not None
        assert final_prog["status"] == "done"
        assert seen_intermediate_progress
        assert final_prog["completed_count"] == 2
        assert len(collected_pages) == 2
        assert [p["page_number"] for p in collected_pages] == [4, 5]

        # Verify Page 4 & 5 layout preservation (2-up Columns, boxed author, justified paragraphs, aligned footers)
        p4, p5 = collected_pages[0], collected_pages[1]
        assert p4["blocks"][0]["type"] == "columns"
        p4_col_l = p4["blocks"][0]["left_blocks"]
        p4_col_r = p4["blocks"][0]["right_blocks"]
        assert any(b["type"] == "header_columns" for b in p4_col_l)
        assert any(b["type"] == "header_columns" for b in p4_col_r)
        assert any(b.get("is_footer") for b in p4_col_l) and any(b.get("is_footer") for b in p4_col_r)

        p5_col_l = p5["blocks"][0]["left_blocks"]
        p5_col_r = p5["blocks"][0]["right_blocks"]
        assert sum(1 for b in p5_col_l if b["type"] == "paragraph" and b["align"] == "justify") >= 3
        assert sum(1 for b in p5_col_r if b["type"] == "paragraph" and b["align"] == "justify") >= 3
        assert any(b.get("is_footer") and b["align"] == "right" for b in p5_col_l)
        assert any(b.get("is_footer") and b["align"] == "right" for b in p5_col_r)

        docx_bytes = client.get(f"/api/jobs/{final_prog['job_id']}/download/docx").content
        assert len(docx_bytes) > 5000


def test_payos_hmac_and_sepay_apikey_webhook(tmp_path, monkeypatch):
    from app.main import _payos_sign

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test_payos.db")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "")
    monkeypatch.setenv("PAYOS_CHECKSUM_KEY", "test_checksum_secret")
    monkeypatch.setenv("PAYMENT_WEBHOOK_SECRET", "sepay_secret_123")

    with TestClient(app) as client:
        client.get("/api/account")
        client.post("/api/auth/google", json={"demo_email": "pay@gmail.com", "demo_name": "Pay"})
        order = client.post("/api/orders", json={"package_id": "starter"}).json()
        code = order["order_code"]

        # 1. Invalid PayOS signature must be rejected (401)
        bad_data = {"orderCode": 123456789, "amount": 20000, "description": f"NAPXU {code}"}
        r_bad = client.post("/api/payment/webhook", json={"code": "00", "data": bad_data, "signature": "bad"})
        assert r_bad.status_code == 401

        # 2. Valid PayOS HMAC signature adds credits
        sig = _payos_sign(bad_data, "test_checksum_secret")
        r_ok = client.post("/api/payment/webhook", json={"code": "00", "data": bad_data, "signature": sig})
        assert r_ok.status_code == 200
        assert client.get("/api/account").json()["credits"] == 28

        # 3. SePay Authorization: Apikey header
        order2 = client.post("/api/orders", json={"package_id": "pro"}).json()
        r_sepay = client.post(
            "/api/payment/webhook",
            json={"content": f"NAPXU {order2['order_code']}", "transferAmount": 50000},
            headers={"Authorization": "Apikey sepay_secret_123"},
        )
        assert r_sepay.status_code == 200
        assert client.get("/api/account").json()["credits"] == 103


def test_payos_create_link_user_agent_and_2k_package(tmp_path, monkeypatch):
    from app import main as app_main

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test_payos_2k.db")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "")
    monkeypatch.setenv("PAYOS_CLIENT_ID", "cid_test")
    monkeypatch.setenv("PAYOS_API_KEY", "api_test")
    monkeypatch.setenv("PAYOS_CHECKSUM_KEY", "chk_test")

    captured = {}

    class _FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            import json as _json
            return _json.dumps({
                "code": "00",
                "desc": "success",
                "data": {
                    "bin": "970422",
                    "accountNumber": "VQRQATEST9999",
                    "accountName": "TRAN DUY KHANG",
                    "checkoutUrl": "https://pay.payos.vn/web/mock123",
                    "qrCode": "000201010212MOCK",
                },
            }).encode("utf-8")

    def _fake_urlopen(req, timeout=10):
        captured["ua"] = req.get_header("User-agent")
        return _FakeResp()

    monkeypatch.setattr(app_main, "urlopen", _fake_urlopen)

    with TestClient(app) as client:
        client.get("/api/account")
        client.post("/api/auth/google", json={"demo_email": "test2k@gmail.com", "demo_name": "Tester"})
        res = client.post("/api/orders", json={"package_id": "test_2k"})
        assert res.status_code == 200
        data = res.json()
        assert data["amount_vnd"] == 2000
        assert data["credits_to_add"] == 2
        assert "VQRQATEST9999" in data["qr_url"]
        assert "-qr_only.png" in data["qr_url"]
        assert "-compact2.png" in data["qr_download_url"]
        assert data["bank_name"] == "MB Bank (Quân Đội)"
        assert data["account_no"] == "VQRQATEST9999"
        assert data["account_name"] == "TRAN DUY KHANG"
        assert data["expires_in_sec"] == 900
        assert data["checkout_url"] == "https://pay.payos.vn/web/mock123"
        assert captured.get("ua", "").startswith("Mozilla/")


def test_low_ram_mode_offline_ocr(monkeypatch):
    from app.engine import offline_ocr
    from app.engine.vision_ocr import iter_document_pages, process_document

    monkeypatch.setenv("LOW_RAM_MODE", "1")
    offline_ocr._release_det_engine()
    offline_ocr._release_rec_engines()
    sample = Path(__file__).resolve().parent.parent.parent / "Mẫu để test" / "mau-cong-van-giai-trinh-ho-so-xac-minh-hd-mua-ban-thuc-te.webp"
    ir = process_document(sample.read_bytes(), sample.name, api_key=None)
    assert len(ir.pages) == 1
    assert any(b.type == "header_columns" for b in ir.pages[0].blocks)
    assert offline_ocr._DET_ENGINE is None
    assert offline_ocr._REC_ENGINES is None

    pages_from_path = list(iter_document_pages(None, sample.name, api_key=None, file_path=sample))
    assert len(pages_from_path) == 1
    assert offline_ocr._DET_ENGINE is None
    assert offline_ocr._REC_ENGINES is None


def test_head_root_returns_200():
    with TestClient(app) as client:
        res = client.head("/")
        assert res.status_code == 200
