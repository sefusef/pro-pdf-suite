import base64
import csv
from html.parser import HTMLParser
import io
import json
import os
import re
import subprocess
import tempfile
from typing import List
from urllib import error, request
import zipfile

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response, StreamingResponse
import openpyxl
from pdf2docx import Converter
from PIL import Image
import pymupdf

app = FastAPI(title="ProPDF Studio & Welearn AI Engine", version="4.1.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

MAX_FILE_SIZE = 40 * 1024 * 1024  # 40 MB
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
DEFAULT_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()
RESEND_API_KEY = os.environ.get("RESEND_API_KEY", "").strip()
RESEND_FROM_EMAIL = os.environ.get("RESEND_FROM_EMAIL", "onboarding@resend.dev").strip()


def send_email_resend(
    to_email: str,
    subject: str,
    html_body: str,
    attachment_bytes: bytes = None,
    filename: str = None,
):
    if not RESEND_API_KEY:
        raise RuntimeError("RESEND_API_KEY is not configured in Render environment variables.")

    payload = {
        "from": RESEND_FROM_EMAIL,
        "to": [to_email],
        "subject": subject,
        "html": html_body,
    }

    if attachment_bytes and filename:
        payload["attachments"] = [
            {
                "filename": filename,
                "content": base64.b64encode(attachment_bytes).decode("ascii"),
            }
        ]

    req = request.Request(
        "https://api.resend.com/emails",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {RESEND_API_KEY}",
            "Content-Type": "application/json",
            "User-Agent": "pro-pdf-suite/4.1",
        },
        method="POST",
    )

    try:
        with request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except error.HTTPError as http_err:
        err_body = http_err.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Resend API error ({http_err.code}): {err_body}")


@app.post("/api/send-email")
async def send_email_endpoint(req: Request):
    body = await req.json()
    to_email = (body.get("to") or "").strip()
    subject = (body.get("subject") or "Shule Assistant Document").strip()
    html_body = body.get("html") or "<p>Your document is attached.</p>"
    filename = (body.get("filename") or "").strip() or None
    base64_file = body.get("base64")

    if not to_email:
        raise HTTPException(status_code=400, detail="Missing recipient email.")

    attachment_bytes = None
    if base64_file:
        clean_b64 = base64_file.split(",", 1)[1] if "," in base64_file else base64_file
        attachment_bytes = base64.b64decode(clean_b64)

    try:
        result = send_email_resend(
            to_email=to_email,
            subject=subject,
            html_body=html_body,
            attachment_bytes=attachment_bytes,
            filename=filename,
        )
        return {"status": "sent", "provider_response": result}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


async def read_bytes(file: UploadFile) -> bytes:
    data = await file.read()
    if len(data) > MAX_FILE_SIZE:
        raise HTTPException(status_code=413, detail="File exceeds 40MB limit.")
    return data


def hex_to_rgb(hex_str: str):
    h = hex_str.lstrip("#")
    if len(h) != 6:
        return (0.0, 0.0, 0.0)
    return tuple(int(h[i : i + 2], 16) / 255.0 for i in (0, 2, 4))


def parse_page_ranges(range_str: str, total_pages: int) -> List[int]:
    pages = set()
    for part in range_str.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            start_s, end_s = part.split("-", 1)
            start = max(1, int(start_s))
            end = min(total_pages, int(end_s))
            for p in range(start, end + 1):
                pages.add(p - 1)
        else:
            p = int(part)
            if 1 <= p <= total_pages:
                pages.add(p - 1)
    return sorted(pages)


class TableExtractor(HTMLParser):
    """Extracts rows/cells from HTML <table> elements as a fallback for Excel conversion."""

    def __init__(self):
        super().__init__()
        self.rows = []
        self._row = None
        self._cell = None
        self._in_cell = False

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        if t == "tr":
            self._row = []
        elif t in ("td", "th") and self._row is not None:
            self._in_cell = True
            self._cell = []

    def handle_data(self, data):
        if self._in_cell and self._cell is not None:
            self._cell.append(data)

    def handle_endtag(self, tag):
        t = tag.lower()
        if t in ("td", "th") and self._in_cell:
            self._row.append("".join(self._cell).strip())
            self._in_cell = False
            self._cell = None
        elif t == "tr" and self._row is not None:
            if any(c != "" for c in self._row):
                self.rows.append(self._row)
            self._row = None


