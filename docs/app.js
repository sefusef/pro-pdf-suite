const API_BASE = "https://pro-pdf-suite.onrender.com";

pdfjsLib.GlobalWorkerOptions.workerSrc =
  "https://cdnjs.cloudflare.com/ajax/libs/pdf.js/3.11.174/pdf.worker.min.js";

let currentFile = null;
let pdfDoc = null;
let currentPage = 1;
let currentScale = window.innerWidth < 768 ? 1.0 : 1.35;
let currentViewport = null;
let activeTool = "add-text";
let selectedBlock = null;
let ocrCheckedPages = new Set();

const loader = document.getElementById("globalLoader");
const loaderText = document.getElementById("loaderText");

function showLoader(msg = "Processing on Python server (first wake-up may take ~45s)...") {
  loaderText.textContent = msg;
  loader.classList.remove("hidden");
}

function hideLoader() {
  loader.classList.add("hidden");
}

function triggerDownload(blob, filename) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  a.click();
  URL.revokeObjectURL(url);
}

function syncSharedFileUI() {
  const label = currentFile
    ? `Active file ready: ${currentFile.name} (no re-selection needed)`
    : "No PDF loaded yet (choose one below).";
  document.querySelectorAll(".shared-file-note").forEach((el) => {
    el.textContent = label;
  });
  document.getElementById("downloadCurrentBtn").disabled = !currentFile;
  document.getElementById("applySkewBtn").disabled = !currentFile;
}

function resolvePdfFile(inputEl) {
  if (inputEl && inputEl.files && inputEl.files[0]) {
    currentFile = inputEl.files[0];
    ocrCheckedPages.clear();
    selectedBlock = null;
    syncSharedFileUI();
    return currentFile;
  }
  return currentFile;
}

// Detect pages with no selectable text, only stray words, or sparse text over large images
async function detectUnselectablePages(doc) {
  const scannedPages = [];
  for (let p = 1; p <= doc.numPages; p++) {
    const page = await doc.getPage(p);
    const viewport = page.getViewport({ scale: 1.0 });
    const pageArea = Math.max(1.0, viewport.width * viewport.height);

    const content = await page.getTextContent();
    const raw = content.items.map((item) => item.str).join(" ").trim();
    const words = raw.split(/\s+/).filter((w) => /[a-zA-Z0-9\u0600-\u06FF]/.test(w));
    const alnum = raw.replace(/[^a-zA-Z0-9\u0600-\u06FF]/g, "").length;

    if (words.length <= 8 || alnum < 60) {
      scannedPages.push(p);
      continue;
    }

    const opList = await page.getOperatorList();
    let largeImageArea = 0;
    for (let i = 0; i < opList.fnArray.length; i++) {
      const fn = opList.fnArray[i];
      if (
        fn === pdfjsLib.OPS.paintImageXObject ||
        fn === pdfjsLib.OPS.paintInlineImageXObject ||
        fn === pdfjsLib.OPS.paintImageXObjectRepeat
      ) {
        const args = opList.argsArray[i];
        const w = typeof args[1] === "number" ? args[1] : 0;
        const h = typeof args[2] === "number" ? args[2] : 0;
        if (w > 0 && h > 0) {
          largeImageArea += w * h;
        }
      }
    }

    if (largeImageArea > pageArea * 0.25 && (words.length < 45 || alnum < 220)) {
      scannedPages.push(p);
    }
  }
  return scannedPages;
}

