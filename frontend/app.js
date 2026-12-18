const state = {
  accountId: localStorage.getItem("fk_account_id") || "",
  geminiKey: localStorage.getItem("fk_gemini_key") || "",
  hasServerKey: false,
  selectedFile: null,
  currentJobId: null,
  activeOrderCode: null,
  pollTimer: null,
  qrTimer: null,
  orderRequestSeq: 0,
  selectedPackageId: null,
  packagesCache: null,
  lastFocusedEl: null,
  pdfPages: [],
  pdfPageIdx: 0,
  targetFormat: "docx",
  fontName: localStorage.getItem("fk_font_name") || "Times New Roman",
  fontSize: localStorage.getItem("fk_font_size") || "auto",
  progressTimer: null,
  convertStartMs: 0,
  activeTaskId: null,
  renderedPageCount: 0,
  pageSlots: [],
  previewCounter: { tableCount: 0 },
  sourceBlobUrl: "",
  sourceIsPdf: false,
  isComparing: false,
  isAuthenticated: false,
  hasPaid: false,
  credits: 3,
  user: null,
  pendingTopupPkg: null,
  authConfig: null,
  toastTimer: null,
};

function showToast(msg, type = "success") {
  const node = el("toast");
  if (!node) return;
  node.textContent = msg;
  node.className = `toast ${type === "info" ? "info" : ""}`.trim();
  clearTimeout(state.toastTimer);
  state.toastTimer = setTimeout(() => node.classList.add("hidden"), 3200);
}

const el = (id) => document.getElementById(id);

async function safeFetchJson(url, options) {
  const res = await fetch(url, options);
  const raw = await res.text();
  let data = null;
  if (raw) {
    try {
      data = JSON.parse(raw);
    } catch (_) {
      data = null;
    }
  }
  if (!res.ok) {
    const serverDetail = data && typeof data.detail === "string" ? data.detail : "";
    const msg = serverDetail || (
      res.status >= 500
        ? "Máy chủ đang bận hoặc vừa khởi động lại. Vui lòng thử lại sau vài giây."
        : `Yêu cầu thất bại (HTTP ${res.status}).`
    );
    const err = new Error(msg);
    err.status = res.status;
    throw err;
  }
  if (!data || typeof data !== "object") {
    const err = new Error("Kết nối máy chủ bị gián đoạn trước khi trả dữ liệu. Vui lòng thử lại.");
    err.status = res.status || 502;
    throw err;
  }
  return data;
}

function headers(extra = {}) {
  const h = { ...extra };
  if (state.accountId) h["X-Account-Id"] = state.accountId;
  return h;
}

function updateEngineBadge() {
  const active = Boolean(state.geminiKey || state.hasServerKey);
  el("engineDot").className = "dot " + (active ? "dot-green" : "dot-amber");
  el("engineLabel").textContent = active
    ? "Vision AI (99%)"
    : "Offline VietOCR";
  el("offlineNotice").classList.toggle("hidden", active);
}

function syncCreditsUI(credits) {
  state.credits = Math.max(0, Number(credits ?? state.credits ?? 0));
  el("creditCount").textContent = state.credits;

  const pill = el("creditPill");
  if (pill) pill.classList.toggle("credit-pill-empty", state.credits <= 0);

  const banner = el("creditAlertBanner");
  const textEl = el("creditAlertText");
  const actionBtn = el("btnCreditAlertAction");
  if (banner && textEl && actionBtn) {
    if (state.credits <= 0) {
      banner.classList.remove("hidden");
      if (state.isAuthenticated) {
        textEl.textContent = "Bạn đã hết lượt chuyển đổi. Vui lòng nạp thêm Xu để tiếp tục.";
        actionBtn.textContent = "+ Nạp Xu ngay";
      } else {
        textEl.textContent = "Bạn đã dùng hết 3 lượt miễn phí. Đăng nhập Google để mua gói tiếp tục.";
        actionBtn.textContent = "Đăng nhập Google";
      }
    } else {
      banner.classList.add("hidden");
    }
  }

  const btn = el("btnConvert");
  if (btn && !btn.classList.contains("is-loading")) {
    btn.classList.toggle("btn-convert-blocked", state.credits <= 0);
    el("convertBtnText").textContent = state.credits <= 0
      ? (state.isAuthenticated ? "Hết lượt — Bấm để nạp Xu" : "Hết 3 lượt free — Đăng nhập Google")
      : (state.targetFormat === "xlsx" ? "Chuyển đổi sang Excel (.xlsx)" : "Chuyển đổi sang Word (.docx)");
  }
}

function renderAuthUI(data) {
  state.isAuthenticated = Boolean(data.is_authenticated);
  state.hasPaid = Boolean(data.has_paid);
  state.user = state.isAuthenticated ? { name: data.name || data.email, email: data.email, avatar: data.avatar_url } : null;

  if (el("creditLabel")) {
    el("creditLabel").textContent = state.isAuthenticated ? "Lượt:" : "Free (≤10 trang):";
  }
  syncCreditsUI(data.credits);

  const btnLoginWrap = el("btnLoginWrap");
  const btnLogin = el("btnLogin");
  const userPill = el("userPill");
  if (state.isAuthenticated && state.user) {
    if (btnLoginWrap) btnLoginWrap.classList.add("hidden");
    if (btnLogin) btnLogin.classList.add("hidden");
    if (userPill) {
      userPill.classList.remove("hidden");
      el("userName").textContent = state.user.name || state.user.email || "Google";
      const avatar = el("userAvatar");
      const initial = el("userInitial");
      if (state.user.avatar) {
        avatar.src = state.user.avatar;
        avatar.classList.remove("hidden");
        initial.classList.add("hidden");
      } else {
        avatar.classList.add("hidden");
        initial.classList.remove("hidden");
        initial.textContent = (state.user.name || "G").trim().charAt(0).toUpperCase();
      }
    }
  } else {
    if (btnLoginWrap) btnLoginWrap.classList.remove("hidden");
    if (btnLogin) btnLogin.classList.remove("hidden");
    if (userPill) userPill.classList.add("hidden");
    initTopbarGoogleButton();
  }
}

async function initTopbarGoogleButton() {
  const topSlot = el("topbarGoogleBtn");
  const fallbackBtn = el("btnLogin");
  if (!topSlot || state.isAuthenticated) return;
  try {
    const cfg = await fetchAuthConfig();
    if (!cfg.google_client_id) return;
    await loadGsiScript();
    if (!state.gsiInitialized) {
      window.google.accounts.id.initialize({
        client_id: cfg.google_client_id,
        callback: (resp) => completeGoogleLogin({ id_token: resp.credential }),
      });
      state.gsiInitialized = true;
    }
    topSlot.innerHTML = "";
    window.google.accounts.id.renderButton(topSlot, {
      theme: "outline",
      size: "medium",
      text: "signin_with",
      shape: "pill",
    });
    if (fallbackBtn) fallbackBtn.classList.add("hidden");
  } catch {
    if (fallbackBtn) fallbackBtn.classList.remove("hidden");
  }
}

async function loadAccount() {
  try {
    const data = await safeFetchJson("/api/account", { headers: headers() });
    state.accountId = data.account_id;
    localStorage.setItem("fk_account_id", data.account_id);
    state.hasServerKey = data.has_server_gemini_key;
    renderAuthUI(data);
    updateEngineBadge();
    loadHistory();
    loadLandingPricing();
  } catch (err) {
    showToast(err.message || "Không tải được thông tin tài khoản.", "info");
  }
}

