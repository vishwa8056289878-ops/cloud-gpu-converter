import asyncio
import os
import subprocess
import uuid
from pathlib import Path
from typing import Dict, Set

from fastapi import Body, FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse
from starlette.background import BackgroundTask

from backend.ffmpeg_worker import detect_gpu_and_encoders, run_ffmpeg_job

BASE_DIR = Path(__file__).resolve().parent.parent
FRONTEND_HTML = BASE_DIR / "frontend" / "index.html"
WORK_DIR = Path("/tmp/cudaforge_work")
UPLOAD_DIR = WORK_DIR / "uploads"
OUTPUT_DIR = WORK_DIR / "outputs"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

MIME_MAP = {
    ".mp4": "video/mp4",
    ".mkv": "video/x-matroska",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
}

app = FastAPI(title="CUDA Forge GPU Converter")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition"],
)

GPU_INFO = detect_gpu_and_encoders()
UPLOADS: Dict[str, Dict] = {}
JOBS: Dict[str, Dict] = {}
JOB_PROCS: Dict[str, subprocess.Popen] = {}
WS_CLIENTS: Dict[str, Set[WebSocket]] = {}
JOB_QUEUE: asyncio.Queue = asyncio.Queue()
EVENT_LOOP: asyncio.AbstractEventLoop = None


class FastFileResponse(FileResponse):
    chunk_size = 1024 * 1024  # 1 MB chunks for fast download


def notify_ws(job: Dict):
    if EVENT_LOOP is None:
        return
    job_id = job["job_id"]
    payload = {
        "job_id": job_id,
        "status": job["status"],
        "progress": job["progress"],
        "fps": job["fps"],
        "speed": job["speed"],
        "eta": job["eta"],
        "output_filename": job.get("output_filename"),
        "error": job.get("error"),
    }
    clients = list(WS_CLIENTS.get(job_id, set()))
    for ws in clients:
        asyncio.run_coroutine_threadsafe(_safe_ws_send(ws, payload), EVENT_LOOP)


async def _safe_ws_send(ws: WebSocket, payload: Dict):
    try:
        await ws.send_json(payload)
    except Exception:
        pass


async def worker_loop():
    while True:
        job_id = await JOB_QUEUE.get()
        job = JOBS.get(job_id)
        if not job or job.get("cancelled"):
            JOB_QUEUE.task_done()
            continue

        job["status"] = "processing"
        notify_ws(job)
        try:
            await run_ffmpeg_job(
                job=job,
                gpu_info=GPU_INFO,
                on_update=notify_ws,
                register_proc=lambda jid, p: JOB_PROCS.__setitem__(jid, p),
            )
        except Exception as exc:
            job["status"] = "failed"
            job["error"] = str(exc)
            notify_ws(job)
        finally:
            JOB_PROCS.pop(job_id, None)
            try:
                if os.path.exists(job["input_path"]):
                    os.remove(job["input_path"])
            except OSError:
                pass
            JOB_QUEUE.task_done()


@app.on_event("startup")
async def startup_event():
    global EVENT_LOOP
    EVENT_LOOP = asyncio.get_running_loop()
    asyncio.create_task(worker_loop())