def call_gemini_server(
    contents,
    system_instruction="",
    response_schema=None,
    response_mime_type=None,
    model=None,
):
    if not GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY is not configured in server environment variables.")

    model_name = (model or DEFAULT_MODEL).strip()
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{model_name}:generateContent?key={GEMINI_API_KEY}"
    )

    payload = {"contents": contents}
    if system_instruction:
        payload["systemInstruction"] = {"parts": [{"text": system_instruction}]}

    if response_schema or response_mime_type:
        gen_cfg = {"temperature": 0.1}
        if response_mime_type:
            gen_cfg["responseMimeType"] = response_mime_type
        if response_schema:
            gen_cfg["responseSchema"] = response_schema
        payload["generationConfig"] = gen_cfg

    req = request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    try:
        with request.urlopen(req, timeout=120) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except error.HTTPError as http_err:
        err_body = http_err.read().decode("utf-8", errors="replace")
        try:
            err_json = json.loads(err_body)
            msg = err_json.get("error", {}).get("message") or err_body
        except Exception:
            msg = err_body or str(http_err)
        raise RuntimeError(f"Gemini API error ({http_err.code}): {msg}")
    except Exception as exc:
        raise RuntimeError(f"Failed to reach Gemini API: {exc}")

    candidates = data.get("candidates") or []
    parts = (candidates[0].get("content") or {}).get("parts") or [] if candidates else []
    return "".join(p.get("text", "") for p in parts if isinstance(p, dict))


def wrap_html_for_word(html_body: str, title: str = "Academic Document") -> str:
    cleaned = re.sub(
        r"^\s*```(?:html)?\s*|\s*```\s*$", "", html_body.strip(), flags=re.IGNORECASE
    )
    return f"""<!DOCTYPE html>
<html xmlns:v="urn:schemas-microsoft-com:vml"
      xmlns:o="urn:schemas-microsoft-com:office:office"
      xmlns:w="urn:schemas-microsoft-com:office:word"
      xmlns="http://www.w3.org/TR/REC-html40">
<head>
  <meta charset="utf-8">
  <title>{title}</title>
  <style>
    @page {{ size: A4; margin: 15mm; }}
    body {{ font-family: 'DejaVu Sans', 'Calibri', 'Times New Roman', serif; line-height: 1.6; color: #111; }}
    .exam-header {{ text-align: center; border-bottom: 2px solid #000; margin-bottom: 20px; padding-bottom: 10px; font-weight: bold; }}
    .section-head {{ font-weight: bold; text-decoration: underline; margin-top: 25px; display: block; text-transform: uppercase; }}
    table {{ width: 100%; border-collapse: collapse; margin: 15px 0; border: 1px solid #000; }}
    th, td {{ border: 1px solid #000; padding: 8px; vertical-align: top; }}
    img, svg {{ display: block; margin: 10px auto; max-width: 100%; height: auto; }}
  </style>
</head>
<body>
  <div class="container">{cleaned}</div>
</body>
</html>"""
def html_to_docx_bytes(html_doc: str) -> bytes:
    with tempfile.TemporaryDirectory() as tmpdir:
        html_path = os.path.join(tmpdir, "doc.html")
        with open(html_path, "w", encoding="utf-8") as f:
            f.write(html_doc)

        profile_dir = os.path.join(tmpdir, "lo_profile")
        env = os.environ.copy()
        env["HOME"] = tmpdir
        env["TMPDIR"] = tmpdir

        proc = subprocess.run(
            [
                "libreoffice",
                "--headless",
                "--norestore",
                "--nofirststartwizard",
                f"-env:UserInstallation=file://{profile_dir}",
                "--infilter=HTML",
                "--convert-to",
                "docx:MS Word 2007 XML",
                "--outdir",
                tmpdir,
                html_path,
            ],
            capture_output=True,
            text=True,
            env=env,
            timeout=90,
        )
        docx_path = os.path.join(tmpdir, "doc.docx")
        if proc.returncode != 0 or not os.path.exists(docx_path):
            detail = (proc.stderr or proc.stdout or "LibreOffice produced no .docx output").strip()
            raise RuntimeError(f"LibreOffice DOCX conversion failed: {detail}")

        with open(docx_path, "rb") as f:
            return f.read()



