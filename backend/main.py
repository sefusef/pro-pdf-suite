import io
import os
import subprocess
import tempfile
import zipfile
from concurrent.futures import ThreadPoolExecutor
from typing import List, Tuple

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from google import genai
from google.genai import types
from PIL import Image
from pydantic import BaseModel, Field
import pymupdf
from pdf2docx import Converter

app = FastAPI(title="ProPDF Studio Engine", version="3.2.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

MAX_FILE_SIZE = 40 * 1024 * 1024  # 40 MB
MAX_GEMINI_OCR_PAGES = 5          # Hard cap: max 5 scanned pages per Gemini OCR batch
GEMINI_MODEL = "gemini-3.5-flash-lite"


class OcrBlock(BaseModel):
    text: str = Field(description="Recognized line or table cell text")
    box_2d: List[float] = Field(
        description="Bounding box [ymin, xmin, ymax, xmax] normalized 0-1000"
    )
    font_size: float = Field(default=11.0, description="Estimated font size in points")


class OcrPageResult(BaseModel):
    full_text: str = Field(description="Reading-order text preserving tables and paragraphs")
    blocks: List[OcrBlock] = Field(default_factory=list)


def get_gemini_client() -> genai.Client:
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise HTTPException(
            status_code=500,
            detail="GEMINI_API_KEY environment variable is not set on the server.",
        )
    return genai.Client(api_key=api_key)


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


def is_page_unselectable(page: pymupdf.Page) -> bool:
    """Returns True if the page is scanned/unselectable or only partially selectable
    (e.g., stray words/headers alongside scanned or image content)."""
    raw_text = page.get_text("text").strip()
    words = [w for w in raw_text.split() if any(ch.isalnum() for ch in w)]
    alnum_count = sum(1 for ch in raw_text if ch.isalnum())

    if len(words) <= 8 or alnum_count < 60:
        return True

    page_area = max(1.0, page.rect.width * page.rect.height)
    has_meaningful_image = False
    for img_info in page.get_images(full=True):
        xref = img_info[0]
        for r in page.get_image_rects(xref):
            if (r.width * r.height) / page_area > 0.15:
                has_meaningful_image = True
                break
        if has_meaningful_image:
            break

    if has_meaningful_image and (len(words) < 45 or alnum_count < 220):
        return True

    return False


def extract_native_blocks(page: pymupdf.Page) -> List[dict]:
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
    return blocks


def gemini_ocr_image_bytes(
    img_bytes: bytes,
    page_width: float,
    page_height: float,
    lang: str = "auto",
) -> Tuple[str, List[dict]]:
    """Calls Gemini 3.5 Flash-Lite to extract structured text blocks with coordinates."""
    client = get_gemini_client()

    prompt = (
        f"Extract all text from this scanned or partially scanned document page (language hint: {lang}). "
        "Preserve table cells, columns, numbers, and reading order accurately. "
        "Ignore photos, logos, and non-text graphics; only extract readable text. "
        "For each text line or table cell, return its exact text, estimated font_size in pt, "
        "and box_2d as [ymin, xmin, ymax, xmax] normalized from 0 to 1000."
    )

    response = client.models.generate_content(
        model=GEMINI_MODEL,
        contents=[
            types.Part.from_bytes(data=img_bytes, mime_type="image/png"),
            prompt,
        ],
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_json_schema=OcrPageResult.model_json_schema(),
            thinking_config=types.ThinkingConfig(
                thinking_level=types.ThinkingLevel.MINIMAL
            ),
        ),
    )

    if not response.text:
        return "", []

    parsed = OcrPageResult.model_validate_json(response.text)
    mapped_blocks = []

    for blk in parsed.blocks:
        txt = blk.text.strip()
        if not txt or len(blk.box_2d) != 4:
            continue
        ymin, xmin, ymax, xmax = blk.box_2d
        x0 = max(0.0, (xmin / 1000.0) * page_width)
        y0 = max(0.0, (ymin / 1000.0) * page_height)
        x1 = min(page_width, (xmax / 1000.0) * page_width)
        y1 = min(page_height, (ymax / 1000.0) * page_height)
        if x1 > x0 and y1 > y0:
            mapped_blocks.append({
                "bbox": [round(x0, 2), round(y0, 2), round(x1, 2), round(y1, 2)],
                "text": txt,
                "font_size": round(max(6.0, min(blk.font_size or 11.0, 48.0)), 1),
            })

    return parsed.full_text.strip(), mapped_blocks