// Automatically prepare scanned/partially-selectable PDFs using Gemini 3.5 Flash-Lite (max 5 pages)
async function autoPrepareScannedPdfIfNeeded() {
  if (!pdfDoc || !currentFile) return;
  const scannedPages = await detectUnselectablePages(pdfDoc);
  const unchecked = scannedPages.filter((p) => !ocrCheckedPages.has(p));
  if (unchecked.length === 0) return;

  const targetCount = Math.min(5, unchecked.length);
  showLoader(`Scanned/partial text detected — running Gemini AI OCR on up to ${targetCount} page(s)...`);
  try {
    const fd = new FormData();
    fd.append("file", currentFile);
    const res = await fetch(`${API_BASE}/api/auto-ocr-pdf`, { method: "POST", body: fd });
    if (!res.ok) throw new Error();

    const skipped = parseInt(res.headers.get("X-OCR-Skipped") || "0", 10);
    const ocrPagesStr = res.headers.get("X-OCR-Pages") || "";
    const ocrBlob = await res.blob();

    ocrPagesStr
      .split(",")
      .map((s) => parseInt(s.trim(), 10))
      .filter((n) => !Number.isNaN(n))
      .forEach((n) => ocrCheckedPages.add(n));

    currentFile = new File([ocrBlob], currentFile.name, { type: "application/pdf" });
    const buf = await ocrBlob.arrayBuffer();
    pdfDoc = await pdfjsLib.getDocument({ data: buf }).promise;

    const skipNote = skipped > 0 ? ` (${skipped} extra scanned page(s) skipped due to 5-page limit)` : "";
    document.getElementById("statusBar").textContent =
      ocrPagesStr
        ? `Auto-OCR ready on page(s): ${ocrPagesStr}${skipNote}.`
        : "Document text layer ready.";
  } catch {
    document.getElementById("statusBar").textContent =
      "Loaded PDF (auto-OCR unavailable; check server GEMINI_API_KEY).";
  } finally {
    hideLoader();
  }
}

// Top Navigation Tabs
document.querySelectorAll(".tab").forEach((btn) => {
  btn.addEventListener("click", async () => {
    document.querySelectorAll(".tab, .panel").forEach((el) => el.classList.remove("active"));
    btn.classList.add("active");
    document.getElementById(`panel-${btn.dataset.mode}`).classList.add("active");
    syncSharedFileUI();

    if (btn.dataset.mode === "studio" && currentFile) {
      if (!pdfDoc) {
        await loadPdfBlob(currentFile, currentFile.name, true);
      } else {
        await renderPage(currentPage);
      }
    }
  });
});

// Studio Sub-tool Switcher
document.querySelectorAll(".pill").forEach((pill) => {
  pill.addEventListener("click", async () => {
    document.querySelectorAll(".pill, .tool-box").forEach((el) => el.classList.remove("active"));
    pill.classList.add("active");
    activeTool = pill.dataset.tool;
    document.getElementById(`tool-${activeTool}`).classList.add("active");

    document.getElementById("textOverlayLayer").innerHTML = "";
    selectedBlock = null;
    document.getElementById("applyEditTextBtn").disabled = true;

    if (activeTool === "edit-text" && currentFile) {
      await loadEditableTextBlocks();
    }
  });
});

// Render PDF Page on Canvas
async function renderPage(num) {
  if (!pdfDoc) return;
  const page = await pdfDoc.getPage(num);
  currentViewport = page.getViewport({ scale: currentScale });

  const canvas = document.getElementById("pdfCanvas");
  const ctx = canvas.getContext("2d");
  canvas.width = currentViewport.width;
  canvas.height = currentViewport.height;

  const skewAngle = activeTool === "skew" ? parseFloat(document.getElementById("skewSlider").value) : 0;
  canvas.style.transform = `rotate(${skewAngle}deg)`;

  await page.render({ canvasContext: ctx, viewport: currentViewport }).promise;

  document.getElementById("pageIndicator").textContent = `${num} / ${pdfDoc.numPages}`;
  document.getElementById("prevPage").disabled = num <= 1;
  document.getElementById("nextPage").disabled = num >= pdfDoc.numPages;
  syncSharedFileUI();

  if (activeTool === "edit-text") {
    await loadEditableTextBlocks();
  } else {
    document.getElementById("textOverlayLayer").innerHTML = "";
  }
}

async function loadPdfBlob(blob, filename = "edited.pdf", runAutoOcr = false) {
  currentFile = new File([blob], filename, { type: "application/pdf" });
  const buf = await blob.arrayBuffer();
  pdfDoc = await pdfjsLib.getDocument({ data: buf }).promise;
  if (currentPage > pdfDoc.numPages) currentPage = pdfDoc.numPages;

  if (runAutoOcr) {
    await autoPrepareScannedPdfIfNeeded();
  }
  await renderPage(currentPage);
}

