import asyncio
import os
import re
import shutil
import uuid
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import aiofiles
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse

WORK_DIR = Path("/content/work") if Path("/content").exists() else Path("./work")
WORK_DIR.mkdir(parents=True, exist_ok=True)
EST = ZoneInfo("America/New_York")

app = FastAPI(title="Cloud GPU Converter (T4 NVENC)")
JOBS: dict[str, dict] = {}


def now_est() -> str:
    return datetime.now(EST).strftime("%Y-%m-%d %I:%M:%S %p %Z")


async def get_duration_us(video_path: Path) -> int:
    proc = await asyncio.create_subprocess_exec(
        "ffprobe",
        "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(video_path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, _ = await proc.communicate()
    try:
        return int(float(out.decode().strip()) * 1_000_000)
    except Exception:
        return 0


def build_ffmpeg_cmd(
    in_path: Path,
    out_path: Path,
    codec: str,
    cq: int,
    preset: str,
    height: int,
    full_cuda: bool,
) -> list[str]:
    cmd = ["ffmpeg", "-y"]
    if full_cuda:
        cmd += ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"]
    else:
        cmd += ["-hwaccel", "auto"]

    cmd += ["-i", str(in_path)]

    if height > 0:
        if full_cuda:
            cmd += ["-vf", f"scale_cuda=-2:{height}:format=nv12"]
        else:
            cmd += ["-vf", f"scale=-2:{height},format=yuv420p"]

    cmd += [
        "-c:v", codec,
        "-preset", preset,
        "-tune", "hq",
        "-rc", "vbr",
        "-cq", str(cq),
        "-b:v", "0",
        "-c:a", "copy",
        "-movflags", "+faststart",
        "-progress", "pipe:1",
        "-nostats",
        str(out_path),
    ]
    return cmd


async def execute_ffmpeg(job: dict, cmd: list[str], total_us: int) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    speed_val = 1.0
    out_us = 0
    while True:
        line = await proc.stdout.readline()
        if not line:
            break
        text = line.decode(errors="ignore").strip()
        if text.startswith("out_time_us="):
            try:
                out_us = max(0, int(text.split("=", 1)[1]))
            except ValueError:
                pass
        elif text.startswith("speed="):
            m = re.search(r"([\d.]+)x", text)
            if m:
                speed_val = max(0.1, float(m.group(1)))
                job["speed"] = f"{speed_val:.1f}x"
        elif text == "progress=continue" and total_us > 0:
            pct = min(99.9, (out_us / total_us) * 100.0)
            rem_sec = max(0.0, ((total_us - out_us) / 1_000_000) / speed_val)
            job["progress"] = round(pct, 1)
            job["eta_sec"] = round(rem_sec, 1)

    _, err = await proc.communicate()
    return proc.returncode, err.decode(errors="ignore")


async def run_nvenc(job_id: str, codec: str, cq: int, preset: str, height: int):
    job = JOBS[job_id]
    in_path = Path(job["input"])
    out_path = Path(job["output"])
    job["status"] = "encoding"
    job["started_est"] = now_est()

    total_us = await get_duration_us(in_path)

    # Try full GPU NVDEC -> NVENC first
    cmd_gpu = build_ffmpeg_cmd(in_path, out_path, codec, cq, preset, height, full_cuda=True)
    rc, err = await execute_ffmpeg(job, cmd_gpu, total_us)

    # Automatic fallback (e.g. AV1 input on T4, or odd pixel format)
    if rc != 0:
        job["progress"] = 0.0
        cmd_fb = build_ffmpeg_cmd(in_path, out_path, codec, cq, preset, height, full_cuda=False)
        rc, err = await execute_ffmpeg(job, cmd_fb, total_us)

    if rc == 0 and out_path.exists():
        job["status"] = "done"
        job["progress"] = 100.0
        job["eta_sec"] = 0.0
        job["finished_est"] = now_est()
        job["output_mb"] = round(out_path.stat().st_size / (1024 * 1024), 2)
        # Remove raw upload to save Colab disk space
        if in_path.exists():
            in_path.unlink(missing_ok=True)
    else:
        job["status"] = "error"
        job["error"] = err[-1000:]


@app.get("/health")
async def health():
    return {"ok": True, "time_est": now_est()}


@app.post("/api/upload/init")
async def upload_init(request: Request):
    data = await request.json()
    filename = Path(data["filename"]).name
    size = int(data["size"])
    job_id = uuid.uuid4().hex[:10]
    job_dir = WORK_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    in_path = job_dir / f"in_{filename}"

    with open(in_path, "wb") as f:
        f.truncate(size)

    JOBS[job_id] = {
        "status": "uploading",
        "progress": 0.0,
        "eta_sec": None,
        "speed": "-",
        "started_est": now_est(),
        "finished_est": None,
        "input": str(in_path),
        "output": str(job_dir / f"t4_{Path(filename).stem}.mp4"),
        "output_mb": None,
        "error": None,
    }
    return {"job_id": job_id}


@app.put("/api/upload/chunk/{job_id}")
async def upload_chunk(job_id: str, offset: int, request: Request):
    if job_id not in JOBS:
        raise HTTPException(404, "Job not found")
    in_path = Path(JOBS[job_id]["input"])
    body = await request.body()
    async with aiofiles.open(in_path, "r+b") as f:
        await f.seek(offset)
        await f.write(body)
    return {"ok": True, "bytes": len(body)}


@app.post("/api/encode/{job_id}")
async def start_encode(
    job_id: str,
    codec: str = "h264_nvenc",
    cq: int = 23,
    preset: str = "p2",
    height: int = 0,
):
    if job_id not in JOBS:
        raise HTTPException(404, "Job not found")
    if codec not in ("h264_nvenc", "hevc_nvenc"):
        raise HTTPException(400, "Invalid codec")
    if preset not in ("p1", "p2", "p3", "p4", "p5"):
        preset = "p2"

    asyncio.create_task(run_nvenc(job_id, codec, cq, preset, height))
    return {"started": True}


@app.get("/api/status/{job_id}")
async def status(job_id: str):
    if job_id not in JOBS:
        raise HTTPException(404, "Job not found")
    return JOBS[job_id]


@app.get("/api/download/{job_id}")
async def download(job_id: str):
    if job_id not in JOBS or JOBS[job_id]["status"] != "done":
        raise HTTPException(404, "Output not ready")
    out_path = Path(JOBS[job_id]["output"])
    return FileResponse(out_path, filename=out_path.name, media_type="video/mp4")


@app.delete("/api/cleanup/{job_id}")
async def cleanup(job_id: str):
    job_dir = WORK_DIR / job_id
    if job_dir.exists():
        shutil.rmtree(job_dir, ignore_errors=True)
    JOBS.pop(job_id, None)
    return {"cleaned": True}


@app.get("/", response_class=HTMLResponse)
async def index():
    return """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="dark">
<title>Cloud T4 NVENC Converter</title>
<style>
  * { box-sizing: border-box; }
  body {
    margin: 0; padding: 18px; min-height: 100vh;
    font-family: system-ui, -apple-system, sans-serif;
    background: #060812; color: #f8fafc;
    display: flex; justify-content: center;
  }
  .wrap { width: 100%; max-width: 520px; }
  h2 { margin: 4px 0 6px; color: #00f5ff; }
  .sub { font-size: 13px; color: #94a3b8; margin-bottom: 14px; }
  .card {
    background: #11182b; border: 1px solid #22d3ee55;
    border-radius: 16px; padding: 16px;
    box-shadow: 0 0 24px #00f5ff1a;
  }
  label { display: block; font-size: 13px; color: #cbd5e1; margin-top: 12px; }
  input, select, button {
    width: 100%; padding: 12px; margin-top: 6px;
    border-radius: 10px; border: 1px solid #334155;
    background: #0b1020; color: #f8fafc; font-size: 15px;
  }
  button {
    margin-top: 16px; border: none; cursor: pointer;
    background: linear-gradient(90deg, #00f5ff, #38bdf8);
    color: #04121f; font-weight: 800; font-size: 16px;
  }
  button:disabled { opacity: 0.5; }
  progress { width: 100%; height: 18px; margin-top: 14px; accent-color: #00f5ff; }
  pre {
    background: #070b16; border: 1px solid #1e293b; border-radius: 10px;
    padding: 12px; margin-top: 12px; white-space: pre-wrap;
    font-size: 13px; color: #cbd5e1;
  }
  a.dl {
    display: none; text-align: center; margin-top: 12px; padding: 13px;
    border-radius: 10px; text-decoration: none; font-weight: 800;
    background: #22c55e; color: #052e16;
  }
</style>
</head>
<body>
<div class="wrap">
  <h2>Colab T4 GPU Converter</h2>
  <div class="sub">Parallel 5G Chunk Upload • CUDA NVDEC + NVENC • EST Time</div>
  <div class="card">
    <label>Select Video</label>
    <input type="file" id="file" accept="video/*">

    <label>Encoder Codec</label>
    <select id="codec">
      <option value="h264_nvenc">H.264 NVENC (Fastest / All Devices)</option>
      <option value="hevc_nvenc">HEVC H.265 NVENC (Smaller File)</option>
    </select>

    <label>Speed Preset</label>
    <select id="preset">
      <option value="p1">P1 — Fastest</option>
      <option value="p2" selected>P2 — Fast + High Quality (Recommended)</option>
      <option value="p4">P4 — Balanced</option>
    </select>

    <label>Resolution</label>
    <select id="height">
      <option value="0" selected>Keep Original</option>
      <option value="1080">1080p (Full HD)</option>
      <option value="720">720p (HD)</option>
    </select>

    <label>Quality (CQ: Lower = Better, 18-28)</label>
    <input type="number" id="cq" value="23" min="14" max="36">

    <button id="btn" onclick="start()">Upload & Encode on T4</button>
    <progress id="bar" value="0" max="100"></progress>
    <pre id="log">Ready.</pre>
    <a id="dl" class="dl">Download Encoded Video</a>
  </div>
</div>
<script>
async function start() {
  const f = document.getElementById('file').files[0];
  if (!f) return alert('Select a video file first');
  const btn = document.getElementById('btn');
  const log = document.getElementById('log');
  const bar = document.getElementById('bar');
  const dl = document.getElementById('dl');
  btn.disabled = true;
  dl.style.display = 'none';
  bar.value = 0;

  try {
    log.textContent = 'Initializing upload...';
    const initRes = await fetch('/api/upload/init', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({filename: f.name, size: f.size})
    });
    const {job_id} = await initRes.json();

    // 4 MB chunks, 3 parallel streams for fast 5G upload
    const CHUNK = 4 * 1024 * 1024;
    const offsets = [];
    for (let o = 0; o < f.size; o += CHUNK) offsets.push(o);

    let uploaded = 0;
    const t0 = performance.now();

    async function worker() {
      while (offsets.length) {
        const offset = offsets.shift();
        const slice = f.slice(offset, Math.min(offset + CHUNK, f.size));
        const res = await fetch(`/api/upload/chunk/${job_id}?offset=${offset}`, {
          method: 'PUT',
          body: slice
        });
        if (!res.ok) throw new Error('Chunk upload failed');
        uploaded += slice.size;
        const pct = Math.min(100, (uploaded / f.size) * 100);
        const mbps = (uploaded / (1024 * 1024)) / Math.max(0.1, (performance.now() - t0) / 1000);
        bar.value = pct;
        log.textContent = `Uploading: ${pct.toFixed(1)}% (${mbps.toFixed(1)} MB/s)`;
      }
    }
    await Promise.all([worker(), worker(), worker()]);

    const codec = document.getElementById('codec').value;
    const preset = document.getElementById('preset').value;
    const height = document.getElementById('height').value;
    const cq = document.getElementById('cq').value;

    await fetch(`/api/encode/${job_id}?codec=${codec}&preset=${preset}&height=${height}&cq=${cq}`, {
      method: 'POST'
    });

    while (true) {
      const s = await (await fetch(`/api/status/${job_id}`)).json();
      bar.value = s.progress || 0;
      log.textContent =
        `Status: ${s.status.toUpperCase()} | ${s.progress}% | Speed: ${s.speed}\n` +
        `ETA: ${s.eta_sec ?? '?'}s\n` +
        `Started: ${s.started_est}`;

      if (s.status === 'done') {
        log.textContent += `\nFinished: ${s.finished_est}\nOutput Size: ${s.output_mb} MB`;
        dl.href = `/api/download/${job_id}`;
        dl.style.display = 'block';
        break;
      }
      if (s.status === 'error') {
        log.textContent = 'Encode Error:\n' + s.error;
        break;
      }
      await new Promise(r => setTimeout(r, 800));
    }
  } catch (e) {
    log.textContent = 'Error: ' + e.message;
  } finally {
    btn.disabled = false;
  }
}
</script>
</body>
</html>"""