def build_xlsx_bytes(raw_text: str = "", html_text: str = "", sheet_name: str = "Sheet1") -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = (sheet_name or "Sheet1")[:31]

    rows = []
    text_source = (raw_text or "").strip()

    if text_source:
        cleaned = re.sub(
            r"^\s*```(?:tsv|csv|text)?\s*|\s*```\s*$", "", text_source, flags=re.IGNORECASE
        )
        lines = [ln for ln in cleaned.splitlines() if ln.strip()]
        if lines:
            delimiter = "\t" if any("\t" in ln for ln in lines) else ","
            rows = [r for r in csv.reader(lines, delimiter=delimiter) if any(c.strip() for c in r)]

    if not rows and html_text:
        parser = TableExtractor()
        parser.feed(html_text)
        rows = parser.rows

    if not rows and text_source:
        rows = [[ln] for ln in text_source.splitlines()]

    for r_idx, row in enumerate(rows, start=1):
        for c_idx, val in enumerate(row, start=1):
            cell_str = val.strip()
            if re.fullmatch(r"-?\d+", cell_str):
                typed = int(cell_str)
            else:
                try:
                    typed = float(cell_str)
                except ValueError:
                    typed = cell_str
            ws.cell(row=r_idx, column=c_idx, value=typed)

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf.getvalue()


@app.get("/health")
def health():
    return {"status": "ok", "ocr": False, "ai_configured": bool(GEMINI_API_KEY)}


# --- SERVER-SIDE AI & DOCUMENT CONVERSION ENDPOINTS ---
@app.post("/ai.py")
@app.post("/api/ai")
async def ai_endpoint(req: Request):
    try:
        body = await req.json()
        contents = body.get("contents")
        if not contents:
            raise HTTPException(status_code=400, detail="Missing 'contents' in request payload.")

        text = call_gemini_server(
            contents=contents,
            system_instruction=body.get("systemInstruction", ""),
            response_schema=body.get("responseSchema"),
            response_mime_type=body.get("responseMimeType"),
            model=body.get("model"),
        )
        return {"text": text}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/ai.py/convert/word")