// Open PDF in Studio
document.getElementById("studioFileInput").addEventListener("change", async (e) => {
  const file = e.target.files[0];
  if (!file) return;
  currentPage = 1;
  ocrCheckedPages.clear();
  selectedBlock = null;
  document.getElementById("statusBar").textContent = `Loaded: ${file.name}`;
  await loadPdfBlob(file, file.name, true);
});

document.getElementById("downloadCurrentBtn").addEventListener("click", () => {
  if (currentFile) triggerDownload(currentFile, currentFile.name);
});

// Pagination & Zoom
document.getElementById("prevPage").addEventListener("click", () => {
  if (currentPage > 1) renderPage(--currentPage);
});
document.getElementById("nextPage").addEventListener("click", () => {
  if (pdfDoc && currentPage < pdfDoc.numPages) renderPage(++currentPage);
});
document.getElementById("zoomInBtn").addEventListener("click", () => {
  if (pdfDoc) {
    currentScale = Math.min(2.5, currentScale + 0.2);
    renderPage(currentPage);
  }
});
document.getElementById("zoomOutBtn").addEventListener("click", () => {
  if (pdfDoc) {
    currentScale = Math.max(0.5, currentScale - 0.2);
    renderPage(currentPage);
  }
});

// TOOL A: Click Canvas to Add New Text
document.getElementById("pdfCanvas").addEventListener("click", async (e) => {
  if (!currentFile || !currentViewport || activeTool !== "add-text") return;

  const rect = e.target.getBoundingClientRect();
  const pdfX = (e.clientX - rect.left) / currentViewport.scale;
  const pdfY = (e.clientY - rect.top) / currentViewport.scale;

  const fd = new FormData();
  fd.append("file", currentFile);
  fd.append("page_num", currentPage - 1);
  fd.append("text", document.getElementById("addTextInput").value);
  fd.append("x", pdfX.toFixed(2));
  fd.append("y", pdfY.toFixed(2));
  fd.append("font_size", document.getElementById("addFontSize").value);
  fd.append("color_hex", document.getElementById("addFontColor").value);

  showLoader("Inserting text...");
  try {
    const res = await fetch(`${API_BASE}/api/add-text`, { method: "POST", body: fd });
    if (!res.ok) throw new Error();
    await loadPdfBlob(await res.blob(), "edited.pdf", false);
    document.getElementById("statusBar").textContent = "Text added! Tap Save PDF when done.";
  } catch {
    alert("Failed to add text. Check backend connection.");
  } finally {
    hideLoader();
  }
});

// TOOL B: Fetch & Highlight Existing or Auto-OCR'd Text Blocks for Editing
async function loadEditableTextBlocks() {
  if (!currentFile || !currentViewport) return;
  const overlay = document.getElementById("textOverlayLayer");
  overlay.innerHTML = "";
  selectedBlock = null;
  document.getElementById("applyEditTextBtn").disabled = true;

  const fd = new FormData();
  fd.append("file", currentFile);
  fd.append("page_num", currentPage - 1);

  showLoader("Detecting editable text blocks (running Gemini OCR if scanned)...");
  try {
    const res = await fetch(`${API_BASE}/api/get-text-blocks`, { method: "POST", body: fd });
    const data = await res.json();
    if (data.ocr_ran) {
      ocrCheckedPages.add(currentPage);
    }
    (data.blocks || []).forEach((blk) => {
      const [x0, y0, x1, y1] = blk.bbox;
      const box = document.createElement("div");
      box.className = "text-box-hit";
      box.style.left = `${x0 * currentViewport.scale}px`;
      box.style.top = `${y0 * currentViewport.scale}px`;
      box.style.width = `${Math.max(8, (x1 - x0) * currentViewport.scale)}px`;
      box.style.height = `${Math.max(8, (y1 - y0) * currentViewport.scale)}px`;

      box.addEventListener("click", (ev) => {
        ev.stopPropagation();
        document.querySelectorAll(".text-box-hit").forEach((b) => b.classList.remove("selected"));
        box.classList.add("selected");
        selectedBlock = blk;
        document.getElementById("editTextInput").value = blk.text;
        document.getElementById("editFontSize").value = blk.font_size;
        document.getElementById("applyEditTextBtn").disabled = false;
      });
      overlay.appendChild(box);
    });
    const sourceLabel = data.ocr_ran ? "via Gemini AI OCR" : "from PDF";
    document.getElementById("statusBar").textContent =
      `Found ${data.blocks.length} editable text blocks (${sourceLabel}).`;
  } catch {
    document.getElementById("statusBar").textContent = "Could not detect text blocks.";
  } finally {
    hideLoader();
  }
}

