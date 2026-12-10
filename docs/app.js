// Replace with your deployed Render / Railway / Fly.io backend URL
const API_BASE = "https://your-pdf-backend.onrender.com";

pdfjsLib.GlobalWorkerOptions.workerSrc =
  "https://cdnjs.cloudflare.com/ajax/libs/pdf.js/3.11.174/pdf.worker.min.js";

let currentFile = null;
let pdfDoc = null;
let currentPage = 1;
let currentViewport = null;

// Tab Switching
document.querySelectorAll(".tab").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".tab, .panel").forEach((el) => el.classList.remove("active"));
    btn.classList.add("active");
    document.getElementById(`panel-${btn.dataset.mode}`).classList.add("active");
  });
});

// Render PDF Page onto Canvas
async function renderPage(num) {
  const page = await pdfDoc.getPage(num);
  const scale = 1.4;
  currentViewport = page.getViewport({ scale });

  const canvas = document.getElementById("pdfCanvas");
  const ctx = canvas.getContext("2d");
  canvas.width = currentViewport.width;
  canvas.height = currentViewport.height;

  await page.render({ canvasContext: ctx, viewport: currentViewport }).promise;
  document.getElementById("pageIndicator").textContent = `Page ${num} / ${pdfDoc.numPages}`;
  document.getElementById("prevPage").disabled = num <= 1;
  document.getElementById("nextPage").disabled = num >= pdfDoc.numPages;
}

// Load PDF File
document.getElementById("editFileInput").addEventListener("change", async (e) => {
  const file = e.target.files[0];
  if (!file) return;
  currentFile = file;
  const arrayBuffer = await file.arrayBuffer();
  pdfDoc = await pdfjsLib.getDocument({ data: arrayBuffer }).promise;
  currentPage = 1;
  await renderPage(currentPage);
});

document.getElementById("prevPage").addEventListener("click", () => {
  if (currentPage > 1) renderPage(--currentPage);
});
document.getElementById("nextPage").addEventListener("click", () => {
  if (pdfDoc && currentPage < pdfDoc.numPages) renderPage(++currentPage);
});

// Click Canvas -> Convert Pixel Coords to PDF Points -> Send to Python API
document.getElementById("pdfCanvas").addEventListener("click", async (e) => {
  if (!currentFile || !currentViewport) return;

  const rect = e.target.getBoundingClientRect();
  const canvasX = e.clientX - rect.left;
  const canvasY = e.clientY - rect.top;

  // Convert screen pixels back to 72-DPI PDF points
  const pdfX = canvasX / currentViewport.scale;
  const pdfY = canvasY / currentViewport.scale;

  const status = document.getElementById("statusMsg");
  status.textContent = "Applying edit on Python backend...";

  const formData = new FormData();
  formData.append("file", currentFile);
  formData.append("page_num", currentPage - 1);
  formData.append("text", document.getElementById("stampText").value);
  formData.append("x", pdfX.toFixed(2));
  formData.append("y", pdfY.toFixed(2));
  formData.append("font_size", document.getElementById("fontSize").value);
  formData.append("color_hex", document.getElementById("fontColor").value);

  const res = await fetch(`${API_BASE}/api/edit-text`, { method: "POST", body: formData });
  if (!res.ok) {
    status.textContent = "Error processing PDF.";
    return;
  }

  const updatedBlob = await res.blob();
  currentFile = new File([updatedBlob], "edited.pdf", { type: "application/pdf" });

  // Refresh canvas preview and trigger download
  const buf = await updatedBlob.arrayBuffer();
  pdfDoc = await pdfjsLib.getDocument({ data: buf }).promise;
  await renderPage(currentPage);
  triggerDownload(updatedBlob, "edited.pdf");
  status.textContent = "Edit applied and downloaded!";
});

// Merge PDFs
document.getElementById("mergeBtn").addEventListener("click", async () => {
  const files = document.getElementById("mergeFilesInput").files;
  if (files.length < 2) return alert("Select at least 2 PDF files.");

  const formData = new FormData();
  for (const f of files) formData.append("files", f);

  const res = await fetch(`${API_BASE}/api/merge`, { method: "POST", body: formData });
  if (res.ok) triggerDownload(await res.blob(), "merged.pdf");
});

// Convert PDF to PNG ZIP
document.getElementById("convertBtn").addEventListener("click", async () => {
  const file = document.getElementById("convertFileInput").files[0];
  if (!file) return alert("Select a PDF file.");

  const formData = new FormData();
  formData.append("file", file);
  formData.append("dpi", document.getElementById("dpiSelect").value);

  const res = await fetch(`${API_BASE}/api/convert/to-images`, { method: "POST", body: formData });
  if (res.ok) triggerDownload(await res.blob(), "pages_png.zip");
});

function triggerDownload(blob, filename) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  a.click();
  URL.revokeObjectURL(url);
}