@app.get("/", response_class=HTMLResponse)
async def serve_index():
    if not FRONTEND_HTML.exists():
        raise HTTPException(status_code=404, detail="frontend/index.html not found")
    return HTMLResponse(
        content=FRONTEND_HTML.read_text(encoding="utf-8"),
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


@app.get("/api/gpu-status")
async def gpu_status():
    return GPU_INFO


@app.post("/api/upload/init")
async def upload_init(payload: Dict = Body(...)):
    filename = Path(payload.get("filename", "video.mp4")).name
    total_size = int(payload.get("total_size", 0))
    if total_size <= 0:
        raise HTTPException(status_code=400, detail="Invalid file size")

    upload_id = uuid.uuid4().hex
    dest_path = UPLOAD_DIR / f"{upload_id}_{filename}"
    with open(dest_path, "wb"):
        pass

    UPLOADS[upload_id] = {
        "upload_id": upload_id,
        "filename": filename,
        "total_size": total_size,
        "path": str(dest_path),
        "cancelled": False,
    }
    return {"upload_id": upload_id}


@app.post("/api/upload/chunk/{upload_id}")
async def upload_chunk(
    upload_id: str,
    request: Request,
    offset: int = Query(..., ge=0),
):
    up = UPLOADS.get(upload_id)
    if not up:
        raise HTTPException(status_code=404, detail="Upload session not found")
    if up.get("cancelled"):
        raise HTTPException(status_code=499, detail="Upload cancelled")

    data = await request.body()
    if not data:
        raise HTTPException(status_code=400, detail="Empty chunk")

    def _pwrite():
        fd = os.open(up["path"], os.O_WRONLY | os.O_CREAT, 0o644)
        try:
            os.pwrite(fd, data, offset)
        finally:
            os.close(fd)

    await asyncio.to_thread(_pwrite)
    return {"ok": True, "bytes": len(data)}


@app.post("/api/upload/complete/{upload_id}")
async def upload_complete(upload_id: str, options: Dict = Body(default={})):
    up = UPLOADS.pop(upload_id, None)
    if not up:
        raise HTTPException(status_code=404, detail="Upload session not found")
    if up.get("cancelled") or not os.path.exists(up["path"]):
        raise HTTPException(status_code=400, detail="Upload was cancelled or missing")

    fmt = options.get("format", "mp4").lower()
    if fmt not in ("mp4", "mkv", "webm", "mov"):
        fmt = "mp4"

    stem = Path(up["filename"]).stem
    job_id = uuid.uuid4().hex[:12]
    out_filename = f"{stem}_gpu_{job_id[:6]}.{fmt}"
    out_path = OUTPUT_DIR / f"{job_id}_{out_filename}"

    JOBS[job_id] = {
        "job_id": job_id,
        "status": "queued",
        "progress": 0.0,
        "fps": "0",
        "speed": "0x",
        "eta": "Queued...",
        "input_path": up["path"],
        "output_path": str(out_path),
        "output_filename": out_filename,
        "options": options,
        "error": None,
        "cancelled": False,
    }
    await JOB_QUEUE.put(job_id)
    return {"job_id": job_id}


@app.post("/api/upload/cancel/{upload_id}")
async def upload_cancel(upload_id: str):
    up = UPLOADS.pop(upload_id, None)
    if up:
        up["cancelled"] = True
        try:
            if os.path.exists(up["path"]):
                os.remove(up["path"])
        except OSError:
            pass
    return {"cancelled": True}


@app.get("/api/job/{job_id}")
async def get_job(job_id: str):
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return {
        "job_id": job["job_id"],
        "status": job["status"],
        "progress": job["progress"],
        "fps": job["fps"],
        "speed": job["speed"],
        "eta": job["eta"],
        "output_filename": job.get("output_filename"),
        "error": job.get("error"),
    }


@app.post("/api/job/{job_id}/cancel")
async def cancel_job(job_id: str):
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    job["cancelled"] = True
    job["status"] = "cancelled"
    job["eta"] = "Cancelled"

    proc = JOB_PROCS.get(job_id)
    if proc and proc.poll() is None:
        try:
            proc.terminate()
            await asyncio.sleep(0.3)
            if proc.poll() is None:
                proc.kill()
        except Exception:
            pass

    for p in (job.get("input_path"), job.get("output_path")):
        try:
            if p and os.path.exists(p):
                os.remove(p)
        except OSError:
            pass

    notify_ws(job)
    return {"cancelled": True}


@app.websocket("/ws/progress/{job_id}")
async def ws_progress(websocket: WebSocket, job_id: str):
    await websocket.accept()
    WS_CLIENTS.setdefault(job_id, set()).add(websocket)
    try:
        if job_id in JOBS:
            job = JOBS[job_id]
            await websocket.send_json({
                "job_id": job_id,
                "status": job["status"],
                "progress": job["progress"],
                "fps": job["fps"],
                "speed": job["speed"],
                "eta": job["eta"],
                "output_filename": job.get("output_filename"),
                "error": job.get("error"),
            })
        while True:
            await asyncio.sleep(15)
    except WebSocketDisconnect:
        pass
    finally:
        WS_CLIENTS.get(job_id, set()).discard(websocket)


async def _delayed_cleanup(path: str, job_id: str):
    await asyncio.sleep(300)  # keep file 5 min after transfer for retries/range requests
    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError:
        pass
    JOBS.pop(job_id, None)


def _serve_output(job_id: str):
    job = JOBS.get(job_id)
    if not job or job["status"] != "completed":
        raise HTTPException(status_code=404, detail="Output not ready")
    out_path = job["output_path"]
    if not os.path.exists(out_path):
        raise HTTPException(status_code=404, detail="Output file missing")

    ext = Path(job["output_filename"]).suffix.lower()
    mime = MIME_MAP.get(ext, "video/mp4")

    return FastFileResponse(
        path=out_path,
        filename=job["output_filename"],
        media_type=mime,
        background=BackgroundTask(_delayed_cleanup, out_path, job_id),
    )


@app.get("/api/download/{job_id}")
async def download_output(job_id: str):
    return _serve_output(job_id)


@app.get("/api/download/{job_id}/{filename}")
async def download_output_named(job_id: str, filename: str):
    return _serve_output(job_id)