document.getElementById("applyEditTextBtn").addEventListener("click", async () => {
  if (!currentFile || !selectedBlock) return;
  const [x0, y0, x1, y1] = selectedBlock.bbox;
  const fd = new FormData();
  fd.append("file", currentFile);
  fd.append("page_num", currentPage - 1);
  fd.append("x0", x0);
  fd.append("y0", y0);
  fd.append("x1", x1);
  fd.append("y1", y1);
  fd.append("new_text", document.getElementById("editTextInput").value);
  fd.append("font_size", document.getElementById("editFontSize").value);
  fd.append("color_hex", document.getElementById("editFontColor").value);

  showLoader("Replacing text block...");
  try {
    const res = await fetch(`${API_BASE}/api/replace-text`, { method: "POST", body: fd });
    if (!res.ok) throw new Error();
    selectedBlock = null;
    document.getElementById("applyEditTextBtn").disabled = true;
    await loadPdfBlob(await res.blob(), "text_edited.pdf", false);
    document.getElementById("statusBar").textContent = "Text updated while preserving images & tables!";
  } catch {
    alert("Error replacing text.");
  } finally {
    hideLoader();
  }
});

// TOOL C: Skew & Rotate Live Preview + Backend Apply
const skewSlider = document.getElementById("skewSlider");
skewSlider.addEventListener("input", () => {
  document.getElementById("skewVal").textContent = `${parseFloat(skewSlider.value).toFixed(1)}°`;
  document.getElementById("pdfCanvas").style.transform = `rotate(${skewSlider.value}deg)`;
});
document.getElementById("resetSkewBtn").addEventListener("click", () => {
  skewSlider.value = 0;
  document.getElementById("skewVal").textContent = "0.0°";
  document.getElementById("pdfCanvas").style.transform = "rotate(0deg)";
});

document.getElementById("applySkewBtn").addEventListener("click", async () => {
  if (!currentFile) return;
  const fd = new FormData();
  fd.append("file", currentFile);
  fd.append("angle", skewSlider.value);
  fd.append("rotate_90", document.getElementById("rotate90Select").value);
  fd.append("page_range", document.getElementById("skewPagesInput").value);

  showLoader("Deskewing & rotating pages...");
  try {
    const res = await fetch(`${API_BASE}/api/skew`, { method: "POST", body: fd });
    if (!res.ok) throw new Error();
    skewSlider.value = 0;
    document.getElementById("skewVal").textContent = "0.0°";
    document.getElementById("rotate90Select").value = "0";
    ocrCheckedPages.clear();
    await loadPdfBlob(await res.blob(), "deskewed.pdf", true);
    document.getElementById("statusBar").textContent = "Pages deskewed/rotated!";
  } catch {
    alert("Skew operation failed.");
  } finally {
    hideLoader();
  }
});

// MERGE PDFS
document.getElementById("mergeFilesInput").addEventListener("change", (e) => {
  const list = document.getElementById("mergeFileList");
  list.innerHTML = Array.from(e.target.files).map((f, i) => `<li>${i + 1}. ${f.name}</li>`).join("");
});
document.getElementById("mergeBtn").addEventListener("click", async () => {
  const files = document.getElementById("mergeFilesInput").files;
  if (files.length < 2) return alert("Select at least 2 PDF files.");
  const fd = new FormData();
  for (const f of files) fd.append("files", f);
  showLoader("Merging PDFs...");
  try {
    const res = await fetch(`${API_BASE}/api/merge`, { method: "POST", body: fd });
    if (res.ok) triggerDownload(await res.blob(), "merged.pdf");
  } finally {
    hideLoader();
  }
});

