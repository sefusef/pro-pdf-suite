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
let pendingAddCoords = null; // { x, y } when guided to Add Text from OCR

// Caches & request controllers to avoid redundant work and race conditions
let fileSignature = "";
const textBlocksCache = new Map(); // key: `${fileSignature}:${pageNum}`
const ocrCache = new Map();        // key: `${fileSignature}:${pageNum}:${lang}`
let activeOverlayController = null;
let activeRenderTask = null;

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
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function getFileSignature(file) {
  return file ? `${file.name}:${file.size}:${file.lastModified}` : "";
}

function setActiveFile(file) {
  const nextSig = getFileSignature(file);
  if (nextSig !== fileSignature) {
    fileSignature = nextSig;
    textBlocksCache.clear();
    ocrCache.clear();
  }
  currentFile = file;
  syncSharedFileUI();
}

function syncSharedFileUI() {
  const label = currentFile
    ? `Active file ready: ${currentFile.name} (no re-selection needed)`
    : "No PDF loaded yet (choose one below).";
  document.querySelectorAll(".shared-file-note").forEach((el) => {
    el.textContent = label;
  });
  document.getElementById("runOcrBtn").disabled = !currentFile;
  document.getElementById("downloadCurrentBtn").disabled = !currentFile;
  document.getElementById("applySkewBtn").disabled = !currentFile;
}

function resolvePdfFile(inputEl) {
  if (inputEl && inputEl.files && inputEl.files[0]) {
    setActiveFile(inputEl.files[0]);
    return currentFile;
  }
  return currentFile;
}

function revealToolBox(toolName) {
  document.querySelectorAll(".pill, .tool-box").forEach((el) => el.classList.remove("active"));
  const targetPill = document.querySelector(`.pill[data-tool="${toolName}"]`);
  const targetBox = document.getElementById(`tool-${toolName}`);
  if (targetPill) targetPill.classList.add("active");
  if (targetBox) targetBox.classList.add("active");
}

function guideToAddText(pdfX, pdfY, preserveOverlay = false) {
  pendingAddCoords = { x: pdfX, y: pdfY };
  selectedBlock = null;
  document.getElementById("applyEditTextBtn").disabled = true;
  if (!preserveOverlay) {
    document.getElementById("textOverlayLayer").innerHTML = "";
  }
  revealToolBox("add-text");
  const addInput = document.getElementById("addTextInput");
  addInput.focus();
  document.getElementById("statusBar").textContent =
    `Add Text ready at (${pdfX.toFixed(1)}, ${pdfY.toFixed(1)}) — enter text and click the page to place it.`;
}

function selectBlockForInlineEdit(blk, preserveOverlay = false) {
  selectedBlock = blk;
  pendingAddCoords = null;
  document.getElementById("editTextInput").value = blk.text;
  document.getElementById("editFontSize").value = blk.font_size || 12;
  document.getElementById("applyEditTextBtn").disabled = false;
  if (!preserveOverlay) {
    document.getElementById("textOverlayLayer").innerHTML = "";
  }
  revealToolBox("edit-text");
  document.getElementById("editTextInput").focus();
  document.getElementById("statusBar").textContent =
    `Editing "${blk.text}" — update text and tap "Apply Text Change".`;
}

// Wake up backend in background as soon as the app loads
fetch(`${API_BASE}/health`, { method: "GET", cache: "no-store" }).catch(() => {});

// Top Navigation Tabs (keeps currentFile across all tabs)
document.querySelectorAll(".tab").forEach((btn) => {
  btn.addEventListener("click", async () => {
    document.querySelectorAll(".tab, .panel").forEach((el) => el.classList.remove("active"));
    btn.classList.add("active");
    document.getElementById(`panel-${btn.dataset.mode}`).classList.add("active");
    syncSharedFileUI();

    if (btn.dataset.mode === "studio" && currentFile) {
      if (!pdfDoc) {
        await loadPdfBlob(currentFile, currentFile.name);
      } else {
        await renderPage(currentPage);
      }
    }
  });
});

