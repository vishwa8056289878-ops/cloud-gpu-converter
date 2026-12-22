import os
import subprocess
import time


def main():
    print("1. Installing dependencies & FFmpeg NVENC...")
    subprocess.run(["pip", "install", "-q", "-r", "backend/requirements.txt"], check=True)
    if not os.path.exists("/usr/local/bin/ffmpeg_btbn"):
        subprocess.run(
            "wget -q https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-linux64-gpl.tar.xz -O /tmp/ff.tar.xz && "
            "tar -xf /tmp/ff.tar.xz -C /tmp && "
            "cp /tmp/ffmpeg-master-latest-linux64-gpl/bin/ffmpeg /usr/local/bin/ffmpeg && "
            "cp /tmp/ffmpeg-master-latest-linux64-gpl/bin/ffprobe /usr/local/bin/ffprobe && "
            "chmod +x /usr/local/bin/ffmpeg /usr/local/bin/ffprobe && "
            "touch /usr/local/bin/ffmpeg_btbn",
            shell=True,
            check=True,
        )

    if not os.path.exists("./cloudflared"):
        subprocess.run(
            "wget -q https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64 -O cloudflared && chmod +x cloudflared",
            shell=True,
            check=True,
        )

    print("2. Starting FastAPI CUDA Server...")
    server = subprocess.Popen(["uvicorn", "backend.main:app", "--host", "0.0.0.0", "--port", "8000"])
    time.sleep(3)

    print("3. Opening public HTTPS link for your Redmi 13 5G APK / EXE...")
    tunnel = subprocess.Popen(["./cloudflared", "tunnel", "--url", "http://localhost:8000"])
    try:
        tunnel.wait()
    except KeyboardInterrupt:
        server.terminate()
        tunnel.terminate()


if __name__ == "__main__":
    main()