// SPLIT PDF
document.getElementById("splitFileInput").addEventListener("change", () => syncSharedFileUI());
document.getElementById("splitModeSelect").addEventListener("change", (e) => {
  document.getElementById("splitRangeGroup").style.display = e.target.value === "range" ? "block" : "none";
});
document.getElementById("splitBtn").addEventListener("click", async () => {
  const file = resolvePdfFile(document.getElementById("splitFileInput"));
  if (!file) return alert("Open or select a PDF file first.");
  const mode = document.getElementById("splitModeSelect").value;
  const fd = new FormData();
  fd.append("file", file);
  fd.append("mode", mode);
  fd.append("ranges", document.getElementById("splitRangeInput").value);
  showLoader("Splitting PDF...");
  try {
    const res = await fetch(`${API_BASE}/api/split`, { method: "POST", body: fd });
    if (res.ok) triggerDownload(await res.blob(), mode === "all_zip" ? "split_pages.zip" : "extracted.pdf");
  } finally {
    hideLoader();
  }
});

// CONVERTERS
document.getElementById("pdfToDocxInput").addEventListener("change", () => syncSharedFileUI());
document.getElementById("pdfToDocxBtn").addEventListener("click", async () => {
  const file = resolvePdfFile(document.getElementById("pdfToDocxInput"));
  if (!file) return alert("Open or select a PDF file first.");
  const fd = new FormData();
  fd.append("file", file);
  showLoader("Converting PDF to Word (.docx) with auto-OCR & table/image preservation...");
  try {
    const res = await fetch(`${API_BASE}/api/convert/pdf-to-docx`, { method: "POST", body: fd });
    if (res.ok) triggerDownload(await res.blob(), "converted.docx");
  } finally {
    hideLoader();
  }
});

document.getElementById("docxToPdfBtn").addEventListener("click", async () => {
  const file = document.getElementById("docxToPdfInput").files[0];
  if (!file) return alert("Select a Word (.docx) file.");
  const fd = new FormData();
  fd.append("file", file);
  showLoader("Converting Word (.docx) to PDF...");
  try {
    const res = await fetch(`${API_BASE}/api/convert/docx-to-pdf`, { method: "POST", body: fd });
    if (res.ok) triggerDownload(await res.blob(), "converted.pdf");
  } finally {
    hideLoader();
  }
});

document.getElementById("pdfToImgInput").addEventListener("change", () => syncSharedFileUI());
document.getElementById("pdfToImgBtn").addEventListener("click", async () => {
  const file = resolvePdfFile(document.getElementById("pdfToImgInput"));
  if (!file) return alert("Open or select a PDF file first.");
  const fd = new FormData();
  fd.append("file", file);
  fd.append("dpi", document.getElementById("imgDpiSelect").value);
  fd.append("fmt", document.getElementById("imgFmtSelect").value);
  showLoader("Rendering PDF pages to images...");
  try {
    const res = await fetch(`${API_BASE}/api/convert/pdf-to-images`, { method: "POST", body: fd });
    if (res.ok) triggerDownload(await res.blob(), "pages_images.zip");
  } finally {
    hideLoader();
  }
});

document.getElementById("imgToPdfBtn").addEventListener("click", async () => {
  const files = document.getElementById("imgToPdfInput").files;
  if (!files.length) return alert("Select one or more images.");
  const fd = new FormData();
  for (const f of files) fd.append("files", f);
  showLoader("Combining images into PDF...");
  try {
    const res = await fetch(`${API_BASE}/api/convert/images-to-pdf`, { method: "POST", body: fd });
    if (res.ok) triggerDownload(await res.blob(), "images_combined.pdf");
  } finally {
    hideLoader();
  }
});