// Studio Sub-tool Switcher
document.querySelectorAll(".pill").forEach((pill) => {
  pill.addEventListener("click", async () => {
    const nextTool = pill.dataset.tool;
    const leavingOcrWithBoxes =
      activeTool === "ocr" &&
      nextTool !== "ocr" &&
      document.getElementById("textOverlayLayer").childElementCount > 0;

    document.querySelectorAll(".pill, .tool-box").forEach((el) => el.classList.remove("active"));
    pill.classList.add("active");
    activeTool = nextTool;
    document.getElementById(`tool-${activeTool}`).classList.add("active");

    if (activeTool !== "add-text") {
      pendingAddCoords = null;
    }

    if (activeTool === "edit-text" && currentFile) {
      if (selectedBlock && leavingOcrWithBoxes) {
        document.getElementById("applyEditTextBtn").disabled = false;
      } else {
        document.getElementById("textOverlayLayer").innerHTML = "";
        selectedBlock = null;
        document.getElementById("applyEditTextBtn").disabled = true;
        await loadEditableTextBlocks();
      }
    } else if (!leavingOcrWithBoxes) {
      document.getElementById("textOverlayLayer").innerHTML = "";
      selectedBlock = null;
      document.getElementById("applyEditTextBtn").disabled = true;
    }
  });
});

function renderOverlayBoxes(blocks, { statusPrefix }) {
  const overlay = document.getElementById("textOverlayLayer");
  const fragment = document.createDocumentFragment();
  const scale = currentViewport.scale;

  blocks.forEach((blk) => {
    const [x0, y0, x1, y1] = blk.bbox;
    const box = document.createElement("div");
    box.className = "text-box-hit";
    if (blk.text && statusPrefix === "ocr") {
      box.title = blk.text;
    }
    box.style.left = `${x0 * scale}px`;
    box.style.top = `${y0 * scale}px`;
    box.style.width = `${Math.max(8, (x1 - x0) * scale)}px`;
    box.style.height = `${Math.max(8, (y1 - y0) * scale)}px`;

    box.addEventListener("click", (ev) => {
      ev.stopPropagation();
      overlay.querySelectorAll(".text-box-hit.selected").forEach((b) => b.classList.remove("selected"));
      box.classList.add("selected");

      if (statusPrefix === "ocr") {
        const wantEdit = window.confirm(
          `OCR text: "${blk.text}"\n\nOK = Edit this text block\nCancel = Add new text here`
        );
        if (wantEdit) {
          selectBlockForInlineEdit(blk, true);
        } else {
          const rect = document.getElementById("pdfCanvas").getBoundingClientRect();
          const clickX = ev.clientX ? (ev.clientX - rect.left) / scale : x0;
          const clickY = ev.clientY ? (ev.clientY - rect.top) / scale : y1;
          guideToAddText(clickX, clickY, true);
        }
        return;
      }

      selectedBlock = blk;
      document.getElementById("editTextInput").value = blk.text;
      document.getElementById("editFontSize").value = blk.font_size || 12;
      document.getElementById("applyEditTextBtn").disabled = false;
    });

    fragment.appendChild(box);
  });

  overlay.innerHTML = "";
  overlay.appendChild(fragment);
}

// Clicking empty space on the OCR overlay guides directly to Add Text on the same instance
document.getElementById("textOverlayLayer").addEventListener("click", (e) => {
  if (!currentFile || !currentViewport || activeTool !== "ocr") return;
  if (e.target.closest(".text-box-hit")) return;

  const rect = document.getElementById("pdfCanvas").getBoundingClientRect();
  const pdfX = (e.clientX - rect.left) / currentViewport.scale;
  const pdfY = (e.clientY - rect.top) / currentViewport.scale;
  guideToAddText(pdfX, pdfY, true);
});

// Render PDF Page on Canvas
async function renderPage(num) {
  if (!pdfDoc) return;

  if (activeRenderTask) {
    try {
      activeRenderTask.cancel();
    } catch {}
  }

  const page = await pdfDoc.getPage(num);
  currentViewport = page.getViewport({ scale: currentScale });

  const canvas = document.getElementById("pdfCanvas");
  const ctx = canvas.getContext("2d");
  canvas.width = Math.floor(currentViewport.width);
  canvas.height = Math.floor(currentViewport.height);

  const skewAngle = activeTool === "skew" ? parseFloat(document.getElementById("skewSlider").value) : 0;
  canvas.style.transform = `rotate(${skewAngle}deg)`;

  activeRenderTask = page.render({ canvasContext: ctx, viewport: currentViewport });
  try {
    await activeRenderTask.promise;
  } catch (err) {
    if (err && err.name === "RenderingCancelledException") return;
    throw err;
  } finally {
    activeRenderTask = null;
  }

  document.getElementById("pageIndicator").textContent = `${num} / ${pdfDoc.numPages}`;
  document.getElementById("prevPage").disabled = num <= 1;
  document.getElementById("nextPage").disabled = num >= pdfDoc.numPages;
  syncSharedFileUI();

  if (activeTool === "edit-text") {
    await loadEditableTextBlocks();
  } else if (activeTool !== "ocr") {
    document.getElementById("textOverlayLayer").innerHTML = "";
  }
}