@app.post("/api/convert/word")
async def convert_word_endpoint(req: Request):
    try:
        body = await req.json()
        html_content = body.get("html", "")
        use_docx = bool(body.get("asDocx", False))
        default_ext = ".docx" if use_docx else ".doc"

        raw_name = body.get("filename") or f"Academic_Document{default_ext}"
        safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", raw_name)
        if not safe_name.lower().endswith((".doc", ".docx")):
            safe_name += default_ext

        wrapped_html = wrap_html_for_word(html_content, title=safe_name)

        if use_docx or safe_name.lower().endswith(".docx"):
            doc_bytes = html_to_docx_bytes(wrapped_html)
            media_type = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        else:
            doc_bytes = wrapped_html.encode("utf-8")
            media_type = "application/msword"

        if body.get("asBase64"):
            return JSONResponse({
                "filename": safe_name,
                "mimeType": media_type,
                "base64": base64.b64encode(doc_bytes).decode("ascii"),
            })

        return Response(
            content=doc_bytes,
            media_type=media_type,
            headers={"Content-Disposition": f'attachment; filename="{safe_name}"'},
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/ai.py/convert/excel")
@app.post("/api/convert/excel")
async def convert_excel_endpoint(req: Request):
    try:
        body = await req.json()
        raw_text = body.get("rawText", "")
        html_text = body.get("html", "")
        sheet_name = body.get("sheetName") or "Data"
        raw_name = body.get("filename") or "Exported_Data.xlsx"
        safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", raw_name)
        if not safe_name.lower().endswith(".xlsx"):
            safe_name = re.sub(r"\.(xls|csv|tsv)$", "", safe_name, flags=re.IGNORECASE) + ".xlsx"

        xlsx_bytes = build_xlsx_bytes(raw_text=raw_text, html_text=html_text, sheet_name=sheet_name)
        media_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

        if body.get("asBase64"):
            return JSONResponse({
                "filename": safe_name,
                "mimeType": media_type,
                "base64": base64.b64encode(xlsx_bytes).decode("ascii"),
            })

        return Response(
            content=xlsx_bytes,
            media_type=media_type,
            headers={"Content-Disposition": f'attachment; filename="{safe_name}"'},
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


# 1. ADD NEW TEXT
@app.post("/api/add-text")
async def add_text(
    file: UploadFile = File(...),
    page_num: int = Form(...),
    text: str = Form(...),
    x: float = Form(...),
    y: float = Form(...),
    font_size: float = Form(14.0),
    color_hex: str = Form("#000000"),
):
    doc = pymupdf.open(stream=await read_bytes(file), filetype="pdf")
    if not (0 <= page_num < len(doc)):
        doc.close()
        raise HTTPException(status_code=400, detail="Invalid page number.")
    page = doc[page_num]
    page.insert_text((x, y), text, fontsize=font_size, color=hex_to_rgb(color_hex), fontname="helv")
    buf = io.BytesIO()
    doc.save(buf, garbage=4, deflate=True)
    doc.close()
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="application/pdf",
        headers={"Content-Disposition": "attachment; filename=edited.pdf"},
    )


# 2. INSPECT SELECTABLE TEXT BLOCKS ON A PAGE
@app.post("/api/get-text-blocks")
async def get_text_blocks(file: UploadFile = File(...), page_num: int = Form(...)):
    doc = pymupdf.open(stream=await read_bytes(file), filetype="pdf")
    if not (0 <= page_num < len(doc)):
        doc.close()
        raise HTTPException(status_code=400, detail="Invalid page number.")
    page = doc[page_num]
    blocks = []
    for b in page.get_text("dict")["blocks"]:
        if b["type"] != 0:
            continue
        text_lines = []
        max_size = 12.0
        for line in b["lines"]:
            line_str = "".join(span["text"] for span in line["spans"])
            text_lines.append(line_str)
            for span in line["spans"]:
                if span["size"] > max_size:
                    max_size = span["size"]
        full_text = "\n".join(text_lines).strip()
        if full_text:
            blocks.append({
                "bbox": list(b["bbox"]),
                "text": full_text,
                "font_size": round(max_size, 1),
            })
    doc.close()
    return {"blocks": blocks}


# 3. REPLACE / EDIT EXISTING TEXT BLOCK
@app.post("/api/replace-text")
async def replace_text(
    file: UploadFile = File(...),
    page_num: int = Form(...),
    x0: float = Form(...),
    y0: float = Form(...),
    x1: float = Form(...),
    y1: float = Form(...),
    new_text: str = Form(...),
    font_size: float = Form(12.0),
    color_hex: str = Form("#000000"),
):
    doc = pymupdf.open(stream=await read_bytes(file), filetype="pdf")
    if not (0 <= page_num < len(doc)):
        doc.close()
        raise HTTPException(status_code=400, detail="Invalid page number.")

    page = doc[page_num]
    pad_y = max(2.0, font_size * 0.2)
    rect = pymupdf.Rect(
        max(0.0, x0 - 1.0),
        max(0.0, y0 - pad_y),
        min(page.rect.width, x1 + 4.0),
        min(page.rect.height, y1 + pad_y),
    )

    page.add_redact_annot(rect, fill=(1, 1, 1))
    page.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_NONE)

    clean_text = new_text.strip()
    if clean_text:
        rgb = hex_to_rgb(color_hex)
        rc = page.insert_textbox(
            rect,
            clean_text,
            fontsize=font_size,
            color=rgb,
            fontname="helv",
            align=pymupdf.TEXT_ALIGN_LEFT,
        )
        if rc < 0:
            lines = clean_text.splitlines() or [clean_text]
            baseline_y = rect.y0 + font_size * 0.85
            for line in lines:
                page.insert_text(
                    (rect.x0 + 1.0, baseline_y),
                    line,
                    fontsize=font_size,
                    color=rgb,
                    fontname="helv",
                )
                baseline_y += font_size * 1.2

    buf = io.BytesIO()
    doc.save(buf, garbage=4, deflate=True)
    doc.close()
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="application/pdf",
        headers={"Content-Disposition": "attachment; filename=text_edited.pdf"},
    )


# 5. MERGE PDFS
@app.post("/api/merge")
async def merge_pdfs(files: List[UploadFile] = File(...)):
    if len(files) < 2:
        raise HTTPException(status_code=400, detail="Upload at least 2 PDFs.")
    merged = pymupdf.open()
    for f in files:
        with pymupdf.open(stream=await read_bytes(f), filetype="pdf") as src:
            merged.insert_pdf(src)
    buf = io.BytesIO()
    merged.save(buf, garbage=4, deflate=True)
    merged.close()
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="application/pdf",
        headers={"Content-Disposition": "attachment; filename=merged.pdf"},
    )


