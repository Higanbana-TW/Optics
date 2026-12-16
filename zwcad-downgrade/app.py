"""Web app: upload a DWG/DXF and download ZWCAD 2008-readable versions.

Run from this folder: PYTHONPATH=. python3 -m uvicorn app:app --host 127.0.0.1 --port 8765
"""

from __future__ import annotations

import io
import threading
import time
import uuid
import zipfile
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles

from converter import (
    FORMATS,
    MAX_BYTES,
    VERSIONS,
    ConversionError,
    convert,
    sample_dxf_bytes,
)

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"
JOBS: dict[str, dict] = {}
LOCK = threading.Lock()
CONVERT_LOCK = threading.Lock()

app = FastAPI()


def _remember(data: bytes, filename: str) -> str:
    token = uuid.uuid4().hex
    now = time.time()
    with LOCK:
        expired = [key for key, job in JOBS.items() if now - job["ts"] > 1200]
        for key in expired:
            JOBS.pop(key, None)
        while len(JOBS) >= 6:
            oldest = min(JOBS, key=lambda key: JOBS[key]["ts"])
            JOBS.pop(oldest, None)
        JOBS[token] = {"data": data, "filename": filename, "ts": now}
    return token


def _zip(result) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for item in result.files:
            archive.writestr(item.filename, item.data)
        archive.writestr("轉換報告.txt", result.report_text())
    return buffer.getvalue()


def _payload(result, token: str) -> dict:
    return {
        "source_name": result.source_name,
        "source_version": result.source_version,
        "source_entities": result.source_entities,
        "layouts": result.layouts,
        "warnings": result.warnings,
        "download": f"/api/download/{token}",
        "files": [
            {
                "filename": item.filename,
                "version": item.version,
                "format": item.fmt,
                "entities": item.entities,
                "exploded": item.exploded,
                "warnings": item.warnings,
            }
            for item in result.files
        ],
    }


@app.get("/")
def index():
    return FileResponse(ROOT / "index.html")


@app.get("/converter.py")
def converter_source():
    return FileResponse(ROOT / "converter.py", media_type="text/plain; charset=utf-8")


@app.post("/api/convert")
async def convert_upload(
    versions: str = Form(...),
    formats: str = Form(...),
    sample: str = Form("0"),
    upload: UploadFile | None = File(default=None),
):
    chosen_versions = [item.strip() for item in versions.split(",") if item.strip()]
    chosen_formats = [item.strip().lower() for item in formats.split(",") if item.strip()]
    if any(item not in VERSIONS for item in chosen_versions):
        raise HTTPException(status_code=400, detail="版本必須是 2007、2004、2000 或 R12。")
    if any(item not in FORMATS for item in chosen_formats):
        raise HTTPException(status_code=400, detail="格式必須是 DWG 或 DXF。")
    if sample == "1":
        data = sample_dxf_bytes()
        filename = "範例.dxf"
    else:
        if upload is None:
            raise HTTPException(status_code=400, detail="請先選擇 DWG 或 DXF。")
        filename = upload.filename or "drawing.dxf"
        data = await upload.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise HTTPException(status_code=400, detail="檔案超過 40 MB。")
    if not CONVERT_LOCK.acquire(blocking=False):
        raise HTTPException(status_code=429, detail="正在轉換另一個檔案，請稍候再試。")
    try:
        result = convert(data, filename, chosen_versions, chosen_formats)
    except ConversionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        CONVERT_LOCK.release()
    packed = _zip(result)
    token = _remember(packed, f"{Path(filename).stem}_ZWCAD2008.zip")
    return _payload(result, token)


@app.get("/api/download/{token}")
def download(token: str):
    if not token.isalnum():
        raise HTTPException(status_code=404)
    with LOCK:
        job = JOBS.get(token)
    if job is None:
        raise HTTPException(status_code=404, detail="下載已過期，請重新轉換。")
    filename = job["filename"]
    from urllib.parse import quote

    return Response(
        content=job["data"],
        media_type="application/zip",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"
        },
    )


app.mount("/static", StaticFiles(directory=STATIC), name="static")
