import asyncio
import json
import os
import re
import shutil
import subprocess
import time
from typing import Callable, Dict, Optional

CONTAINER_MAP = {
    "mp4": "mp4",
    "mkv": "matroska",
    "webm": "webm",
    "mov": "mov",
}

COMPATIBLE_AUDIO = {
    "mp4": {"aac", "mp3", "ac3", "eac3", "alac"},
    "mov": {"aac", "mp3", "ac3", "eac3", "alac", "pcm_s16le", "pcm_s24le"},
    "webm": {"opus", "vorbis"},
    "mkv": None,  # MKV accepts almost any audio codec
}


def detect_gpu_and_encoders() -> Dict:
    gpu_name = "CPU Fallback"
    vram_total = "N/A"
    gpu_available = False

    if shutil.which("nvidia-smi"):
        try:
            out = subprocess.check_output(
                ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader"],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=5,
            ).strip()
            if out:
                parts = [p.strip() for p in out.splitlines()[0].split(",")]
                gpu_name = parts[0]
                vram_total = parts[1] if len(parts) > 1 else "N/A"
                gpu_available = True
        except Exception:
            pass

    working_encoders = {}
    for enc, fallback in [
        ("h264_nvenc", "libx264"),
        ("hevc_nvenc", "libx265"),
        ("av1_nvenc", "libvpx-vp9"),
    ]:
        ok = False
        if gpu_available:
            try:
                res = subprocess.run(
                    [
                        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                        "-f", "lavfi", "-i", "color=c=black:s=256x256:d=0.1",
                        "-c:v", enc, "-f", "null", "-",
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=8,
                )
                ok = res.returncode == 0
            except Exception:
                ok = False
        working_encoders[enc] = enc if ok else fallback

    return {
        "gpu_available": gpu_available,
        "gpu_name": gpu_name,
        "vram_total": vram_total,
        "encoders": working_encoders,
    }


def probe_media(input_path: str) -> Dict:
    info = {
        "duration": 0.0,
        "width": 0,
        "height": 0,
        "pix_fmt": "yuv420p",
        "audio_codec": None,
        "has_audio": False,
    }
    try:
        out = subprocess.check_output(
            [
                "ffprobe", "-v", "quiet", "-print_format", "json",
                "-show_format", "-show_streams", input_path,
            ],
            text=True,
            timeout=20,
        )
        data = json.loads(out)
        fmt = data.get("format", {})
        dur_raw = fmt.get("duration")
        if dur_raw:
            info["duration"] = float(dur_raw)

        for s in data.get("streams", []):
            stype = s.get("codec_type")
            if stype == "video" and info["width"] == 0:
                info["width"] = int(s.get("width") or 0)
                info["height"] = int(s.get("height") or 0)
                info["pix_fmt"] = s.get("pix_fmt") or "yuv420p"
                if info["duration"] <= 0:
                    tag_dur = (s.get("tags") or {}).get("DURATION")
                    if tag_dur:
                        info["duration"] = parse_time_str(tag_dur)
            elif stype == "audio" and not info["has_audio"]:
                info["has_audio"] = True
                info["audio_codec"] = (s.get("codec_name") or "").lower()
    except Exception:
        pass
    return info


def parse_time_str(t_str: str) -> float:
    try:
        parts = t_str.strip().split(":")
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    except Exception:
        pass
    return 0.0


def format_eta(seconds: Optional[float]) -> str:
    if seconds is None or seconds < 0 or seconds > 86400 * 7:
        return "Calculating..."
    sec = int(round(seconds))
    if sec < 60:
        return f"{sec}s"
    mins, s = divmod(sec, 60)
    if mins < 60:
        return f"{mins}m {s:02d}s"
    hrs, m = divmod(mins, 60)
    return f"{hrs}h {m:02d}m"


def build_ffmpeg_cmd(
    input_path: str,
    output_path: str,
    options: Dict,
    gpu_info: Dict,
    probe: Dict,
) -> list:
    fmt = options.get("format", "mp4").lower()
    req_codec = options.get("codec", "hevc_nvenc")
    preset = options.get("preset", "p1")
    quality_mode = options.get("quality_mode", "cq")
    cq = int(options.get("cq", 24))
    bitrate = str(options.get("bitrate", "5M"))
    resolution = options.get("resolution", "original")
    audio_mode = options.get("audio_mode", "auto")
    hdr_to_sdr = bool(options.get("hdr_to_sdr", False))

    if fmt == "webm" and req_codec in ("h264_nvenc", "hevc_nvenc"):
        v_codec = gpu_info["encoders"].get("av1_nvenc", "libvpx-vp9")
    else:
        v_codec = gpu_info["encoders"].get(req_codec, req_codec)

    use_nvenc = v_codec.endswith("_nvenc") and gpu_info.get("gpu_available", False)
    is_10bit = "10" in probe.get("pix_fmt", "") or "p010" in probe.get("pix_fmt", "")

    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "warning", "-stats_period", "0.5"]

    target_h = None
    if resolution in ("2160p", "1080p", "720p", "480p"):
        target_h = int(resolution.replace("p", ""))
        if probe.get("height", 0) > 0 and target_h >= probe["height"]:
            target_h = None

    if use_nvenc and not hdr_to_sdr:
        cmd += ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda", "-extra_hw_frames", "8", "-threads", "2"]
    elif use_nvenc and hdr_to_sdr:
        cmd += ["-hwaccel", "cuda", "-threads", "2"]
    else:
        cmd += ["-threads", "0"]

    cmd += ["-i", input_path]

    # Video filters
    if hdr_to_sdr:
        vf_parts = [
            "zscale=t=linear:npl=100",
            "format=gbrpf32le",
            "zscale=p=bt709",
            "tonemap=tonemap=hable:desat=0",
            "zscale=t=bt709:m=bt709:r=tv",
        ]
        if target_h:
            vf_parts.append(f"scale=-2:{target_h}")
        vf_parts.append("format=nv12")
        if use_nvenc:
            vf_parts.append("hwupload_cuda")
        cmd += ["-vf", ",".join(vf_parts)]
    elif use_nvenc:
        if target_h:
            cmd += ["-vf", f"scale_cuda=w=-2:h={target_h}:interp_algo=bilinear:format=nv12"]
        elif is_10bit and v_codec == "h264_nvenc":
            cmd += ["-vf", "scale_cuda=format=nv12"]
    else:
        if target_h:
            cmd += ["-vf", f"scale=-2:{target_h},format=yuv420p"]
        else:
            cmd += ["-pix_fmt", "yuv420p"]

    # Map only video + first audio stream (fixes 64% timecode/subtitle muxer errors)
    cmd += ["-map", "0:v:0", "-map", "0:a:0?", "-sn", "-dn"]

    # Video codec & rate control
    cmd += ["-c:v", v_codec]
    if use_nvenc:
        cmd += ["-preset", preset, "-rc-lookahead", "0", "-spatial-aq", "0", "-temporal-aq", "0"]
        if quality_mode == "bitrate":
            cmd += ["-rc", "vbr", "-b:v", bitrate, "-maxrate", bitrate]
        else:
            cmd += ["-rc", "vbr", "-cq", str(cq), "-b:v", "0"]
        if v_codec == "hevc_nvenc" and fmt in ("mp4", "mov"):
            cmd += ["-tag:v", "hvc1"]
    elif v_codec in ("libx264", "libx265"):
        cmd += ["-preset", "veryfast"]
        if quality_mode == "bitrate":
            cmd += ["-b:v", bitrate]
        else:
            cmd += ["-crf", str(cq)]
    elif v_codec == "libvpx-vp9":
        cmd += ["-deadline", "realtime", "-cpu-used", "4"]
        if quality_mode == "bitrate":
            cmd += ["-b:v", bitrate]
        else:
            cmd += ["-crf", str(cq), "-b:v", "0"]

    # Audio handling (auto copies compatible tracks to avoid CPU bottleneck)
    if probe.get("has_audio"):
        src_audio = probe.get("audio_codec") or ""
        allowed = COMPATIBLE_AUDIO.get(fmt)
        if audio_mode == "copy" and (allowed is None or src_audio in allowed):
            cmd += ["-c:a", "copy"]
        elif audio_mode == "auto":
            if allowed is None or src_audio in allowed:
                cmd += ["-c:a", "copy"]
            elif fmt == "webm":
                cmd += ["-c:a", "libopus", "-b:a", "128k"]
            else:
                cmd += ["-c:a", "aac", "-b:a", "192k"]
        elif audio_mode == "opus" or fmt == "webm":
            cmd += ["-c:a", "libopus", "-b:a", "128k"]
        else:
            cmd += ["-c:a", "aac", "-b:a", "192k"]

    # Muxer stability flags (prevents mid-stream 64% muxer stalls)
    cmd += [
        "-fflags", "+genpts",
        "-max_muxing_queue_size", "4096",
        "-avoid_negative_ts", "make_zero",
    ]
    if fmt in ("mp4", "mov"):
        cmd += ["-movflags", "+faststart"]

    cmd += ["-progress", "pipe:1", "-nostats", output_path]
    return cmd