function setFile(file) {
  if (!file) return;
  if (state.sourceBlobUrl) {
    URL.revokeObjectURL(state.sourceBlobUrl);
    state.sourceBlobUrl = "";
  }
  state.activeTaskId = null;
  state.selectedFile = file;
  el("dropEmpty").classList.add("hidden");
  el("sourcePreviewWrap").classList.remove("hidden");
  el("selectedFileName").textContent = file.name;
  el("btnConvert").disabled = false;
  el("statusMsg").textContent = "";
  el("statusMsg").classList.remove("error");

  const isPdf = file.type === "application/pdf" || file.name.toLowerCase().endsWith(".pdf");
  const blobUrl = URL.createObjectURL(file);
  state.sourceBlobUrl = blobUrl;
  state.sourceIsPdf = isPdf;
  el("pdfRangeBar").classList.toggle("hidden", !isPdf);
  if (isPdf) {
    el("sourceImg").classList.add("hidden");
    el("sourcePdfFrame").src = `${blobUrl}#view=FitH`;
    el("sourcePdfFrame").classList.remove("hidden");
  } else {
    el("sourcePdfFrame").classList.add("hidden");
    el("sourceImg").src = blobUrl;
    el("sourceImg").classList.remove("hidden");
  }
  syncCompareSource();
}

async function loadSample(sampleId, displayName) {
  el("studio").scrollIntoView({ behavior: "smooth" });
  const res = await fetch(`/api/samples/${sampleId}`);
  const blob = await res.blob();
  const file = new File([blob], displayName, { type: blob.type || "image/png" });
  setFile(file);
}

function escapeHtml(str) {
  return String(str)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;");
}

function renderRuns(runs) {
  return (runs || []).map((r) => {
    let html = escapeHtml(r.text || "");
    if (r.bold) html = `<strong>${html}</strong>`;
    if (r.italic) html = `<em>${html}</em>`;
    if (r.underline) html = `<u>${html}</u>`;
    if (r.size_pt && Number(r.size_pt) > 0) {
      const px = Math.max(12, Math.min(24, Number(r.size_pt) * 1.2)).toFixed(1);
      html = `<span style="font-size:${px}px">${html}</span>`;
    }
    return html;
  }).join("");
}

function applyParagraphStyles(p, block, defaultAlign = "left") {
  let cls = "doc-p";
  if (block.bottom_border) cls += " doc-p-ruled";
  if (block.is_footer) cls += " doc-p-footer";
  p.className = cls;
  p.style.textAlign = block.align || defaultAlign;
  if (block.space_before_pt > 0) p.style.marginTop = `${block.space_before_pt}pt`;
  if (block.space_after_pt !== undefined && block.space_after_pt !== null) {
    p.style.marginBottom = `${block.space_after_pt}pt`;
  }
  if (block.indent_left_pt > 0) p.style.paddingLeft = `${block.indent_left_pt}pt`;
  if (block.first_line_indent_pt > 0) p.style.textIndent = `${block.first_line_indent_pt}pt`;
}

function computeTableColCount(b) {
  const rows = b.rows || [];
  if (!rows.length) return 0;
  const occupied = new Set();
  let maxCols = 0;
  rows.forEach((row, rIdx) => {
    let cIdx = 0;
    row.forEach((cell) => {
      while (occupied.has(`${rIdx}:${cIdx}`)) cIdx += 1;
      const rs = Math.max(1, Number(cell.rowspan) || 1);
      const cs = Math.max(1, Number(cell.colspan) || 1);
      maxCols = Math.max(maxCols, cIdx + cs);
      for (let rr = rIdx; rr < rIdx + rs; rr++) {
        for (let cc = cIdx; cc < cIdx + cs; cc++) {
          occupied.add(`${rr}:${cc}`);
        }
      }
      cIdx += cs;
    });
  });
  return maxCols;
}

function excelColLetter(idx) {
  let n = idx + 1;
  let out = "";
  while (n > 0) {
    const rem = (n - 1) % 26;
    out = String.fromCharCode(65 + rem) + out;
    n = Math.floor((n - 1) / 26);
  }
  return out;
}