def _rects_overlap_center(inner: pymupdf.Rect, outer: pymupdf.Rect) -> bool:
    cx = (inner.x0 + inner.x1) / 2.0
    cy = (inner.y0 + inner.y1) / 2.0
    return outer.contains(pymupdf.Point(cx, cy))


def embed_invisible_ocr_layer(page: pymupdf.Page, blocks: List[dict]) -> None:
    """Embeds searchable invisible text (render_mode=3) for non-selectable areas
    while keeping images, table lines, and existing selectable text intact."""
    existing_rects = [
        pymupdf.Rect(b["bbox"])
        for b in page.get_text("dict")["blocks"]
        if b["type"] == 0
    ]

    for blk in blocks:
        x0, y0, x1, y1 = blk["bbox"]
        rect = pymupdf.Rect(x0, y0, x1, y1)
        if any(_rects_overlap_center(rect, er) for er in existing_rects):
            continue
        fsize = blk.get("font_size", 11.0)
        box_h = max(6.0, y1 - y0)
        fitted_size = min(fsize, box_h * 0.85)
        page.insert_textbox(
            rect,
            blk["text"],
            fontsize=max(5.0, fitted_size),
            fontname="helv",
            render_mode=3,
        )


def auto_ocr_document(
    doc: pymupdf.Document,
    target_indices: List[int] | None = None,
    lang: str = "auto",
    dpi: int = 180,
) -> dict:
    """Automatically detects unselectable or partially selectable pages and runs
    Gemini OCR on up to 5 scanned pages."""
    indices = target_indices if target_indices is not None else list(range(len(doc)))
    scanned_indices = [i for i in indices if is_page_unselectable(doc[i])]

    pages_to_ocr = scanned_indices[:MAX_GEMINI_OCR_PAGES]
    skipped_scanned = max(0, len(scanned_indices) - len(pages_to_ocr))

    if not pages_to_ocr:
        return {
            "ocr_ran": False,
            "ocr_pages": [],
            "skipped_scanned_pages": 0,
            "extracted_text": "",
        }

    render_jobs = []
    for idx in pages_to_ocr:
        page = doc[idx]
        pix = page.get_pixmap(dpi=dpi)
        render_jobs.append((idx, pix.tobytes("png"), page.rect.width, page.rect.height))

    def worker(job):
        idx, img_bytes, w, h = job
        full_txt, blocks = gemini_ocr_image_bytes(img_bytes, w, h, lang=lang)
        return idx, full_txt, blocks

    page_texts = []
    with ThreadPoolExecutor(max_workers=min(5, len(render_jobs))) as pool:
        for idx, full_txt, blocks in pool.map(worker, render_jobs):
            embed_invisible_ocr_layer(doc[idx], blocks)
            if full_txt:
                page_texts.append(f"--- Page {idx + 1} ---\n{full_txt}")

    return {
        "ocr_ran": True,
        "ocr_pages": [i + 1 for i in pages_to_ocr],
        "skipped_scanned_pages": skipped_scanned,
        "extracted_text": "\n\n".join(page_texts),
    }


@app.get("/health")
def health():
    return {"status": "ok", "ocr_model": GEMINI_MODEL, "max_ocr_pages": MAX_GEMINI_OCR_PAGES}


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


# 2. INSPECT / AUTO-PREPARE EDITABLE TEXT BLOCKS ON A PAGE
@app.post("/api/get-text-blocks")
async def get_text_blocks(
    file: UploadFile = File(...),
    page_num: int = Form(...),
    lang: str = Form("auto"),
):
    pdf_bytes = await read_bytes(file)
    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    if not (0 <= page_num < len(doc)):
        doc.close()
        raise HTTPException(status_code=400, detail="Invalid page number.")

    page = doc[page_num]
    ocr_meta = {"ocr_ran": False, "ocr_pages": [], "skipped_scanned_pages": 0, "extracted_text": ""}

    if is_page_unselectable(page):
        ocr_meta = auto_ocr_document(doc, target_indices=[page_num], lang=lang, dpi=200)

    blocks = extract_native_blocks(page)
    doc.close()

    return {
        "blocks": blocks,
        "ocr_ran": ocr_meta["ocr_ran"],
        "extracted_text": ocr_meta["extracted_text"],
    }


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
    rect = pymupdf.Rect(x0, y0, x1, y1)

    page.add_redact_annot(rect, fill=(1, 1, 1))
    page.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_NONE)

    if new_text.strip():
        page.insert_textbox(
            rect,
            new_text,
            fontsize=font_size,
            color=hex_to_rgb(color_hex),
            fontname="helv",
            align=pymupdf.TEXT_ALIGN_LEFT,
        )
    buf = io.BytesIO()
    doc.save(buf, garbage=4, deflate=True)
    doc.close()
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="application/pdf",
        headers={"Content-Disposition": "attachment; filename=text_edited.pdf"},
    )