async function loadPdfBlob(blob, filename = "edited.pdf") {
  const nextFile =
    blob instanceof File && blob.name === filename
      ? blob
      : new File([blob], filename, { type: "application/pdf" });
  setActiveFile(nextFile);

  // Copy bytes so pdf.js worker transfer cannot detach or mutate the original buffer
  const rawBuf = await nextFile.arrayBuffer();
  const workerData = new Uint8Array(rawBuf.slice(0));

  if (pdfDoc) {
    try {
      await pdfDoc.destroy();
    } catch {}
  }

  pdfDoc = await pdfjsLib.getDocument({ data: workerData }).promise;
  if (currentPage > pdfDoc.numPages) currentPage = pdfDoc.numPages;
  await renderPage(currentPage);
}

async function insertTextAtCoords(pdfX, pdfY) {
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
    if (!res.ok) {
      const errText = await res.text().catch(() => "");
      throw new Error(`Server returned HTTP ${res.status}${errText ? `: ${errText}` : ""}`);
    }
    const blob = await res.blob();
    pendingAddCoords = null;
    try {
      await loadPdfBlob(blob, "edited.pdf");
    } catch (renderErr) {
      throw new Error(`PDF reload failed after server 200 OK: ${renderErr?.message || renderErr}`);
    }
    document.getElementById("statusBar").textContent = "Text added! Tap Save PDF when done.";
  } catch (err) {
    alert(err?.message || "Failed to add text. Check backend connection.");
  } finally {
    hideLoader();
  }
}

// Open PDF in Studio
document.getElementById("studioFileInput").addEventListener("change", async (e) => {
  const file = e.target.files[0];
  if (!file) return;
  currentPage = 1;
  pendingAddCoords = null;
  await loadPdfBlob(file, file.name);
  document.getElementById("statusBar").textContent = `Loaded: ${file.name}`;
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
    currentScale = Math.min(2.5, Number((currentScale + 0.2).toFixed(2)));
    renderPage(currentPage);
  }
});
document.getElementById("zoomOutBtn").addEventListener("click", () => {
  if (pdfDoc) {
    currentScale = Math.max(0.5, Number((currentScale - 0.2).toFixed(2)));
    renderPage(currentPage);
  }
});

// TOOL A: Click Canvas to Add New Text
document.getElementById("pdfCanvas").addEventListener("click", async (e) => {
  if (!currentFile || !currentViewport) return;

  const rect = e.target.getBoundingClientRect();
  const pdfX = pendingAddCoords ? pendingAddCoords.x : (e.clientX - rect.left) / currentViewport.scale;
  const pdfY = pendingAddCoords ? pendingAddCoords.y : (e.clientY - rect.top) / currentViewport.scale;

  if (activeTool !== "add-text" && !pendingAddCoords) return;
  await insertTextAtCoords(pdfX, pdfY);
});

// TOOL B: Fetch & Highlight Existing Text Blocks for Editing
async function loadEditableTextBlocks() {
  if (!currentFile || !currentViewport) return;
  const overlay = document.getElementById("textOverlayLayer");
  const cacheKey = `${fileSignature}:${currentPage - 1}`;

  if (textBlocksCache.has(cacheKey)) {
    const cachedBlocks = textBlocksCache.get(cacheKey);
    renderOverlayBoxes(cachedBlocks, { statusPrefix: "blocks" });
    document.getElementById("statusBar").textContent =
      `Found ${cachedBlocks.length} selectable text blocks (if 0, try OCR Scan).`;
    return;
  }

  if (activeOverlayController) activeOverlayController.abort();
  const controller = new AbortController();
  activeOverlayController = controller;

  overlay.innerHTML = "";
  const fd = new FormData();
  fd.append("file", currentFile);
  fd.append("page_num", currentPage - 1);

  showLoader("Detecting editable text blocks...");
  try {
    const res = await fetch(`${API_BASE}/api/get-text-blocks`, {
      method: "POST",
      body: fd,
      signal: controller.signal,
    });
    if (!res.ok) throw new Error();
    const data = await res.json();
    const blocks = data.blocks || [];
    textBlocksCache.set(cacheKey, blocks);

    renderOverlayBoxes(blocks, { statusPrefix: "blocks" });
    document.getElementById("statusBar").textContent =
      `Found ${blocks.length} selectable text blocks (if 0, try OCR Scan).`;
  } catch (err) {
    if (err && err.name === "AbortError") return;
    document.getElementById("statusBar").textContent = "Could not detect text blocks.";
  } finally {
    if (activeOverlayController === controller) activeOverlayController = null;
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
    if (!res.ok) {
      const errText = await res.text().catch(() => "");
      throw new Error(`Server returned HTTP ${res.status}${errText ? `: ${errText}` : ""}`);
    }
    const blob = await res.blob();
    selectedBlock = null;
    document.getElementById("applyEditTextBtn").disabled = true;
    try {
      await loadPdfBlob(blob, "text_edited.pdf");
    } catch (renderErr) {
      throw new Error(`PDF reload failed after server 200 OK: ${renderErr?.message || renderErr}`);
    }
    document.getElementById("statusBar").textContent = "Text updated!";
  } catch (err) {
    alert(err?.message || "Error replacing text.");
  } finally {
    hideLoader();
  }
});