async def run_ffmpeg_job(
    job: Dict,
    gpu_info: Dict,
    on_update: Callable[[Dict], None],
    register_proc: Callable[[str, subprocess.Popen], None],
):
    input_path = job["input_path"]
    output_path = job["output_path"]
    options = job["options"]

    probe = await asyncio.to_thread(probe_media, input_path)
    duration = probe.get("duration", 0.0)
    cmd = build_ffmpeg_cmd(input_path, output_path, options, gpu_info, probe)

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )
    register_proc(job["job_id"], proc)

    start_wall = time.monotonic()
    smoothed_eta: Optional[float] = None
    cur_fps = "0"
    cur_speed = "0x"
    cur_out_sec = 0.0

    def _read_progress():
        nonlocal smoothed_eta, cur_fps, cur_speed, cur_out_sec
        assert proc.stdout is not None
        for raw_line in iter(proc.stdout.readline, ""):
            if job.get("cancelled"):
                break
            line = raw_line.strip()
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip()

            if k == "fps":
                cur_fps = v
            elif k == "speed":
                cur_speed = v
            elif k == "out_time_us" and v.isdigit():
                cur_out_sec = int(v) / 1_000_000.0
            elif k == "out_time_ms" and v.isdigit():
                cur_out_sec = int(v) / 1_000_000.0
            elif k == "out_time" and ":" in v:
                cur_out_sec = parse_time_str(v)
            elif k == "progress":
                pct = 0.0
                if duration > 0:
                    pct = min(99.5, max(0.0, (cur_out_sec / duration) * 100.0))

                # Compute ETA from speed or wall clock
                raw_eta: Optional[float] = None
                if duration > 0 and cur_out_sec > 0.5:
                    remaining_media = max(0.0, duration - cur_out_sec)
                    spd_match = re.match(r"([0-9.]+)x", cur_speed)
                    spd_val = float(spd_match.group(1)) if spd_match else 0.0
                    if spd_val > 0.05:
                        raw_eta = remaining_media / spd_val
                    else:
                        elapsed = max(0.1, time.monotonic() - start_wall)
                        rate = cur_out_sec / elapsed
                        if rate > 0.01:
                            raw_eta = remaining_media / rate

                if raw_eta is not None:
                    smoothed_eta = raw_eta if smoothed_eta is None else (0.7 * smoothed_eta + 0.3 * raw_eta)

                job["progress"] = round(pct, 1)
                job["fps"] = cur_fps
                job["speed"] = cur_speed
                job["eta"] = format_eta(smoothed_eta)
                on_update(job)

                if v == "end":
                    break

    await asyncio.to_thread(_read_progress)
    stderr_out = proc.stderr.read() if proc.stderr else ""
    ret = await asyncio.to_thread(proc.wait)

    if job.get("cancelled"):
        job["status"] = "cancelled"
        job["eta"] = "Cancelled"
    elif ret == 0 and os.path.exists(output_path) and os.path.getsize(output_path) > 0:
        job["status"] = "completed"
        job["progress"] = 100.0
        job["eta"] = "Done"
    else:
        job["status"] = "failed"
        err_tail = (stderr_out or "").strip().splitlines()[-4:]
        job["error"] = " | ".join(err_tail) if err_tail else f"FFmpeg exited with code {ret}"
        job["eta"] = "Failed"

    on_update(job)