function buildTableElement(b, options = {}) {
  const excelGrid = Boolean(options.excelGrid);
  const tbl = document.createElement("table");
  tbl.className = "doc-table"
    + (b.bordered === false ? " borderless" : "")
    + (excelGrid ? " doc-table-excel" : "");

  const numCols = Math.max(computeTableColCount(b), (b.col_widths_pct || []).length);
  if (numCols > 0) {
    const colgroup = document.createElement("colgroup");
    if (excelGrid) {
      const rowHdrCol = document.createElement("col");
      rowHdrCol.className = "excel-row-col";
      colgroup.appendChild(rowHdrCol);
    }
    const rawWidths = Array.isArray(b.col_widths_pct) && b.col_widths_pct.length === numCols
      ? b.col_widths_pct.map((w) => Math.max(1, Number(w) || 0))
      : Array(numCols).fill(100 / numCols);
    const totalW = rawWidths.reduce((acc, w) => acc + w, 0) || 100;
    rawWidths.forEach((w) => {
      const col = document.createElement("col");
      const pct = (w / totalW) * 100;
      col.style.width = excelGrid
        ? `calc(${pct.toFixed(2)}% - ${(38 * (pct / 100)).toFixed(2)}px)`
        : `${pct.toFixed(2)}%`;
      colgroup.appendChild(col);
    });
    tbl.appendChild(colgroup);
  }

  if (excelGrid && numCols > 0) {
    const thead = document.createElement("thead");
    const hdrRow = document.createElement("tr");
    const corner = document.createElement("th");
    corner.className = "excel-corner";
    corner.scope = "col";
    corner.setAttribute("aria-label", "Số dòng");
    hdrRow.appendChild(corner);
    for (let c = 0; c < numCols; c++) {
      const th = document.createElement("th");
      th.className = "excel-col-hdr";
      th.scope = "col";
      th.textContent = excelColLetter(c);
      hdrRow.appendChild(th);
    }
    thead.appendChild(hdrRow);
    tbl.appendChild(thead);
  }

  const tbody = document.createElement("tbody");
  (b.rows || []).forEach((row, rIdx) => {
    const tr = document.createElement("tr");
    if (excelGrid) {
      const rowTh = document.createElement("th");
      rowTh.className = "excel-row-hdr";
      rowTh.scope = "row";
      rowTh.textContent = String(rIdx + 1);
      tr.appendChild(rowTh);
    }
    row.forEach((cell) => {
      const td = document.createElement("td");
      if (cell.rowspan > 1) td.rowSpan = cell.rowspan;
      if (cell.colspan > 1) td.colSpan = cell.colspan;
      td.style.textAlign = cell.align || "left";
      if (cell.bg_hex) {
        const cleanHex = String(cell.bg_hex).replace(/^#/, "");
        if (/^[0-9a-fA-F]{6}$/.test(cleanHex)) {
          td.style.backgroundColor = `#${cleanHex}`;
        }
      }
      let content = "";
      if (cell.runs && cell.runs.length) {
        content = renderRuns(cell.runs);
      } else {
        content = escapeHtml(cell.text || "");
        if (cell.italic) content = `<em>${content}</em>`;
        if (cell.bold) content = `<strong>${content}</strong>`;
      }
      td.innerHTML = content || "&nbsp;";
      tr.appendChild(td);
    });
    tbody.appendChild(tr);
  });
  tbl.appendChild(tbody);
  return tbl;
}

function renderBlockInto(parentEl, b, excelContainer, stateCounter) {
  if (b.type === "header_columns") {
    const div = document.createElement("div");
    div.className = "doc-header-cols";
    const leftPct = Math.max(15, Math.min(85, Number(b.left_width_pct) || 40));
    div.style.gridTemplateColumns = `${leftPct}% ${100 - leftPct}%`;
    const left = document.createElement("div");
    (b.left_lines || []).forEach((l) => {
      const p = document.createElement("p");
      applyParagraphStyles(p, l, "center");
      p.innerHTML = l.box_border ? `<span class="doc-p-boxed">${renderRuns(l.runs)}</span>` : renderRuns(l.runs);
      left.appendChild(p);
    });
    const right = document.createElement("div");
    (b.right_lines || []).forEach((l) => {
      const p = document.createElement("p");
      applyParagraphStyles(p, l, "center");
      p.innerHTML = l.box_border ? `<span class="doc-p-boxed">${renderRuns(l.runs)}</span>` : renderRuns(l.runs);
      right.appendChild(p);
    });
    div.append(left, right);
    parentEl.appendChild(div);
  } else if (b.type === "columns") {
    const cols = document.createElement("div");
    cols.className = "doc-columns-2";
    const leftPct = Math.max(25, Math.min(75, Number(b.left_width_pct) || 50));
    cols.style.gridTemplateColumns = `${leftPct}% ${100 - leftPct}%`;
    const leftCol = document.createElement("div");
    leftCol.className = "doc-col";
    (b.left_blocks || []).forEach((sub) => renderBlockInto(leftCol, sub, excelContainer, stateCounter));
    const rightCol = document.createElement("div");
    rightCol.className = "doc-col";
    (b.right_blocks || []).forEach((sub) => renderBlockInto(rightCol, sub, excelContainer, stateCounter));
    cols.append(leftCol, rightCol);
    parentEl.appendChild(cols);
  } else if (b.type === "paragraph") {
    const p = document.createElement("p");
    applyParagraphStyles(p, b, "left");
    const html = renderRuns(b.runs) || "&nbsp;";
    p.innerHTML = b.box_border ? `<span class="doc-p-boxed">${html}</span>` : html;
    parentEl.appendChild(p);
  } else if (b.type === "image" && b.data_url) {
    const wrap = document.createElement("div");
    wrap.style.textAlign = b.align || "center";
    wrap.style.margin = "8px 0";
    const img = document.createElement("img");
    img.src = b.data_url;
    img.alt = b.caption || "Hình ảnh trích xuất từ tài liệu";
    img.style.maxWidth = `${b.width_pct || 60}%`;
    img.style.height = "auto";
    img.style.borderRadius = "4px";
    wrap.appendChild(img);
    parentEl.appendChild(wrap);
  } else if (b.type === "table") {
    stateCounter.tableCount += 1;
    parentEl.appendChild(buildTableElement(b, { excelGrid: false }));

    const sheetCard = document.createElement("section");
    sheetCard.className = "excel-sheet-card";
    const sheetHead = document.createElement("div");
    sheetHead.className = "excel-sheet-head";
    const numRows = (b.rows || []).length;
    const numCols = computeTableColCount(b);
    sheetHead.innerHTML = `<strong>Sheet: Bang_${stateCounter.tableCount}</strong><span>${numRows} dòng × ${numCols} cột</span>`;
    const gridWrap = document.createElement("div");
    gridWrap.className = "excel-grid-wrap";
    gridWrap.appendChild(buildTableElement(b, { excelGrid: true }));
    sheetCard.append(sheetHead, gridWrap);
    excelContainer.appendChild(sheetCard);
  }
}

function renderPreview(ir) {
  const container = el("docPreview");
  const excelContainer = el("excelPreview");
  container.innerHTML = "";
  excelContainer.innerHTML = "";
  const stateCounter = { tableCount: 0 };

  (ir.pages || []).forEach((page) => {
    const sheet = document.createElement("div");
    const isLand = page.orientation === "landscape";
    sheet.className = "doc-sheet" + (isLand ? " doc-sheet-landscape" : "");
    (page.blocks || []).forEach((b) => renderBlockInto(sheet, b, excelContainer, stateCounter));
    container.appendChild(sheet);
  });

  el("outputEmpty").classList.add("hidden");
  container.classList.remove("hidden");

  if (stateCounter.tableCount > 0) {
    el("excelEmpty").classList.add("hidden");
    excelContainer.classList.remove("hidden");
  } else {
    el("excelEmpty").classList.remove("hidden");
    excelContainer.classList.add("hidden");
  }
}

function initProgressivePreview(pagesMeta) {
  const container = el("docPreview");
  const excelContainer = el("excelPreview");
  container.innerHTML = "";
  excelContainer.innerHTML = "";
  state.renderedPageCount = 0;
  state.previewCounter = { tableCount: 0 };
  state.pageSlots = [];

  const frag = document.createDocumentFragment();
  (pagesMeta || []).forEach((meta, idx) => {
    const sheet = document.createElement("div");
    const isLand = meta.orientation === "landscape";
    sheet.className = "doc-sheet doc-sheet-pending" + (isLand ? " doc-sheet-landscape" : "");
    sheet.dataset.pageIdx = String(idx);

    const box = document.createElement("div");
    box.className = "doc-pending-box";
    const row = document.createElement("div");
    row.className = "doc-pending-row";
    const labelEl = document.createElement("span");
    labelEl.className = "doc-pending-label";
    labelEl.textContent = idx === 0
      ? `Đang chuyển đổi trang ${meta.page_number}...`
      : `Đang chờ trang ${meta.page_number}...`;
    const pctEl = document.createElement("span");
    pctEl.className = "doc-pending-pct";
    pctEl.textContent = idx === 0 ? "5%" : "0%";
    row.append(labelEl, pctEl);

    const track = document.createElement("div");
    track.className = "doc-pending-track";
    const fillEl = document.createElement("div");
    fillEl.className = "doc-pending-fill";
    fillEl.style.width = idx === 0 ? "5%" : "0%";
    track.appendChild(fillEl);

    box.append(row, track);
    sheet.appendChild(box);
    frag.appendChild(sheet);
    state.pageSlots.push({ sheet, meta, labelEl, pctEl, fillEl });
  });

  container.appendChild(frag);
  el("outputEmpty").classList.add("hidden");
  container.classList.remove("hidden");
  el("excelEmpty").classList.remove("hidden");
  el("excelPreview").classList.add("hidden");
}

function applyProgressSnapshot(prog) {
  const excelContainer = el("excelPreview");
  const newPages = prog.new_pages || [];
  newPages.forEach((page) => {
    const idx = state.renderedPageCount;
    const slot = state.pageSlots[idx];
    if (!slot) return;
    slot.sheet.className = "doc-sheet" + (page.orientation === "landscape" ? " doc-sheet-landscape" : "");
    slot.sheet.innerHTML = "";
    (page.blocks || []).forEach((b) => renderBlockInto(slot.sheet, b, excelContainer, state.previewCounter));
    state.renderedPageCount += 1;
  });

  if (state.previewCounter.tableCount > 0) {
    el("excelEmpty").classList.add("hidden");
    excelContainer.classList.remove("hidden");
  }

  const activeSlot = state.pageSlots[state.renderedPageCount];
  if (activeSlot && prog.status === "running") {
    const activePct = Math.max(0, Math.min(99, Number(prog.current_page_pct) || 0));
    activeSlot.labelEl.textContent = `Đang chuyển đổi trang ${activeSlot.meta.page_number}...`;
    activeSlot.pctEl.textContent = `${activePct}%`;
    activeSlot.fillEl.style.width = `${activePct}%`;
  }

  const total = Math.max(1, Number(prog.total_pages) || 1);
  const done = Number(prog.completed_count) || 0;
  const sub = prog.status === "done" ? 0 : (Number(prog.current_page_pct) || 0) / 100;
  const overallPct = prog.status === "done"
    ? 100
    : Math.min(99, Math.max(2, Math.round(((done + sub) / total) * 100)));
  setProgress(overallPct, total > 1 ? `Đang xử lý ${done}/${total} trang (${overallPct}%)` : null);
}

function syncCompareSource() {
  if (!state.sourceBlobUrl) return;
  if (state.sourceIsPdf) {
    el("compareImg").classList.add("hidden");
    el("comparePdfFrame").src = `${state.sourceBlobUrl}#view=FitH`;
    el("comparePdfFrame").classList.remove("hidden");
  } else {
    el("comparePdfFrame").classList.add("hidden");
    el("compareImg").src = state.sourceBlobUrl;
    el("compareImg").classList.remove("hidden");
  }
}

function toggleCompare(forceState = null) {
  state.isComparing = forceState !== null ? forceState : !state.isComparing;
  el("compareLayout").classList.toggle("is-comparing", state.isComparing);
  el("compareSourcePane").classList.toggle("hidden", !state.isComparing);
  el("btnCompareToggle").textContent = state.isComparing ? "Đóng đối chiếu" : "Đối chiếu bản gốc";
  if (state.isComparing) syncCompareSource();
}

function syncFormatUI() {
  const fmt = el("outputFormatSelect").value;
  state.targetFormat = fmt;
  if (!el("btnConvert").classList.contains("is-loading")) {
    el("convertBtnText").textContent = fmt === "xlsx"
      ? "Chuyển đổi sang Excel (.xlsx)"
      : "Chuyển đổi sang Word (.docx)";
  }
  el("tabBtnWord").classList.toggle("hidden", fmt !== "docx");
  el("tabBtnExcel").classList.toggle("hidden", fmt !== "xlsx");
  el("btnDownloadDocx").classList.toggle("hidden", fmt !== "docx");
  el("btnDownloadXlsx").classList.toggle("hidden", fmt !== "xlsx");
  const tabBtn = document.querySelector(`[role="tab"][data-tab="${fmt === "xlsx" ? "excel" : "word"}"]`);
  if (tabBtn) activateTab(tabBtn, false);
}

function formatDuration(ms) {
  const sec = Math.max(0, ms) / 1000;
  if (sec < 60) return `${sec.toFixed(1)}s`;
  const mins = Math.floor(sec / 60);
  const rem = Math.round(sec % 60);
  return `${mins}m ${rem}s`;
}

function setProgress(pct, customBtnText = null) {
  const clamped = Math.max(0, Math.min(100, Math.round(pct)));
  el("progressFill").style.width = `${clamped}%`;
  el("progressPct").textContent = `${clamped}%`;
  if (el("btnConvert").classList.contains("is-loading")) {
    el("convertBtnText").textContent = customBtnText || `Đang xử lý ${clamped}%`;
  }
}

function setConvertLoading(isLoading) {
  const btn = el("btnConvert");
  btn.classList.toggle("is-loading", isLoading);
  btn.disabled = isLoading || !state.selectedFile;
  el("outputFormatSelect").disabled = isLoading;
  el("convertSpinner").classList.toggle("hidden", !isLoading);
  el("convertDots").classList.toggle("hidden", !isLoading);

  clearInterval(state.progressTimer);
  const taskActions = el("convertTaskActions");
  const btnPause = el("btnPauseResume");
  if (isLoading) {
    state.convertPaused = false;
    state.convertStartMs = performance.now();
    el("progressWrap").classList.remove("hidden");
    if (taskActions) taskActions.classList.remove("hidden");
    if (btnPause) {
      btnPause.classList.add("hidden");
      btnPause.textContent = "Tạm dừng";
      btnPause.disabled = false;
    }
    if (el("btnCancelConvert")) el("btnCancelConvert").disabled = false;
    setProgress(2);
    el("progressTime").textContent = "0.0s";
    state.progressTimer = setInterval(() => {
      if (!state.convertPaused) {
        el("progressTime").textContent = formatDuration(performance.now() - state.convertStartMs);
      }
    }, 250);
  } else {
    if (taskActions) taskActions.classList.add("hidden");
    syncCreditsUI(state.credits);
  }
}

async function handleConvert() {
  if (!state.selectedFile) return;
  const btn = el("btnConvert");
  if (state.credits <= 0) {
    el("progressWrap").classList.add("hidden");
    el("statusMsg").classList.add("error");
    if (!state.isAuthenticated) {
      el("statusMsg").textContent = "Đã hết 3 lượt miễn phí. Vui lòng đăng nhập Google để mua gói.";
      state.pendingTopupPkg = "__open__";
      openAuthModal("Đã hết 3 lượt miễn phí.", btn);
    } else {
      el("statusMsg").textContent = "Hết lượt chuyển đổi. Vui lòng nạp thêm Xu qua VietQR.";
      openTopupModal(null, btn);
    }
    return;
  }
  setConvertLoading(true);
  el("btnDownloadDocx").disabled = true;
  el("btnDownloadXlsx").disabled = true;
  el("statusMsg").classList.remove("error");
  el("statusMsg").textContent = "Đang khởi tạo & phân tích tài liệu...";

  try {
    const fd = new FormData();
    fd.append("file", state.selectedFile);
    if (state.geminiKey) fd.append("gemini_api_key", state.geminiKey);
    if (state.sourceIsPdf && !el("chkAllPages").checked) {
      const pf = el("pageFromInput").value.trim();
      const pt = el("pageToInput").value.trim();
      if (pf) fd.append("page_from", pf);
      if (pt) fd.append("page_to", pt);
    }

    const startData = await safeFetchJson("/api/convert/start", {
      method: "POST",
      headers: headers(),
      body: fd,
    });

    const taskId = startData.task_id;
    state.activeTaskId = taskId;
    if (el("btnPauseResume")) {
      el("btnPauseResume").classList.toggle("hidden", (startData.total_pages || 1) <= 1);
    }
    initProgressivePreview(startData.pages_meta);
    el("statusMsg").textContent = `Đang chuyển đổi 0/${startData.total_pages} trang...`;

    let finalProg = null;
    let pollRetry = 0;
    while (state.activeTaskId === taskId) {
      let prog;
      try {
        prog = await safeFetchJson(`/api/convert/${taskId}/progress?after=${state.renderedPageCount}`);
        pollRetry = 0;
      } catch (pollErr) {
        if ((!pollErr.status || pollErr.status >= 500) && pollRetry < 3) {
          pollRetry += 1;
          el("statusMsg").textContent = `Đang kết nối lại máy chủ (${pollRetry}/3)...`;
          await new Promise((r) => setTimeout(r, pollRetry * 1000));
          continue;
        }
        throw pollErr;
      }

      applyProgressSnapshot(prog);
      if (prog.status === "running" || prog.status === "paused") {
        state.convertPaused = prog.status === "paused";
        if (el("btnPauseResume")) {
          el("btnPauseResume").textContent = state.convertPaused ? "Tiếp tục" : "Tạm dừng";
        }
        el("statusMsg").textContent = state.convertPaused
          ? `Đã tạm dừng ở ${prog.completed_count}/${prog.total_pages} trang — bấm Tiếp tục để chạy nốt.`
          : `Đang chuyển đổi ${prog.completed_count}/${prog.total_pages} trang — trang ${prog.current_page_number} (${prog.current_page_pct}%)...`;
        await new Promise((r) => setTimeout(r, 450));
        continue;
      }
      if (prog.status === "cancelled") {
        el("statusMsg").classList.remove("error");
        el("statusMsg").textContent = "Đã hủy chuyển đổi.";
        return;
      }
      if (prog.status === "error") {
        throw new Error(prog.error || "Chuyển đổi thất bại");
      }
      finalProg = prog;
      break;
    }

    if (!finalProg) return;
    state.currentJobId = finalProg.job_id;
    const elapsedStr = formatDuration(finalProg.elapsed_ms || (performance.now() - state.convertStartMs));
    setProgress(100);
    el("progressTime").textContent = elapsedStr;
    syncCreditsUI(finalProg.credits_remaining);
    el("btnDownloadDocx").disabled = false;
    el("btnDownloadXlsx").disabled = false;
    el("btnCompareToggle").classList.remove("hidden");
    const modeNote = finalProg.engine_used === "gemini-vision"
      ? "Vision AI chuẩn 99%"
      : finalProg.engine_used === "pdf-native"
        ? "PDF gốc chuẩn xác"
        : "Offline VietOCR (Tiếng Việt + Bảng gộp ô, miễn phí)";
    const warnText = finalProg.warnings && finalProg.warnings.length ? ` — ${finalProg.warnings[0]}` : "";
    el("statusMsg").textContent = `Hoàn tất (${modeNote}, ${finalProg.total_pages} trang, ${elapsedStr})${warnText}.`;
    syncFormatUI();
    loadHistory();
  } catch (err) {
    el("progressTime").textContent = formatDuration(performance.now() - state.convertStartMs);
    el("statusMsg").classList.add("error");
    el("statusMsg").textContent = err.message;
    if (state.renderedPageCount === 0) {
      const container = el("docPreview");
      if (container) {
        container.innerHTML = `
          <div class="doc-error-card" role="alert">
            <div class="doc-error-title">Không thể hoàn tất chuyển đổi</div>
            <p class="doc-error-msg">${escapeHtml(err.message)}</p>
            <button id="btnRetryConvert" class="btn btn-outline btn-sm" type="button">Thử chuyển đổi lại</button>
          </div>
        `;
        const retryBtn = el("btnRetryConvert");
        if (retryBtn) retryBtn.onclick = () => handleConvert();
      }
    }
    if (err.message.includes("OUT_OF_FREE_TRIALS")) {
      state.pendingTopupPkg = "__open__";
      openAuthModal("Đã hết 3 lượt miễn phí. Đăng nhập Google để nạp Xu tiếp tục.", btn);
    } else if (err.message.includes("Hết lượt")) {
      openTopupModal(null, btn);
    }
  } finally {
    state.activeTaskId = null;
    setConvertLoading(false);
  }
}

async function loadHistory() {
  try {
    const data = await safeFetchJson("/api/jobs", { headers: headers() });
    const list = el("historyList");
    if (!data.jobs || data.jobs.length === 0) {
      list.innerHTML = `<p class="hint">Chưa có tài liệu nào được chuyển đổi trong phiên này.</p>`;
      return;
    }
    list.innerHTML = "";
    data.jobs.forEach((j) => {
      const row = document.createElement("div");
      row.className = "history-item";
      row.innerHTML = `
        <div>
          <div class="history-title">${escapeHtml(j.filename)}</div>
          <div class="history-meta">${escapeHtml(j.engine_used)} • ${j.page_count} trang</div>
        </div>
        <div class="download-group">
          <button class="btn btn-emerald btn-sm" type="button" data-fmt="docx">Word</button>
          <button class="btn btn-outline btn-sm" type="button" data-fmt="xlsx">Excel</button>
        </div>
      `;
      row.querySelectorAll("button[data-fmt]").forEach((dlBtn) => {
        dlBtn.onclick = () => {
          window.location.href = buildDownloadUrl(j.job_id, dlBtn.dataset.fmt);
        };
      });
      list.appendChild(row);
    });
  } catch (_) {}
}

async function fetchPackages() {
  if (state.packagesCache) return state.packagesCache;
  state.packagesCache = await safeFetchJson("/api/packages");
  return state.packagesCache;
}

async function loadLandingPricing() {
  const data = await fetchPackages();
  const grid = el("landingPricingGrid");
  grid.innerHTML = "";
  data.packages.forEach((pkg) => {
    const unitVnd = Math.round(pkg.amount_vnd / Math.max(1, pkg.credits));
    const isTest = pkg.id === "test_2k";
    const subNote = isTest
      ? "Trải nghiệm quy trình chuyển khoản PayOS tự động thật."
      : "Mở khóa PDF không giới hạn số trang.";
    const card = document.createElement("div");
    card.className = "pricing-card" + (pkg.id === "pro" ? " featured" : "") + (isTest ? " is-test" : "");
    card.innerHTML = `
      <div>
        <span class="pricing-badge${isTest ? " badge-test" : ""}">${escapeHtml(pkg.badge)}</span>
        <h3>${escapeHtml(pkg.name)}</h3>
        <div class="pricing-price">${pkg.amount_vnd.toLocaleString("vi-VN")}đ</div>
        <div class="pricing-meta">${pkg.credits} lượt • ~${unitVnd.toLocaleString("vi-VN")}đ/lượt</div>
        <div class="pricing-sub">${subNote}</div>
      </div>
      <button class="btn ${pkg.id === "pro" ? "btn-primary" : "btn-outline"} btn-lg" type="button">
        ${isTest ? "Test chuyển khoản 2K" : "Mua gói qua VietQR"}
      </button>
    `;
    const btn = card.querySelector("button");
    btn.onclick = () => openTopupModal(pkg.id, btn);
    grid.appendChild(card);
  });
}

function getFocusableInside(container) {
  return Array.from(
    container.querySelectorAll(
      'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
    )
  ).filter((node) => !node.classList.contains("hidden") && node.offsetParent !== null);
}

function openModal(modalId, triggerEl = null, focusTarget = null) {
  const modal = el(modalId);
  if (!modal) return;
  state.lastFocusedEl = triggerEl || document.activeElement;
  modal.classList.remove("hidden");
  modal.removeAttribute("hidden");
  const target = focusTarget || getFocusableInside(modal)[0];
  if (target) {
    requestAnimationFrame(() => target.focus());
  }
}

function closeModal(modalId) {
  const modal = el(modalId);
  if (!modal || modal.classList.contains("hidden")) return;
  modal.classList.add("hidden");
  modal.setAttribute("hidden", "");
  if (modalId === "modalTopup") {
    clearInterval(state.pollTimer);
    clearInterval(state.qrTimer);
  }
  if (state.lastFocusedEl && typeof state.lastFocusedEl.focus === "function" && document.contains(state.lastFocusedEl)) {
    state.lastFocusedEl.focus();
  }
  state.lastFocusedEl = null;
}

async function fetchAuthConfig() {
  if (state.authConfig) return state.authConfig;
  state.authConfig = await safeFetchJson("/api/auth/config");
  return state.authConfig;
}

function loadGsiScript() {
  if (window.google && window.google.accounts && window.google.accounts.id) return Promise.resolve();
  return new Promise((resolve, reject) => {
    const existing = document.querySelector('script[data-gsi="1"]');
    if (existing) {
      existing.addEventListener("load", resolve);
      existing.addEventListener("error", reject);
      return;
    }
    const s = document.createElement("script");
    s.src = "https://accounts.google.com/gsi/client";
    s.async = true;
    s.defer = true;
    s.dataset.gsi = "1";
    s.onload = resolve;
    s.onerror = reject;
    document.head.appendChild(s);
  });
}

async function completeGoogleLogin(payload) {
  el("authErrorMsg").textContent = "";
  let data;
  try {
    data = await safeFetchJson("/api/auth/google", {
      method: "POST",
      headers: headers({ "Content-Type": "application/json" }),
      body: JSON.stringify(payload),
    });
  } catch (err) {
    el("authErrorMsg").textContent = err.message || "Đăng nhập Google thất bại.";
    return;
  }
  state.accountId = data.account_id;
  localStorage.setItem("fk_account_id", data.account_id);
  renderAuthUI(data);
  loadHistory();
  closeModal("modalAuth");
  showToast(`Đăng nhập thành công: ${data.name || data.email || "Google"}`);
  if (state.pendingTopupPkg) {
    const pkg = state.pendingTopupPkg === "__open__" ? null : state.pendingTopupPkg;
    state.pendingTopupPkg = null;
    openTopupModal(pkg);
  }
}

async function openAuthModal(reasonMsg = null, triggerEl = null) {
  el("authErrorMsg").textContent = "";
  const msgEl = el("authModalMsg");
  if (msgEl) {
    msgEl.textContent = reasonMsg || "";
    msgEl.classList.toggle("hidden", !reasonMsg);
  }
  openModal("modalAuth", triggerEl);

  const cfg = await fetchAuthConfig();
  const wrap = el("googleBtnWrap");
  const demoWrap = el("demoAuthWrap");
  wrap.innerHTML = "";

  if (cfg.google_client_id) {
    demoWrap.classList.add("hidden");
    try {
      await loadGsiScript();
      if (!state.gsiInitialized) {
        window.google.accounts.id.initialize({
          client_id: cfg.google_client_id,
          callback: (resp) => completeGoogleLogin({ id_token: resp.credential }),
        });
        state.gsiInitialized = true;
      }
      window.google.accounts.id.renderButton(wrap, {
        theme: "outline",
        size: "large",
        text: "continue_with",
        shape: "rectangular",
        width: 316,
      });
    } catch {
      el("authErrorMsg").textContent = "Không tải được Google Sign-In. Vui lòng thử lại.";
    }
  } else if (cfg.allow_demo_auth) {
    demoWrap.classList.remove("hidden");
  } else {
    el("authErrorMsg").textContent = "Chưa cấu hình GOOGLE_CLIENT_ID trên server.";
  }
}

async function handleLogout() {
  try {
    const data = await safeFetchJson("/api/auth/logout", { method: "POST", headers: headers() });
    state.accountId = data.account_id;
    localStorage.setItem("fk_account_id", data.account_id);
    renderAuthUI(data);
    loadHistory();
    showToast("Đã đăng xuất tài khoản.", "info");
  } catch (err) {
    showToast(err.message || "Đăng xuất thất bại.", "info");
  }
}

function copyWithFeedback(btnEl, value, label) {
  if (!btnEl) return;
  btnEl.onclick = async () => {
    try {
      await navigator.clipboard.writeText(String(value || ""));
      const prev = btnEl.dataset.origText || btnEl.textContent;
      btnEl.dataset.origText = prev;
      btnEl.textContent = "✓ Đã chép";
      btnEl.classList.add("is-copied");
      clearTimeout(btnEl._copyTimer);
      btnEl._copyTimer = setTimeout(() => {
        btnEl.textContent = prev;
        btnEl.classList.remove("is-copied");
      }, 2000);
      showToast(`Đã sao chép ${label}: ${value}`, "success");
    } catch (_) {}
  };
}

function startQrCountdown(totalSec, onExpire) {
  clearInterval(state.qrTimer);
  const timerEl = el("qrCountdown");
  const fillEl = el("qrTimerFill");
  const endAt = Date.now() + totalSec * 1000;

  const tick = () => {
    const rem = Math.max(0, Math.ceil((endAt - Date.now()) / 1000));
    const mm = String(Math.floor(rem / 60)).padStart(2, "0");
    const ss = String(rem % 60).padStart(2, "0");
    if (timerEl) {
      timerEl.textContent = `${mm}:${ss}`;
      timerEl.classList.toggle("is-warning", rem > 0 && rem <= 120);
    }
    if (fillEl) {
      fillEl.style.width = `${Math.max(0, (rem / totalSec) * 100).toFixed(1)}%`;
      fillEl.classList.toggle("is-warning", rem > 0 && rem <= 120);
    }
    if (rem <= 0) {
      clearInterval(state.qrTimer);
      if (typeof onExpire === "function") onExpire();
    }
  };
  tick();
  state.qrTimer = setInterval(tick, 1000);
}

async function openTopupModal(preselectId = null, triggerEl = null) {
  if (!state.isAuthenticated) {
    state.pendingTopupPkg = preselectId || "__open__";
    openAuthModal("Đăng nhập Google để nạp Xu và lưu lượt chuyển đổi.", triggerEl);
    return;
  }
  openModal("modalTopup", triggerEl);
  const data = await fetchPackages();
  const sel = el("packageSelect");
  const pillsWrap = el("packagePills");
  sel.innerHTML = "";
  if (pillsWrap) pillsWrap.innerHTML = "";

  const chosenId = preselectId || data.packages[0]?.id;
  data.packages.forEach((pkg) => {
    const opt = document.createElement("option");
    opt.value = pkg.id;
    opt.textContent = `${pkg.name} — ${pkg.amount_vnd.toLocaleString("vi-VN")}đ (+${pkg.credits} lượt)`;
    sel.appendChild(opt);

    if (pillsWrap) {
      const pill = document.createElement("button");
      pill.type = "button";
      pill.className = "qr-pkg-pill" + (pkg.id === chosenId ? " active" : "");
      pill.dataset.pkgId = pkg.id;
      pill.setAttribute("role", "radio");
      pill.setAttribute("aria-checked", pkg.id === chosenId ? "true" : "false");
      pill.innerHTML = `
        <span class="qr-pkg-price">${pkg.amount_vnd.toLocaleString("vi-VN")}đ</span>
        <span class="qr-pkg-credits">+${pkg.credits} lượt</span>
      `;
      pill.onclick = () => {
        sel.value = pkg.id;
        selectPackage(pkg.id, pill, data.allow_demo_payment);
      };
      pillsWrap.appendChild(pill);
    }
  });

  if (chosenId) {
    sel.value = chosenId;
    const activePill = pillsWrap?.querySelector(`[data-pkg-id="${chosenId}"]`) || null;
    selectPackage(chosenId, activePill, data.allow_demo_payment);
  }
  sel.onchange = () => {
    const p = pillsWrap?.querySelector(`[data-pkg-id="${sel.value}"]`) || null;
    selectPackage(sel.value, p, data.allow_demo_payment);
  };
}

function showPaymentSuccess(d) {
  clearInterval(state.pollTimer);
  clearInterval(state.qrTimer);
  syncCreditsUI(d.account_credits);
  el("qrBox").classList.add("hidden");
  const successBox = el("qrSuccessBox");
  if (successBox) {
    el("qrSuccessMsg").textContent = `Đã cộng +${d.credits_to_add} lượt chuyển đổi vào tài khoản của bạn.`;
    el("qrSuccessBalance").textContent = `${d.account_credits} lượt`;
    successBox.classList.remove("hidden");
  }
  const doneBtn = el("btnPaymentDone");
  if (doneBtn) {
    doneBtn.onclick = () => closeModal("modalTopup");
  }
  showToast(`Thanh toán thành công! +${d.credits_to_add} lượt chuyển đổi.`, "success");
}

async function selectPackage(packageId, pillEl, allowDemo) {
  state.selectedPackageId = packageId;
  state.orderRequestSeq += 1;
  const reqSeq = state.orderRequestSeq;

  document.querySelectorAll(".qr-pkg-pill").forEach((c) => {
    const active = c === pillEl || c.dataset.pkgId === packageId;
    c.classList.toggle("active", active);
    c.setAttribute("aria-checked", active ? "true" : "false");
  });

  const successBox = el("qrSuccessBox");
  if (successBox) successBox.classList.add("hidden");
  if (el("qrExpiredOverlay")) el("qrExpiredOverlay").classList.add("hidden");

  clearInterval(state.pollTimer);
  clearInterval(state.qrTimer);

  el("qrBox").classList.remove("hidden");
  el("qrStatus").className = "qr-status";
  el("qrStatus").textContent = "Đang tạo mã VietQR...";
  el("qrImage").classList.add("hidden");
  if (el("qrSkeleton")) el("qrSkeleton").classList.remove("hidden");
  if (el("btnPayosLink")) el("btnPayosLink").classList.add("hidden");
  if (el("qrAccountNo")) el("qrAccountNo").textContent = "—";
  if (el("qrAmount")) el("qrAmount").textContent = "—";
  if (el("qrMemo")) el("qrMemo").textContent = "—";

  let order;
  try {
    order = await safeFetchJson("/api/orders", {
      method: "POST",
      headers: headers({ "Content-Type": "application/json" }),
      body: JSON.stringify({ package_id: packageId }),
    });
  } catch (err) {
    if (reqSeq !== state.orderRequestSeq) return;
    el("qrStatus").textContent = err.message || "Không tạo được đơn thanh toán.";
    if (el("qrSkeleton")) el("qrSkeleton").classList.add("hidden");
    return;
  }
  if (reqSeq !== state.orderRequestSeq) return;

  state.activeOrderCode = order.order_code;
  const img = el("qrImage");
  img.onload = () => {
    if (el("qrSkeleton")) el("qrSkeleton").classList.add("hidden");
    img.classList.remove("hidden");
  };
  img.onerror = () => {
    if (el("qrSkeleton")) el("qrSkeleton").classList.add("hidden");
    img.classList.remove("hidden");
  };
  img.src = order.qr_url;

  const bankName = order.bank_name || "MB Bank (Quân Đội)";
  if (el("qrBankChip")) el("qrBankChip").textContent = bankName.split(" (")[0];
  if (el("qrBankName")) el("qrBankName").textContent = bankName;
  if (el("qrAccountName")) el("qrAccountName").textContent = order.account_name || "TRAN DUY KHANG";
  if (el("qrAccountNo")) el("qrAccountNo").textContent = order.account_no || "0812414145";
  el("qrAmount").textContent = `${order.amount_vnd.toLocaleString("vi-VN")}đ`;
  el("qrMemo").textContent = order.transfer_memo;
  el("qrStatus").className = "qr-status";
  el("qrStatus").textContent = "Đang chờ thanh toán • Tự cộng 5–10s";

  copyWithFeedback(el("btnCopyAcc"), order.account_no || "", "số tài khoản");
  copyWithFeedback(el("btnCopyAmount"), String(order.amount_vnd || ""), "số tiền");
  copyWithFeedback(el("btnCopyMemo"), order.transfer_memo || "", "nội dung CK");

  const dlBtn = el("btnDownloadQr");
  if (dlBtn) {
    dlBtn.onclick = async () => {
      const targetUrl = order.qr_download_url || order.qr_url;
      try {
        const res = await fetch(targetUrl);
        const blob = await res.blob();
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = `vietqr-${order.order_code}.png`;
        document.body.appendChild(a);
        a.click();
        a.remove();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
        showToast("Đã tải ảnh mã VietQR về máy.", "success");
      } catch (_) {
        window.open(targetUrl, "_blank", "noopener");
      }
    };
  }

  const refreshBtn = el("btnRefreshQr");
  if (refreshBtn) {
    refreshBtn.onclick = () => selectPackage(state.selectedPackageId || packageId, null, allowDemo);
  }

  startQrCountdown(Number(order.expires_in_sec) || 900, () => {
    clearInterval(state.pollTimer);
    if (el("qrExpiredOverlay")) el("qrExpiredOverlay").classList.remove("hidden");
    el("qrStatus").textContent = "Mã QR đã hết hạn — bấm Tạo mã mới";
  });

  const payosLink = el("btnPayosLink");
  if (payosLink) {
    if (order.checkout_url) {
      payosLink.href = order.checkout_url;
      payosLink.classList.remove("hidden");
    } else {
      payosLink.classList.add("hidden");
    }
  }

  const demoBtn = el("btnDemoConfirm");
  if (allowDemo) {
    demoBtn.classList.remove("hidden");
    demoBtn.onclick = async () => {
      try {
        const d = await safeFetchJson(`/api/orders/${order.order_code}/demo-confirm`, { method: "POST" });
        if (d.status === "PAID") {
          showPaymentSuccess(d);
        }
      } catch (err) {
        showToast(err.message || "Xác nhận thử thất bại.", "info");
      }
    };
  }

  state.pollTimer = setInterval(async () => {
    if (!state.activeOrderCode) return;
    try {
      const d = await safeFetchJson(`/api/orders/${state.activeOrderCode}`);
      if (d.status === "PAID") {
        showPaymentSuccess(d);
      }
    } catch (_) {}
  }, 2500);
}

// Accessible ARIA Tabs
const tabButtons = Array.from(document.querySelectorAll('[role="tab"]'));
const tabPanels = {
  word: el("tabWord"),
  excel: el("tabExcel"),
  history: el("tabHistory"),
};

function activateTab(btn, moveFocus = false) {
  const target = btn.dataset.tab;
  tabButtons.forEach((b) => {
    const active = b === btn;
    b.classList.toggle("active", active);
    b.setAttribute("aria-selected", active ? "true" : "false");
    b.tabIndex = active ? 0 : -1;
  });
  Object.entries(tabPanels).forEach(([key, panel]) => {
    const show = key === target;
    panel.classList.toggle("hidden", !show);
    if (show) {
      panel.removeAttribute("hidden");
    } else {
      panel.setAttribute("hidden", "");
    }
  });
  if (moveFocus) btn.focus();
}

tabButtons.forEach((btn, idx) => {
  btn.onclick = () => activateTab(btn, false);
  btn.onkeydown = (e) => {
    let nextIdx = null;
    if (e.key === "ArrowRight") nextIdx = (idx + 1) % tabButtons.length;
    else if (e.key === "ArrowLeft") nextIdx = (idx - 1 + tabButtons.length) % tabButtons.length;
    else if (e.key === "Home") nextIdx = 0;
    else if (e.key === "End") nextIdx = tabButtons.length - 1;
    if (nextIdx !== null) {
      e.preventDefault();
      activateTab(tabButtons[nextIdx], true);
    }
  };
});

// Event bindings
el("btnChooseFile").onclick = () => el("fileInput").click();
el("btnChangeFile").onclick = () => el("fileInput").click();
el("fileInput").onchange = (e) => setFile(e.target.files[0]);

const dz = el("dropzone");
dz.ondragover = (e) => { e.preventDefault(); dz.classList.add("drag-over"); };
dz.ondragleave = () => dz.classList.remove("drag-over");
dz.ondrop = (e) => {
  e.preventDefault();
  dz.classList.remove("drag-over");
  setFile(e.dataTransfer.files[0]);
};

el("btnSampleCongVan").onclick = () => loadSample("cong-van", "mau-cong-van-giai-trinh.webp");
el("btnSampleKhaoSat").onclick = () => loadSample("phieu-khao-sat", "mau-phieu-khao-sat.png");
el("outputFormatSelect").onchange = syncFormatUI;
el("chkAllPages").onchange = () => {
  el("customRangeInputs").classList.toggle("hidden", el("chkAllPages").checked);
};
el("btnCompareToggle").onclick = () => toggleCompare();
el("btnConvert").onclick = handleConvert;
if (el("btnCancelConvert")) {
  el("btnCancelConvert").onclick = async () => {
    const tid = state.activeTaskId;
    if (!tid) return;
    el("btnCancelConvert").disabled = true;
    el("statusMsg").textContent = "Đang hủy chuyển đổi...";
    await fetch(`/api/convert/${tid}/cancel`, { method: "POST" }).catch(() => {});
  };
}
if (el("btnPauseResume")) {
  el("btnPauseResume").onclick = async () => {
    const tid = state.activeTaskId;
    if (!tid) return;
    const action = state.convertPaused ? "resume" : "pause";
    await fetch(`/api/convert/${tid}/${action}`, { method: "POST" }).catch(() => {});
  };
}
syncFormatUI();
function buildDownloadUrl(jobId, fmt) {
  const f = encodeURIComponent(state.fontName || "Times New Roman");
  if (state.fontSize && state.fontSize !== "auto") {
    return `/api/jobs/${jobId}/download/${fmt}?font=${f}&size=${encodeURIComponent(state.fontSize)}`;
  }
  return `/api/jobs/${jobId}/download/${fmt}?font=${f}`;
}

function applyPreviewFont() {
  const wp = el("docPreview");
  if (!wp) return;
  wp.style.setProperty("--preview-font", `"${state.fontName}", "Times New Roman", serif`);
  if (state.fontSize && state.fontSize !== "auto") {
    wp.style.setProperty("--preview-size", `${state.fontSize}pt`);
  } else {
    wp.style.removeProperty("--preview-size");
  }
}

el("btnDownloadDocx").onclick = () => {
  if (state.currentJobId) window.location.href = buildDownloadUrl(state.currentJobId, "docx");
};
el("btnDownloadXlsx").onclick = () => {
  if (state.currentJobId) window.location.href = buildDownloadUrl(state.currentJobId, "xlsx");
};

if (el("fontNameSelect")) {
  el("fontNameSelect").value = state.fontName;
  el("fontNameSelect").onchange = (e) => {
    state.fontName = e.target.value;
    localStorage.setItem("fk_font_name", state.fontName);
    applyPreviewFont();
  };
}
if (el("fontSizeSelect")) {
  el("fontSizeSelect").value = state.fontSize;
  el("fontSizeSelect").onchange = (e) => {
    state.fontSize = e.target.value;
    localStorage.setItem("fk_font_size", state.fontSize);
    applyPreviewFont();
  };
}
applyPreviewFont();

const openSettings = (e) => {
  el("geminiKeyInput").value = state.geminiKey;
  openModal("modalSettings", e?.currentTarget, el("geminiKeyInput"));
};
el("btnSettings").onclick = openSettings;
if (el("btnQuickKey")) el("btnQuickKey").onclick = openSettings;

el("btnSaveSettings").onclick = () => {
  state.geminiKey = el("geminiKeyInput").value.trim();
  localStorage.setItem("fk_gemini_key", state.geminiKey);
  updateEngineBadge();
  closeModal("modalSettings");
};
el("btnOpenTopup").onclick = (e) => openTopupModal(null, e.currentTarget);
if (el("btnCreditAlertAction")) {
  el("btnCreditAlertAction").onclick = (e) => openTopupModal(null, e.currentTarget);
}
if (el("btnLogin")) {
  el("btnLogin").onclick = (e) => {
    state.pendingTopupPkg = null;
    openAuthModal(null, e.currentTarget);
  };
}
if (el("btnLogout")) el("btnLogout").onclick = handleLogout;
if (el("btnDemoGoogleLogin")) {
  el("btnDemoGoogleLogin").onclick = () => {
    const email = (el("demoEmailInput").value || "").trim() || "khachhang@gmail.com";
    completeGoogleLogin({ demo_email: email, demo_name: email.split("@")[0] });
  };
}

document.querySelectorAll("[data-close]").forEach((btn) => {
  btn.onclick = () => closeModal(btn.dataset.close);
});

document.querySelectorAll(".modal").forEach((modal) => {
  modal.addEventListener("click", (e) => {
    if (e.target === modal) closeModal(modal.id);
  });
});

document.addEventListener("keydown", (e) => {
  const openDialog = document.querySelector(".modal:not(.hidden)");
  if (!openDialog) return;
  if (e.key === "Escape") {
    e.preventDefault();
    closeModal(openDialog.id);
    return;
  }
  if (e.key === "Tab") {
    const focusables = getFocusableInside(openDialog);
    if (!focusables.length) return;
    const first = focusables[0];
    const last = focusables[focusables.length - 1];
    if (e.shiftKey && document.activeElement === first) {
      e.preventDefault();
      last.focus();
    } else if (!e.shiftKey && document.activeElement === last) {
      e.preventDefault();
      first.focus();
    }
  }
});

loadAccount();