// TOOL C: OCR Scan for Non-Selectable / Scanned PDFs
document.getElementById("runOcrBtn").addEventListener("click", async () => {
  if (!currentFile || !currentViewport) return alert("Open a PDF first.");
  const lang = document.getElementById("ocrLangSelect").value;
  const cacheKey = `${fileSignature}:${currentPage - 1}:${lang}`;
  selectedBlock = null;
  pendingAddCoords = null;
  document.getElementById("applyEditTextBtn").disabled = true;

  if (ocrCache.has(cacheKey)) {
    const cached = ocrCache.get(cacheKey);
    document.getElementById("ocrResultText").value = cached.text || "(No text detected)";
    renderOverlayBoxes(cached.blocks || [], { statusPrefix: "ocr" });
    document.getElementById("statusBar").textContent =
      `OCR complete (${(cached.blocks || []).length} words found). Click text to Edit/Add, or empty space to Add.`;
    return;
  }

  if (activeOverlayController) activeOverlayController.abort();
  const controller = new AbortController();
  activeOverlayController = controller;

  document.getElementById("textOverlayLayer").innerHTML = "";

  const fd = new FormData();
  fd.append("file", currentFile);
  fd.append("page_num", currentPage - 1);
  fd.append("lang", lang);

  showLoader("Running Tesseract OCR on scanned page...");
  try {
    const res = await fetch(`${API_BASE}/api/ocr-page`, {
      method: "POST",
      body: fd,
      signal: controller.signal,
    });
    if (!res.ok) {
      const errText = await res.text().catch(() => "");
      throw new Error(errText || `HTTP ${res.status}`);
    }
    const data = await res.json();
    const blocks = data.blocks || [];
    ocrCache.set(cacheKey, { text: data.text, blocks });

    document.getElementById("ocrResultText").value = data.text || "(No text detected)";
    renderOverlayBoxes(blocks, { statusPrefix: "ocr" });
    document.getElementById("statusBar").textContent =
      `OCR complete (${blocks.length} words found). Click text to Edit/Add, or empty space to Add.`;
  } catch (err) {
    if (err && err.name === "AbortError") return;
    alert(`OCR request failed: ${err?.message || "check backend logs."}`);
  } finally {
    if (activeOverlayController === controller) activeOverlayController = null;
    hideLoader();
  }
});

// TOOL D: Skew & Rotate Live Preview + Backend Apply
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
    if (!res.ok) {
      const errText = await res.text().catch(() => "");
      throw new Error(`Server returned HTTP ${res.status}${errText ? `: ${errText}` : ""}`);
    }
    const blob = await res.blob();
    skewSlider.value = 0;
    document.getElementById("skewVal").textContent = "0.0°";
    document.getElementById("rotate90Select").value = "0";
    try {
      await loadPdfBlob(blob, "deskewed.pdf");
    } catch (renderErr) {
      throw new Error(`PDF reload failed after server 200 OK: ${renderErr?.message || renderErr}`);
    }
    document.getElementById("statusBar").textContent = "Pages deskewed/rotated!";
  } catch (err) {
    alert(err?.message || "Skew operation failed.");
  } finally {
    hideLoader();
  }
});

// MERGE PDFS
document.getElementById("mergeFilesInput").addEventListener("change", (e) => {
  const list = document.getElementById("mergeFileList");
  const fragment = document.createDocumentFragment();
  Array.from(e.target.files).forEach((f, i) => {
    const li = document.createElement("li");
    li.textContent = `${i + 1}. ${f.name}`;
    fragment.appendChild(li);
  });
  list.innerHTML = "";
  list.appendChild(fragment);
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

// SPLIT PDF (uses newly chosen file or active currentFile)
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
  showLoader("Converting PDF to Word (.docx)...");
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
