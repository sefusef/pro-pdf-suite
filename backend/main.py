import asyncio
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
import io
import os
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

app = FastAPI(title="ProPDF Studio Engine", version="2.2.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

MAX_FILE_SIZE = 40 * 1024 * 1024  # 40 MB
CHUNK_SIZE = 1024 * 1024  # 1 MB
THREAD_POOL = ThreadPoolExecutor(max_workers=4)


@app.on_event("shutdown")
def shutdown_executor():
    THREAD_POOL.shutdown(wait=False, cancel_futures=True)


async def read_bytes(file: UploadFile) -> bytes:
    chunks = bytearray()
    while True:
        chunk = await file.read(CHUNK_SIZE)
        if not chunk:
            break
        chunks.extend(chunk)
        if len(chunks) > MAX_FILE_SIZE:
            raise HTTPException(status_code=413, detail="File exceeds 40MB limit.")
    return bytes(chunks)


def run_cpu(fn, *args):
    loop = asyncio.get_running_loop()
    return loop.run_in_executor(THREAD_POOL, fn, *args)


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


def pixmap_to_pil(pix: pymupdf.Pixmap) -> Image.Image:
    if pix.alpha:
        return Image.frombytes("RGBA", (pix.width, pix.height), pix.samples)
    if pix.n >= 3:
        return Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    return Image.frombytes("L", (pix.width, pix.height), pix.samples)


def _add_text_sync(
    pdf_bytes: bytes,
    page_num: int,
    text: str,
    x: float,
    y: float,
    font_size: float,
    color_hex: str,
) -> bytes:
    with pymupdf.open(stream=pdf_bytes, filetype="pdf") as doc:
        if not (0 <= page_num < len(doc)):
            raise ValueError("Invalid page number.")
        page = doc[page_num]
        page.insert_text((x, y), text, fontsize=font_size, color=hex_to_rgb(color_hex), fontname="helv")
        buf = io.BytesIO()
        doc.save(buf, garbage=1, deflate=True)
        return buf.getvalue()


def _get_text_blocks_sync(pdf_bytes: bytes, page_num: int) -> dict:
    with pymupdf.open(stream=pdf_bytes, filetype="pdf") as doc:
        if not (0 <= page_num < len(doc)):
            raise ValueError("Invalid page number.")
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
        return {"blocks": blocks}


def _replace_text_sync(
    pdf_bytes: bytes,
    page_num: int,
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    new_text: str,
    font_size: float,
    color_hex: str,
) -> bytes:
    with pymupdf.open(stream=pdf_bytes, filetype="pdf") as doc:
        if not (0 <= page_num < len(doc)):
            raise ValueError("Invalid page number.")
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
        doc.save(buf, garbage=1, deflate=True)
        return buf.getvalue()


def _ocr_page_sync(pdf_bytes: bytes, page_num: int, dpi: int, lang: str) -> dict:
    effective_dpi = 300 if (lang == "ara" and dpi == 200) else dpi
    with pymupdf.open(stream=pdf_bytes, filetype="pdf") as doc:
        if not (0 <= page_num < len(doc)):
            raise ValueError("Invalid page number.")
        page = doc[page_num]
        rect = page.rect
        pix = page.get_pixmap(dpi=effective_dpi)
        img = pixmap_to_pil(pix)

        ocr_data = pytesseract.image_to_data(
            img,
            lang=lang,
            config="--psm 6",
            output_type=pytesseract.Output.DICT,
        )

        scale_x = rect.width / img.width
        scale_y = rect.height / img.height
        boxes = []
        lines_map = defaultdict(list)

        for i, raw_word in enumerate(ocr_data["text"]):
            word = (raw_word or "").strip()
            if not word:
                continue
            left = ocr_data["left"][i]
            top = ocr_data["top"][i]
            width = ocr_data["width"][i]
            height = ocr_data["height"][i]
            boxes.append({
                "bbox": [
                    round(left * scale_x, 2),
                    round(top * scale_y, 2),
                    round((left + width) * scale_x, 2),
                    round((top + height) * scale_y, 2),
                ],
                "text": word,
                "font_size": 12.0,
            })
            line_key = (
                ocr_data["block_num"][i],
                ocr_data["par_num"][i],
                ocr_data["line_num"][i],
            )
            lines_map[line_key].append((left, word))

        ordered_lines = []
        for _, words_in_line in lines_map.items():
            words_in_line.sort(key=lambda item: item[0])
            line_words = [w for _, w in words_in_line]
            if lang == "ara":
                line_words.reverse()
            ordered_lines.append(" ".join(line_words))

        return {"text": "\n".join(ordered_lines).strip(), "blocks": boxes}


def _skew_pages_sync(pdf_bytes: bytes, angle: float, rotate_90: int, page_range: str) -> bytes:
    with pymupdf.open(stream=pdf_bytes, filetype="pdf") as doc:
        total = len(doc)
        targets = (
            set(range(total))
            if page_range.strip().lower() == "all"
            else set(parse_page_ranges(page_range, total))
        )

        with pymupdf.open() as out_doc:
            for idx in range(total):
                src_page = doc[idx]
                if rotate_90 in (90, 180, 270) and idx in targets:
                    src_page.set_rotation((src_page.rotation + rotate_90) % 360)

                rect = src_page.rect
                new_page = out_doc.new_page(width=rect.width, height=rect.height)

                if idx in targets and abs(angle) > 0.01:
                    pix = src_page.get_pixmap(dpi=200)
                    img = pixmap_to_pil(pix)
                    rotated = img.rotate(
                        -angle,
                        resample=Image.Resampling.BICUBIC,
                        expand=False,
                        fillcolor=(255, 255, 255) if img.mode == "RGB" else None,
                    )
                    img_buf = io.BytesIO()
                    rotated.save(img_buf, format="JPEG", quality=92)
                    new_page.insert_image(rect, stream=img_buf.getvalue())
                else:
                    new_page.show_pdf_page(rect, doc, idx)

            buf = io.BytesIO()
            out_doc.save(buf, garbage=1, deflate=True)
            return buf.getvalue()


def _merge_pdfs_sync(file_bytes_list: List[bytes]) -> bytes:
    with pymupdf.open() as merged:
        for data in file_bytes_list:
            with pymupdf.open(stream=data, filetype="pdf") as src:
                merged.insert_pdf(src)
        buf = io.BytesIO()
        merged.save(buf, garbage=1, deflate=True)
        return buf.getvalue()


def _split_pdf_sync(pdf_bytes: bytes, mode: str, ranges: str) -> tuple[bytes, str, str]:
    with pymupdf.open(stream=pdf_bytes, filetype="pdf") as doc:
        total = len(doc)

        if mode == "all_zip":
            zip_buf = io.BytesIO()
            with zipfile.ZipFile(zip_buf, "w", zipfile.ZIP_STORED) as zf:
                for i in range(total):
                    with pymupdf.open() as single:
                        single.insert_pdf(doc, from_page=i, to_page=i)
                        zf.writestr(f"page_{i + 1}.pdf", single.tobytes())
            return zip_buf.getvalue(), "application/zip", "attachment; filename=split_pages.zip"

        selected = parse_page_ranges(ranges, total)
        if not selected:
            raise ValueError("No valid pages matched that range.")
        with pymupdf.open() as extracted:
            for idx in selected:
                extracted.insert_pdf(doc, from_page=idx, to_page=idx)
            buf = io.BytesIO()
            extracted.save(buf, garbage=1, deflate=True)
            return buf.getvalue(), "application/pdf", "attachment; filename=extracted.pdf"


def _pdf_to_images_sync(pdf_bytes: bytes, dpi: int, fmt: str) -> bytes:
    ext = "jpg" if fmt.lower() in ("jpg", "jpeg") else "png"
    zip_compression = zipfile.ZIP_STORED if ext == "jpg" else zipfile.ZIP_DEFLATED
    zip_buf = io.BytesIO()
    with pymupdf.open(stream=pdf_bytes, filetype="pdf") as doc:
        with zipfile.ZipFile(zip_buf, "w", zip_compression) as zf:
            for i, page in enumerate(doc):
                pix = page.get_pixmap(dpi=dpi)
                zf.writestr(f"page_{i + 1}.{ext}", pix.tobytes(ext))
    return zip_buf.getvalue()


def _images_to_pdf_sync(images_data: List[bytes]) -> bytes:
    with pymupdf.open() as out_doc:
        for img_bytes in images_data:
            with Image.open(io.BytesIO(img_bytes)) as img:
                rgb_img = img.convert("RGB")
                w, h = rgb_img.size
                clean_buf = io.BytesIO()
                rgb_img.save(clean_buf, format="JPEG", quality=92)
                page = out_doc.new_page(width=w, height=h)
                page.insert_image(pymupdf.Rect(0, 0, w, h), stream=clean_buf.getvalue())
        buf = io.BytesIO()
        out_doc.save(buf, garbage=1, deflate=True)
        return buf.getvalue()


def _pdf_to_docx_sync(pdf_bytes: bytes) -> bytes:
    with tempfile.TemporaryDirectory() as tmpdir:
        pdf_path = os.path.join(tmpdir, "input.pdf")
        docx_path = os.path.join(tmpdir, "output.docx")
        with open(pdf_path, "wb") as f:
            f.write(pdf_bytes)
        cv = Converter(pdf_path)
        try:
            cv.convert(docx_path)
        finally:
            cv.close()
        with open(docx_path, "rb") as f:
            return f.read()


@app.get("/")
def root():
    return {"status": "ok"}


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
    pdf_bytes = await read_bytes(file)
    try:
        out_bytes = await run_cpu(_add_text_sync, pdf_bytes, page_num, text, x, y, font_size, color_hex)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return StreamingResponse(
        io.BytesIO(out_bytes),
        media_type="application/pdf",
        headers={"Content-Disposition": "attachment; filename=edited.pdf"},
    )


# 2. INSPECT TEXT BLOCKS ON A PAGE
@app.post("/api/get-text-blocks")
async def get_text_blocks(file: UploadFile = File(...), page_num: int = Form(...)):
    pdf_bytes = await read_bytes(file)
    try:
        return await run_cpu(_get_text_blocks_sync, pdf_bytes, page_num)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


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
    pdf_bytes = await read_bytes(file)
    try:
        out_bytes = await run_cpu(
            _replace_text_sync,
            pdf_bytes,
            page_num,
            x0,
            y0,
            x1,
            y1,
            new_text,
            font_size,
            color_hex,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return StreamingResponse(
        io.BytesIO(out_bytes),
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
    pdf_bytes = await read_bytes(file)
    try:
        return await run_cpu(_ocr_page_sync, pdf_bytes, page_num, dpi, lang)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except pytesseract.TesseractError as exc:
        raise HTTPException(status_code=500, detail=f"Tesseract OCR error ({lang}): {exc}")


# 5. SKEW / STRAIGHTEN / ROTATE PAGES
@app.post("/api/skew")
async def skew_pages(
    file: UploadFile = File(...),
    angle: float = Form(0.0),
    rotate_90: int = Form(0),
    page_range: str = Form("all"),
):
    pdf_bytes = await read_bytes(file)
    out_bytes = await run_cpu(_skew_pages_sync, pdf_bytes, angle, rotate_90, page_range)
    return StreamingResponse(
        io.BytesIO(out_bytes),
        media_type="application/pdf",
        headers={"Content-Disposition": "attachment; filename=deskewed.pdf"},
    )


# 6. MERGE PDFS
@app.post("/api/merge")
async def merge_pdfs(files: List[UploadFile] = File(...)):
    if len(files) < 2:
        raise HTTPException(status_code=400, detail="Upload at least 2 PDFs.")
    file_bytes_list = [await read_bytes(f) for f in files]
    out_bytes = await run_cpu(_merge_pdfs_sync, file_bytes_list)
    return StreamingResponse(
        io.BytesIO(out_bytes),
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
    pdf_bytes = await read_bytes(file)
    try:
        out_bytes, media_type, disposition = await run_cpu(_split_pdf_sync, pdf_bytes, mode, ranges)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return StreamingResponse(
        io.BytesIO(out_bytes),
        media_type=media_type,
        headers={"Content-Disposition": disposition},
    )


# 8. PDF TO IMAGES (ZIP)
@app.post("/api/convert/pdf-to-images")
async def pdf_to_images(file: UploadFile = File(...), dpi: int = Form(150), fmt: str = Form("png")):
    pdf_bytes = await read_bytes(file)
    ext = "jpg" if fmt.lower() in ("jpg", "jpeg") else "png"
    zip_bytes = await run_cpu(_pdf_to_images_sync, pdf_bytes, dpi, fmt)
    return StreamingResponse(
        io.BytesIO(zip_bytes),
        media_type="application/zip",
        headers={"Content-Disposition": f"attachment; filename=pages_{ext}.zip"},
    )


# 9. IMAGES TO PDF
@app.post("/api/convert/images-to-pdf")
async def images_to_pdf(files: List[UploadFile] = File(...)):
    if not files:
        raise HTTPException(status_code=400, detail="Upload at least one image.")
    images_data = [await read_bytes(f) for f in files]
    out_bytes = await run_cpu(_images_to_pdf_sync, images_data)
    return StreamingResponse(
        io.BytesIO(out_bytes),
        media_type="application/pdf",
        headers={"Content-Disposition": "attachment; filename=images_combined.pdf"},
    )


# 10. PDF TO DOCX
@app.post("/api/convert/pdf-to-docx")
async def pdf_to_docx(file: UploadFile = File(...)):
    pdf_bytes = await read_bytes(file)
    docx_bytes = await run_cpu(_pdf_to_docx_sync, pdf_bytes)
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
        proc = await asyncio.create_subprocess_exec(
            "libreoffice",
            "--headless",
            "--convert-to",
            "pdf",
            "--outdir",
            tmpdir,
            docx_path,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=60)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.communicate()
            raise HTTPException(status_code=504, detail="DOCX conversion timed out.")
        if proc.returncode != 0 or not os.path.exists(pdf_path):
            raise HTTPException(
                status_code=500,
                detail=f"DOCX conversion failed: {stderr.decode(errors='ignore').strip()}",
            )
        with open(pdf_path, "rb") as f:
            converted_pdf = f.read()
    return StreamingResponse(
        io.BytesIO(converted_pdf),
        media_type="application/pdf",
        headers={"Content-Disposition": "attachment; filename=converted.pdf"},
    )