# 4. MULTI-PAGE AUTO-OCR ENDPOINT (Up to 5 scanned pages per call)
@app.post("/api/auto-ocr-pdf")
async def auto_ocr_pdf(
    file: UploadFile = File(...),
    lang: str = Form("auto"),
):
    doc = pymupdf.open(stream=await read_bytes(file), filetype="pdf")
    meta = auto_ocr_document(doc, lang=lang, dpi=180)
    buf = io.BytesIO()
    doc.save(buf, garbage=4, deflate=True)
    doc.close()
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="application/pdf",
        headers={
            "Content-Disposition": "attachment; filename=ocr_ready.pdf",
            "X-OCR-Ran": str(meta["ocr_ran"]).lower(),
            "X-OCR-Pages": ",".join(map(str, meta["ocr_pages"])),
            "X-OCR-Skipped": str(meta["skipped_scanned_pages"]),
        },
    )


# 5. SKEW / STRAIGHTEN / ROTATE PAGES
@app.post("/api/skew")
async def skew_pages(
    file: UploadFile = File(...),
    angle: float = Form(0.0),
    rotate_90: int = Form(0),
    page_range: str = Form("all"),
):
    doc = pymupdf.open(stream=await read_bytes(file), filetype="pdf")
    total = len(doc)
    targets = list(range(total)) if page_range.strip().lower() == "all" else parse_page_ranges(page_range, total)

    out_doc = pymupdf.open()
    for idx in range(total):
        src_page = doc[idx]
        if rotate_90 in (90, 180, 270) and idx in targets:
            src_page.set_rotation((src_page.rotation + rotate_90) % 360)

        rect = src_page.rect
        new_page = out_doc.new_page(width=rect.width, height=rect.height)

        if idx in targets and abs(angle) > 0.01:
            pix = src_page.get_pixmap(dpi=200)
            img = Image.open(io.BytesIO(pix.tobytes("png")))
            rotated = img.rotate(-angle, resample=Image.Resampling.BICUBIC, expand=False, fillcolor=(255, 255, 255))
            img_buf = io.BytesIO()
            rotated.save(img_buf, format="PNG")
            new_page.insert_image(rect, stream=img_buf.getvalue())
        else:
            new_page.show_pdf_page(rect, doc, idx)

    buf = io.BytesIO()
    out_doc.save(buf, garbage=4, deflate=True)
    out_doc.close()
    doc.close()
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="application/pdf",
        headers={"Content-Disposition": "attachment; filename=deskewed.pdf"},
    )


# 6. MERGE PDFS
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


# 7. SPLIT PDF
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


# 8. PDF TO IMAGES (ZIP)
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


# 9. IMAGES TO PDF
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
        img.save(clean_buf, format="JPEG", quality=92)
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


# 10. PDF TO DOCX (Auto-OCR up to 5 scanned pages + preserves tables & images)
@app.post("/api/convert/pdf-to-docx")
async def pdf_to_docx(
    file: UploadFile = File(...),
    lang: str = Form("auto"),
):
    pdf_bytes = await read_bytes(file)
    with pymupdf.open(stream=pdf_bytes, filetype="pdf") as doc:
        meta = auto_ocr_document(doc, lang=lang, dpi=180)
        with tempfile.TemporaryDirectory() as tmpdir:
            pdf_path = os.path.join(tmpdir, "prepared.pdf")
            docx_path = os.path.join(tmpdir, "output.docx")
            doc.save(pdf_path, garbage=4, deflate=True)

            cv = Converter(pdf_path)
            cv.convert(docx_path)
            cv.close()

            with open(docx_path, "rb") as f:
                docx_bytes = f.read()

    return StreamingResponse(
        io.BytesIO(docx_bytes),
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={
            "Content-Disposition": "attachment; filename=converted.docx",
            "X-OCR-Ran": str(meta["ocr_ran"]).lower(),
            "X-OCR-Pages": ",".join(map(str, meta["ocr_pages"])),
            "X-OCR-Skipped": str(meta["skipped_scanned_pages"]),
        },
    )


# 11. DOCX TO PDF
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
