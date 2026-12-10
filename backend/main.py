import io
import os
import subprocess
import tempfile
import zipfile
from typing import List
from fastapi import FastAPI, File, UploadFile, Form, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
import pymupdf
from pdf2docx import Converter
from PIL import Image
import pytesseract

app = FastAPI(title="ProPDF Studio Engine", version="2.1.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

MAX_FILE_SIZE = 40 * 1024 * 1024  # 40 MB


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


@app.get("/health")
def health():
    return {"status": "ok"}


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


# 2. INSPECT TEXT BLOCKS ON A PAGE
@app.post("/api/get-text-blocks")
async def get_text_blocks(file: UploadFile = File(...), page_num: int = Form(...)):
    doc = pymupdf.open(stream=await read_bytes(file), filetype="pdf")
    if not (0 <= page_num < len(doc)):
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
        raise HTTPException(status_code=400, detail="Invalid page number.")
    page = doc[page_num]
    rect = pymupdf.Rect(x0, y0, x1, y1)
    page.add_redact_annot(rect, fill=(1, 1, 1))
    page.apply_redactions()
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


# 4. OCR ON A PAGE (For non-selectable / scanned PDFs)
@app.post("/api/ocr-page")
async def ocr_page(
    file: UploadFile = File(...),
    page_num: int = Form(...),
    dpi: int = Form(200),
    lang: str = Form("eng"),
):
    doc = pymupdf.open(stream=await read_bytes(file), filetype="pdf")
    if not (0 <= page_num < len(doc)):
        raise HTTPException(status_code=400, detail="Invalid page number.")

    page = doc[page_num]
    rect = page.rect
    pix = page.get_pixmap(dpi=dpi)
    img = Image.open(io.BytesIO(pix.tobytes("png")))

    full_text = pytesseract.image_to_string(img, lang=lang).strip()
    ocr_data = pytesseract.image_to_data(img, lang=lang, output_type=pytesseract.Output.DICT)

    scale_x = rect.width / img.width
    scale_y = rect.height / img.height
    boxes = []

    for i in range(len(ocr_data["text"])):
        word = (ocr_data["text"][i] or "").strip()
        if not word:
            continue
        x0 = ocr_data["left"][i] * scale_x
        y0 = ocr_data["top"][i] * scale_y
        x1 = (ocr_data["left"][i] + ocr_data["width"][i]) * scale_x
        y1 = (ocr_data["top"][i] + ocr_data["height"][i]) * scale_y
        boxes.append({
            "bbox": [round(x0, 2), round(y0, 2), round(x1, 2), round(y1, 2)],
            "text": word,
            "font_size": 12.0,
        })

    doc.close()
    return {"text": full_text, "blocks": boxes}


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


# 10. PDF TO DOCX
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
