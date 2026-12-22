import asyncio
import json
import os
import re
import subprocess
from dataclasses import dataclass
from typing import Awaitable, Callable, Dict, List, Optional


@dataclass
class ConvertOptions:
    output_format: str = "mp4"       # mp4, mkv, webm, mov
    video_codec: str = "h264"        # h264, hevc, av1
    preset: str = "p4"               # p1..p7
    rate_mode: str = "cq"            # cq or bitrate
    cq_value: int = 23               # 0..51
    bitrate: str = "5M"              # e.g. 5M, 8000k
    resolution: str = "original"     # original, 2160, 1080, 720, 480
    audio_mode: str = "auto"         # auto, copy, aac, opus
    hdr_to_sdr: bool = False


class GPUCapabilities:
    def __init__(self) -> None:
        self.gpu_name: str = "CPU Fallback"
        self.vram_total_mb: int = 0
        self.vram_used_mb: int = 0
        self.gpu_util: int = 0
        self.has_cuda: bool = False
        self.nvenc_encoders: List[str] = []
        self.filters: str = ""
        self.refresh()

    def refresh(self) -> Dict:
        # 1. Check nvidia-smi
        try:
            smi = subprocess.run(
                [
                    "nvidia-smi",
                    "--query-gpu=name,memory.total,memory.used,utilization.gpu",
                    "--format=csv,noheader,nounits",
                ],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if smi.returncode == 0 and smi.stdout.strip():
                line = smi.stdout.strip().splitlines()[0]
                parts = [p.strip() for p in line.split(",")]
                if len(parts) >= 4:
                    self.gpu_name = parts[0]
                    self.vram_total_mb = int(float(parts[1]))
                    self.vram_used_mb = int(float(parts[2]))
                    self.gpu_util = int(float(parts[3]))
                    self.has_cuda = True
        except Exception:
            self.has_cuda = False

        # 2. Check FFmpeg NVENC encoders & filters
        if not self.nvenc_encoders:
            try:
                enc = subprocess.run(
                    ["ffmpeg", "-hide_banner", "-encoders"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                found = []
                for codec in ("h264_nvenc", "hevc_nvenc", "av1_nvenc"):
                    if codec in enc.stdout:
                        found.append(codec)
                self.nvenc_encoders = found
            except Exception:
                self.nvenc_encoders = []

        if not self.filters:
            try:
                flt = subprocess.run(
                    ["ffmpeg", "-hide_banner", "-filters"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                self.filters = flt.stdout
            except Exception:
                self.filters = ""

        # Verify NVENC actually works on this GPU generation (e.g. T4 lacks AV1 NVENC)
        return self.to_dict()

    def supports_encoder(self, encoder: str) -> bool:
        if not self.has_cuda or encoder not in self.nvenc_encoders:
            return False
        # Quick 1-frame hardware test cached per encoder
        cache_attr = f"_tested_{encoder}"
        if hasattr(self, cache_attr):
            return getattr(self, cache_attr)
        try:
            test = subprocess.run(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "color=c=black:s=128x128:d=0.1",
                    "-c:v", encoder, "-f", "null", "-"
                ],
                capture_output=True,
                text=True,
                timeout=8,
            )
            ok = test.returncode == 0
        except Exception:
            ok = False
        setattr(self, cache_attr, ok)
        return ok

    def has_filter(self, name: str) -> bool:
        return name in self.filters

    def to_dict(self) -> Dict:
        return {
            "has_cuda": self.has_cuda,
            "gpu_name": self.gpu_name,
            "vram_total_mb": self.vram_total_mb,
            "vram_used_mb": self.vram_used_mb,
            "gpu_util": self.gpu_util,
            "nvenc_encoders": self.nvenc_encoders,
            "supports_h264_nvenc": self.supports_encoder("h264_nvenc") if self.has_cuda else False,
            "supports_hevc_nvenc": self.supports_encoder("hevc_nvenc") if self.has_cuda else False,
            "supports_av1_nvenc": self.supports_encoder("av1_nvenc") if self.has_cuda else False,
            "has_scale_cuda": self.has_filter("scale_cuda"),
            "has_scale_npp": self.has_filter("scale_npp"),
        }


def probe_media(input_path: str) -> Dict:
    cmd = [
        "ffprobe", "-v", "quiet",
        "-print_format", "json",
        "-show_format", "-show_streams",
        input_path,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    if res.returncode != 0:
        return {"duration": 0.0, "has_audio": False, "audio_codec": "", "is_hdr": False}

    data = json.loads(res.stdout or "{}")
    duration = float(data.get("format", {}).get("duration") or 0.0)
    has_audio = False
    audio_codec = ""
    is_hdr = False

    for stream in data.get("streams", []):
        stype = stream.get("codec_type")
        if stype == "video":
            if duration <= 0 and stream.get("duration"):
                duration = float(stream["duration"])
            transfer = (stream.get("color_transfer") or "").lower()
            if transfer in ("smpte2084", "arib-std-b67"):
                is_hdr = True
        elif stype == "audio" and not has_audio:
            has_audio = True
            audio_codec = (stream.get("codec_name") or "").lower()

    return {
        "duration": max(duration, 0.0),
        "has_audio": has_audio,
        "audio_codec": audio_codec,
        "is_hdr": is_hdr,
    }


def _map_preset_for_cpu(p: str) -> str:
    mapping = {
        "p1": "ultrafast",
        "p2": "superfast",
        "p3": "veryfast",
        "p4": "medium",
        "p5": "slow",
        "p6": "slower",
        "p7": "veryslow",
    }
    return mapping.get(p, "medium")


def build_ffmpeg_command(
    input_path: str,
    output_path: str,
    opts: ConvertOptions,
    gpu: GPUCapabilities,
    media_info: Dict,
) -> List[str]:
    fmt = opts.output_format.lower()
    req_codec = opts.video_codec.lower()

    # Enforce valid container + codec rules (prevents muxer crash!)
    if fmt == "webm":
        req_codec = "av1"

    # Choose hardware NVENC vs CPU fallback
    nvenc_map = {"h264": "h264_nvenc", "hevc": "hevc_nvenc", "av1": "av1_nvenc"}
    cpu_map = {"h264": "libx264", "hevc": "libx265", "av1": "libvpx-vp9"}

    target_nvenc = nvenc_map.get(req_codec, "h264_nvenc")
    use_nvenc = gpu.supports_encoder(target_nvenc)
    vcodec = target_nvenc if use_nvenc else cpu_map.get(req_codec, "libx264")

    cmd: List[str] = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "warning"]

    # Strict CUDA decode/filter/encode pipeline when using NVENC without CPU-only filters
    needs_cpu_tonemap = opts.hdr_to_sdr and media_info.get("is_hdr", False)
    use_full_cuda_pipe = use_nvenc and not needs_cpu_tonemap

    if use_full_cuda_pipe:
        cmd += ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"]
    elif gpu.has_cuda and not needs_cpu_tonemap:
        cmd += ["-hwaccel", "cuda"]

    # Muxer timestamp stability flags (prevents 64% muxer error on VFR/phone recordings)
    cmd += ["-fflags", "+genpts", "-i", input_path]

    # Map primary video + optional primary audio only; strip subtitles/timecode/data tracks
    cmd += ["-map", "0:v:0", "-map", "0:a:0?", "-sn", "-dn"]

    # Build video filter chain
    vf_parts: List[str] = []
    target_h = {"2160": 2160, "1080": 1080, "720": 720, "480": 480}.get(opts.resolution)

    if use_full_cuda_pipe:
        if gpu.has_filter("scale_cuda"):
            if target_h:
                vf_parts.append(f"scale_cuda=-2:{target_h}:format=nv12")
            else:
                vf_parts.append("scale_cuda=format=nv12")
        elif gpu.has_filter("scale_npp"):
            if target_h:
                vf_parts.append(f"scale_npp=-2:{target_h}:format=nv12")
            else:
                vf_parts.append("scale_npp=format=nv12")
        else:
            # Safe fallback if static build lacks CUDA scaler
            if target_h:
                vf_parts.append(f"hwdownload,format=nv12,scale=-2:{target_h},format=yuv420p,hwupload_cuda")
    else:
        if needs_cpu_tonemap and gpu.has_filter("tonemap") and gpu.has_filter("zscale"):
            vf_parts.append(
                "zscale=t=linear:npl=100,format=gbrpf32le,"
                "zscale=p=bt709,tonemap=tonemap=hable:desat=0,"
                "zscale=t=bt709:m=bt709:r=tv"
            )
        if target_h:
            vf_parts.append(f"scale=-2:{target_h}")
        vf_parts.append("format=yuv420p")

    if vf_parts:
        cmd += ["-vf", ",".join(vf_parts)]

    # Video encoder + rate control
    cmd += ["-c:v", vcodec]
    if use_nvenc:
        cmd += ["-preset", opts.preset]
        if opts.rate_mode == "bitrate":
            cmd += ["-rc", "vbr", "-b:v", opts.bitrate, "-maxrate", opts.bitrate, "-bufsize", "16M"]
        else:
            cmd += ["-rc", "vbr", "-cq", str(opts.cq_value), "-b:v", "0"]
    elif vcodec == "libvpx-vp9":
        cmd += ["-deadline", "realtime", "-cpu-used", "4", "-row-mt", "1"]
        if opts.rate_mode == "bitrate":
            cmd += ["-b:v", opts.bitrate]
        else:
            cmd += ["-crf", str(min(max(opts.cq_value, 15), 45)), "-b:v", "0"]
    else:
        cmd += ["-preset", _map_preset_for_cpu(opts.preset)]
        if opts.rate_mode == "bitrate":
            cmd += ["-b:v", opts.bitrate]
        else:
            cmd += ["-crf", str(opts.cq_value)]

    # Audio compatibility guard (fixes muxer crashes from incompatible audio copy)
    if media_info.get("has_audio"):
        src_acodec = media_info.get("audio_codec", "")
        mode = opts.audio_mode.lower()

        if fmt == "webm":
            # WebM strictly requires Opus or Vorbis
            if mode == "copy" and src_acodec in ("opus", "vorbis"):
                cmd += ["-c:a", "copy"]
            else:
                cmd += ["-c:a", "libopus", "-b:a", "128k"]
        elif fmt in ("mp4", "mov"):
            mp4_safe = {"aac", "mp3", "ac3", "eac3", "alac"}
            if mode == "copy" and src_acodec in mp4_safe:
                cmd += ["-c:a", "copy"]
            elif mode == "opus":
                cmd += ["-c:a", "libopus", "-b:a", "160k"]
            elif mode == "copy" and src_acodec not in mp4_safe:
                # Auto-rescue incompatible audio (e.g., vorbis/dts/pcm_s16le)
                cmd += ["-c:a", "aac", "-b:a", "192k"]
            else:
                cmd += ["-c:a", "aac", "-b:a", "192k"]
        else:  # mkv
            if mode == "copy":
                cmd += ["-c:a", "copy"]
            elif mode == "opus":
                cmd += ["-c:a", "libopus", "-b:a", "160k"]
            else:
                cmd += ["-c:a", "aac", "-b:a", "192k"]

    # Container muxer hardening
    cmd += ["-max_muxing_queue_size", "4096", "-avoid_negative_ts", "make_zero"]
    if fmt in ("mp4", "mov"):
        cmd += ["-movflags", "+faststart"]

    cmd += ["-progress", "pipe:1", "-nostats", output_path]
    return cmd


async def run_ffmpeg_job(
    cmd: List[str],
    duration: float,
    on_progress: Callable[[Dict], Awaitable[None]],
) -> None:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    stderr_lines: List[str] = []

    async def read_stderr():
        assert proc.stderr is not None
        while True:
            line = await proc.stderr.readline()
            if not line:
                break
            text = line.decode("utf-8", errors="replace").strip()
            if text:
                stderr_lines.append(text)
                if len(stderr_lines) > 40:
                    stderr_lines.pop(0)

    stderr_task = asyncio.create_task(read_stderr())

    fps = 0.0
    speed_str = "0.0x"
    out_time_sec = 0.0

    assert proc.stdout is not None
    while True:
        raw = await proc.stdout.readline()
        if not raw:
            break
        line = raw.decode("utf-8", errors="replace").strip()
        if "=" not in line:
            continue
        k, v = line.split("=", 1)

        if k == "fps":
            try:
                fps = float(v)
            except ValueError:
                pass
        elif k == "speed":
            speed_str = v.strip()
        elif k == "out_time_us":
            try:
                out_time_sec = int(v) / 1_000_000.0
            except ValueError:
                pass
        elif k == "out_time" and out_time_sec == 0.0:
            m = re.match(r"(\d+):(\d+):(\d+(?:\.\d+)?)", v)
            if m:
                out_time_sec = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
        elif k == "progress":
            pct = min(99.5, (out_time_sec / duration) * 100.0) if duration > 0 else 0.0
            eta_sec = 0
            try:
                spd = float(speed_str.replace("x", ""))
                if duration > 0 and spd > 0:
                    eta_sec = max(0, int((duration - out_time_sec) / spd))
            except ValueError:
                pass

            if v == "end":
                pct = 100.0
                eta_sec = 0

            await on_progress(
                {
                    "status": "processing",
                    "percent": round(pct, 1),
                    "fps": round(fps, 1),
                    "speed": speed_str,
                    "eta_seconds": eta_sec,
                }
            )

    await stderr_task
    rc = await proc.wait()
    if rc != 0:
        err_msg = " | ".join(stderr_lines[-5:]) if stderr_lines else f"FFmpeg exited with code {rc}"
        raise RuntimeError(err_msg)
