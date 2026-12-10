import io
import zipfile
from typing import List
from fastapi import FastAPI, File, UploadFile, Form, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
import pymupdf  # PyMuPDF

app = FastAPI(title="Pro PDF Engine API", version="1.0.0")

# Lock this down to your actual GitHub Pages URL in production
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # e.g., ["https://yourusername.github.io"]
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

MAX_FILE_SIZE = 25 * 1024 * 1024  # 25 MB limit


async def read_validated_pdf(file: UploadFile) -> bytes:
    if file.content_type != "application/pdf":
        raise HTTPException(status_code=400, detail="Only PDF files are allowed.")
    data = await file.read()
    if len(data) > MAX_FILE_SIZE:
        raise HTTPException(status_code=413, detail="File exceeds 25MB limit.")
    return data


@app.post("/api/merge")
async def merge_pdfs(files: List[UploadFile] = File(...)):
    if len(files) < 2:
        raise HTTPException(status_code=400, detail="Upload at least 2 PDFs to merge.")
    merged_doc = pymupdf.open()
    for f in files:
        pdf_bytes = await read_validated_pdf(f)
        with pymupdf.open(stream=pdf_bytes, filetype="pdf") as src:
            merged_doc.insert_pdf(src)

    out_buffer = io.BytesIO()
    merged_doc.save(out_buffer, garbage=4, deflate=True)
    merged_doc.close()
    out_buffer.seek(0)

    return StreamingResponse(
        out_buffer,
        media_type="application/pdf",
        headers={"Content-Disposition": "attachment; filename=merged.pdf"},
    )


@app.post("/api/edit-text")
async def add_text_overlay(
    file: UploadFile = File(...),
    page_num: int = Form(...),  # 0-indexed
    text: str = Form(...),
    x: float = Form(...),
    y: float = Form(...),
    font_size: float = Form(14.0),
    color_hex: str = Form("#000000"),
):
    pdf_bytes = await read_validated_pdf(file)
    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")

    if page_num < 0 or page_num >= len(doc):
        raise HTTPException(status_code=400, detail="Invalid page number.")

    # Convert hex color (#RRGGBB) to normalized RGB tuple (0.0 - 1.0)
    hex_clean = color_hex.lstrip("#")
    rgb = tuple(int(hex_clean[i : i + 2], 16) / 255.0 for i in (0, 2, 4))

    page = doc[page_num]
    page.insert_text((x, y), text, fontsize=font_size, color=rgb, fontname="helv")

    out_buffer = io.BytesIO()
    doc.save(out_buffer, garbage=4, deflate=True)
    doc.close()
    out_buffer.seek(0)

    return StreamingResponse(
        out_buffer,
        media_type="application/pdf",
        headers={"Content-Disposition": "attachment; filename=edited.pdf"},
    )


@app.post("/api/convert/to-images")
async def pdf_to_png_zip(file: UploadFile = File(...), dpi: int = Form(150)):
    pdf_bytes = await read_validated_pdf(file)
    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")

    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for i, page in enumerate(doc):
            pix = page.get_pixmap(dpi=dpi)
            zf.writestr(f"page_{i + 1}.png", pix.tobytes("png"))
    doc.close()
    zip_buffer.seek(0)

    return StreamingResponse(
        zip_buffer,
        media_type="application/zip",
        headers={"Content-Disposition": "attachment; filename=pages_png.zip"},
    )
