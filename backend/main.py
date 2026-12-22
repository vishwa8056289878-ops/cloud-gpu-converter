import asyncio
import os
import shutil
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Dict, Set

from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse

from backend.ffmpeg_worker import ConvertOptions, GPUCapabilities, build_ffmpeg_command, probe_media, run_ffmpeg_job

BASE_DIR = Path(__file__).resolve().parent.parent
FRONTEND_HTML = BASE_DIR / "frontend" / "index.html"
WORK_DIR = Path("/tmp/gpu_converter_jobs")
WORK_DIR.mkdir(parents=True, exist_ok=True)

gpu_caps = GPUCapabilities()
jobs: Dict[str, Dict] = {}
uploads: Dict[str, Dict] = {}
ws_clients: Dict[str, Set[WebSocket]] = {}
job_queue: asyncio.Queue = asyncio.Queue()


async def broadcast_job(job_id: str, payload: Dict):
    jobs[job_id].update(payload)
    clients = list(ws_clients.get(job_id, set()))
    for ws in clients:
        try:
            await ws.send_json(jobs[job_id])
        except Exception:
            ws_clients.get(job_id, set()).discard(ws)


async def queue_worker():
    while True:
        job_id = await job_queue.get()
        job = jobs.get(job_id)
        if not job:
            job_queue.task_done()
            continue

        input_path = job["input_path"]
        output_path = job["output_path"]
        opts: ConvertOptions = job["options"]

        try:
            await broadcast_job(job_id, {"status": "probing", "percent": 0.0})
            media_info = await asyncio.to_thread(probe_media, input_path)
            cmd = build_ffmpeg_command(input_path, output_path, opts, gpu_caps, media_info)

            await broadcast_job(
                job_id,
                {
                    "status": "processing",
                    "encoder_used": next((cmd[i + 1] for i, x in enumerate(cmd) if x == "-c:v"), "unknown"),
                },
            )

            async def progress_cb(data: Dict):
                await broadcast_job(job_id, data)

            await run_ffmpeg_job(cmd, media_info["duration"], progress_cb)

            # Remove source immediately to save cloud disk space
            if os.path.exists(input_path):
                os.remove(input_path)

            await broadcast_job(
                job_id,
                {
                    "status": "completed",
                    "percent": 100.0,
                    "eta_seconds": 0,
                    "download_url": f"/api/download/{job_id}",
                },
            )
        except Exception as exc:
            if os.path.exists(input_path):
                os.remove(input_path)
            if os.path.exists(output_path):
                os.remove(output_path)
            await broadcast_job(job_id, {"status": "failed", "error": str(exc)})
        finally:
            job_queue.task_done()


async def cleanup_stale_files():
    while True:
        await asyncio.sleep(900)
        now = time.time()
        for item in WORK_DIR.iterdir():
            try:
                if now - item.stat().st_mtime > 3600:
                    if item.is_dir():
                        shutil.rmtree(item, ignore_errors=True)
                    else:
                        item.unlink(missing_ok=True)
            except Exception:
                pass


@asynccontextmanager
async def lifespan(_: FastAPI):
    worker_task = asyncio.create_task(queue_worker())
    cleanup_task = asyncio.create_task(cleanup_stale_files())
    yield
    worker_task.cancel()
    cleanup_task.cancel()


app = FastAPI(title="Cloud GPU Video Converter", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/", response_class=HTMLResponse)
async def serve_frontend():
    if FRONTEND_HTML.exists():
        return HTMLResponse(FRONTEND_HTML.read_text(encoding="utf-8"))
    return HTMLResponse("<h1>Frontend not found</h1>", status_code=404)


@app.get("/api/gpu-status")
async def get_gpu_status():
    return gpu_caps.refresh()


@app.post("/api/upload/init")
async def init_upload(filename: str = Form(...), total_size: int = Form(...)):
    upload_id = uuid.uuid4().hex
    safe_name = os.path.basename(filename) or "video.mp4"
    temp_path = WORK_DIR / f"upload_{upload_id}_{safe_name}"
    temp_path.touch()
    uploads[upload_id] = {
        "filename": safe_name,
        "path": str(temp_path),
        "total_size": total_size,
        "received": 0,
    }
    return {"upload_id": upload_id}


@app.post("/api/upload/chunk/{upload_id}")
async def upload_chunk(upload_id: str, chunk: UploadFile = File(...)):
    info = uploads.get(upload_id)
    if not info:
        raise HTTPException(status_code=404, detail="Upload session not found")
    data = await chunk.read()
    with open(info["path"], "ab") as f:
        f.write(data)
    info["received"] += len(data)
    return {"received": info["received"]}


@app.post("/api/upload/complete/{upload_id}")
async def complete_upload(
    upload_id: str,
    output_format: str = Form("mp4"),
    video_codec: str = Form("h264"),
    preset: str = Form("p4"),
    rate_mode: str = Form("cq"),
    cq_value: int = Form(23),
    bitrate: str = Form("5M"),
    resolution: str = Form("original"),
    audio_mode: str = Form("auto"),
    hdr_to_sdr: bool = Form(False),
):
    info = uploads.pop(upload_id, None)
    if not info:
        raise HTTPException(status_code=404, detail="Upload session not found")

    job_id = uuid.uuid4().hex[:12]
    stem = Path(info["filename"]).stem
    ext = output_format.lower().strip(".")
    out_filename = f"{stem}_gpu.{ext}"
    output_path = str(WORK_DIR / f"out_{job_id}_{out_filename}")

    opts = ConvertOptions(
        output_format=ext,
        video_codec=video_codec,
        preset=preset,
        rate_mode=rate_mode,
        cq_value=cq_value,
        bitrate=bitrate,
        resolution=resolution,
        audio_mode=audio_mode,
        hdr_to_sdr=hdr_to_sdr,
    )

    jobs[job_id] = {
        "job_id": job_id,
        "filename": out_filename,
        "status": "queued",
        "percent": 0.0,
        "fps": 0.0,
        "speed": "0.0x",
        "eta_seconds": 0,
        "input_path": info["path"],
        "output_path": output_path,
        "options": opts,
        "download_url": None,
        "error": None,
    }

    await job_queue.put(job_id)
    return {"job_id": job_id}


@app.get("/api/job/{job_id}")
async def get_job_status(job_id: str):
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return {k: v for k, v in job.items() if k not in ("input_path", "output_path", "options")}


@app.websocket("/ws/progress/{job_id}")
async def ws_progress(websocket: WebSocket, job_id: str):
    await websocket.accept()
    ws_clients.setdefault(job_id, set()).add(websocket)
    try:
        if job_id in jobs:
            safe_state = {k: v for k, v in jobs[job_id].items() if k not in ("input_path", "output_path", "options")}
            await websocket.send_json(safe_state)
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        ws_clients.get(job_id, set()).discard(websocket)


def _delete_file(path: str):
    try:
        if os.path.exists(path):
            os.remove(path)
    except Exception:
        pass


@app.get("/api/download/{job_id}")
async def download_result(job_id: str, background_tasks: BackgroundTasks):
    job = jobs.get(job_id)
    if not job or not os.path.exists(job["output_path"]):
        raise HTTPException(status_code=404, detail="Converted file not found or already cleaned up")

    out_path = job["output_path"]
    filename = job["filename"]
    background_tasks.add_task(_delete_file, out_path)
    return FileResponse(path=out_path, filename=filename, media_type="application/octet-stream")
