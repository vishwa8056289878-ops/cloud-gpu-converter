import os
import subprocess
import sys
import time


def main():
    print("=== Checking NVIDIA GPU ===")
    subprocess.run(["nvidia-smi"], check=False)

    print("\n1. Installing/verifying Python packages...")
    subprocess.run(
        [sys.executable, "-m", "pip", "install", "-q", "-U", "-r", "backend/requirements.txt"],
        check=True,
    )

    if not os.path.exists("/usr/local/bin/ffmpeg_btbn"):
        print("2. Downloading FFmpeg with NVIDIA NVENC/CUVID...")
        subprocess.run(
            "wget --progress=dot:giga https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-linux64-gpl.tar.xz -O /tmp/ff.tar.xz && "
            "tar -xf /tmp/ff.tar.xz -C /tmp && "
            "cp /tmp/ffmpeg-master-latest-linux64-gpl/bin/ffmpeg /usr/local/bin/ffmpeg && "
            "cp /tmp/ffmpeg-master-latest-linux64-gpl/bin/ffprobe /usr/local/bin/ffprobe && "
            "chmod +x /usr/local/bin/ffmpeg /usr/local/bin/ffprobe && "
            "rm -rf /tmp/ff.tar.xz /tmp/ffmpeg-master-latest-linux64-gpl && "
            "touch /usr/local/bin/ffmpeg_btbn",
            shell=True,
            check=True,
        )

    if not os.path.exists("./cloudflared"):
        print("3. Downloading Cloudflare Tunnel...")
        subprocess.run(
            "wget -q https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64 -O cloudflared && chmod +x cloudflared",
            shell=True,
            check=True,
        )

    print("4. Starting Turbo FastAPI CUDA Server...")
    server = subprocess.Popen(
        [
            sys.executable, "-m", "uvicorn", "backend.main:app",
            "--host", "0.0.0.0", "--port", "8000",
            "--http", "httptools", "--no-access-log",
        ]
    )
    time.sleep(3)

    print("5. Opening HTTP/2 Tunnel (copy the https://....trycloudflare.com link below):")
    tunnel = subprocess.Popen(
        ["./cloudflared", "tunnel", "--protocol", "http2", "--url", "http://localhost:8000"]
    )
    try:
        tunnel.wait()
    except KeyboardInterrupt:
        server.terminate()
        tunnel.terminate()


if __name__ == "__main__":
    main()