# 6. SPLIT PDF
@app.post("/api/split")
async def split_pdf(
    file: UploadFile = File(...),
    mode: str = Form("range"),
    ranges: str = Form("1"),
):
    doc = pymupdf.open(stream=await read_bytes(file), filetype="pdf")
    total = len(doc)

    if mode == "all_zip":
        zip_buf = io.BytesIO()
        with zipfile.ZipFile(zip_buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for i in range(total):
                single = pymupdf.open()
                single.insert_pdf(doc, from_page=i, to_page=i)
                p_buf = io.BytesIO()
                single.save(p_buf)
                single.close()
                zf.writestr(f"page_{i + 1}.pdf", p_buf.getvalue())
        doc.close()
        zip_buf.seek(0)
        return StreamingResponse(
            zip_buf,
            media_type="application/zip",
            headers={"Content-Disposition": "attachment; filename=split_pages.zip"},
        )

    selected = parse_page_ranges(ranges, total)
    if not selected:
        doc.close()
        raise HTTPException(status_code=400, detail="No valid pages matched that range.")
    extracted = pymupdf.open()
    for idx in selected:
        extracted.insert_pdf(doc, from_page=idx, to_page=idx)
    buf = io.BytesIO()
    extracted.save(buf, garbage=4, deflate=True)
    extracted.close()
    doc.close()
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="application/pdf",
        headers={"Content-Disposition": "attachment; filename=extracted.pdf"},
    )


# 7. PDF TO IMAGES (ZIP)
@app.post("/api/convert/pdf-to-images")
async def pdf_to_images(file: UploadFile = File(...), dpi: int = Form(150), fmt: str = Form("png")):
    doc = pymupdf.open(stream=await read_bytes(file), filetype="pdf")
    ext = "jpg" if fmt.lower() in ("jpg", "jpeg") else "png"
    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for i, page in enumerate(doc):
            pix = page.get_pixmap(dpi=dpi)
            zf.writestr(f"page_{i + 1}.{ext}", pix.tobytes(ext))
    doc.close()
    zip_buf.seek(0)
    return StreamingResponse(
        zip_buf,
        media_type="application/zip",
        headers={"Content-Disposition": f"attachment; filename=pages_{ext}.zip"},
    )


# 8. IMAGES TO PDF
@app.post("/api/convert/images-to-pdf")
async def images_to_pdf(files: List[UploadFile] = File(...)):
    if not files:
        raise HTTPException(status_code=400, detail="Upload at least one image.")
    out_doc = pymupdf.open()
    for f in files:
        img_bytes = await read_bytes(f)
        img = Image.open(io.BytesIO(img_bytes)).convert("RGB")
        w, h = img.size
        clean_buf = io.BytesIO()
        img.save(clean_buf, format="JPEG", quality=90)
        page = out_doc.new_page(width=w, height=h)
        page.insert_image(pymupdf.Rect(0, 0, w, h), stream=clean_buf.getvalue())
    buf = io.BytesIO()
    out_doc.save(buf, garbage=4, deflate=True)
    out_doc.close()
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="application/pdf",
        headers={"Content-Disposition": "attachment; filename=images_combined.pdf"},
    )


# 9. NORMAL PDF TO DOCX
@app.post("/api/convert/pdf-to-docx")
async def pdf_to_docx(file: UploadFile = File(...)):
    pdf_bytes = await read_bytes(file)
    with tempfile.TemporaryDirectory() as tmpdir:
        pdf_path = os.path.join(tmpdir, "input.pdf")
        docx_path = os.path.join(tmpdir, "output.docx")
        with open(pdf_path, "wb") as f:
            f.write(pdf_bytes)
        cv = Converter(pdf_path)
        cv.convert(docx_path)
        cv.close()
        with open(docx_path, "rb") as f:
            docx_bytes = f.read()
    return StreamingResponse(
        io.BytesIO(docx_bytes),
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={"Content-Disposition": "attachment; filename=converted.docx"},
    )


# 10. DOCX TO PDF
@app.post("/api/convert/docx-to-pdf")
async def docx_to_pdf(file: UploadFile = File(...)):
    docx_bytes = await read_bytes(file)
    with tempfile.TemporaryDirectory() as tmpdir:
        docx_path = os.path.join(tmpdir, "input.docx")
        pdf_path = os.path.join(tmpdir, "input.pdf")
        with open(docx_path, "wb") as f:
            f.write(docx_bytes)
        subprocess.run(
            ["libreoffice", "--headless", "--convert-to", "pdf", "--outdir", tmpdir, docx_path],
            check=True,
            timeout=60,
        )
        if not os.path.exists(pdf_path):
            raise HTTPException(status_code=500, detail="DOCX conversion failed.")
        with open(pdf_path, "rb") as f:
            pdf_bytes = f.read()
    return StreamingResponse(
        io.BytesIO(pdf_bytes),
        media_type="application/pdf",
        headers={"Content-Disposition": "attachment; filename=converted.pdf"},
    )
