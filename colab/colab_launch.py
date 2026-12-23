import os
import re
import subprocess
import sys
import time
import urllib.request


def wait_for_server(url: str = "http://127.0.0.1:8000/api/gpu-status", timeout: int = 30) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as r:
                if r.status == 200:
                    return True
        except Exception:
            time.sleep(0.5)
    return False


def print_colab_browser_link():
    try:
        from google.colab.output import eval_js
        proxy_url = eval_js("google.colab.kernel.proxyPort(8000)")
        if proxy_url:
            print("\n📱 CHROME DIRECT LINK (Works in phone Chrome signed into Google):")
            print(f"   {proxy_url}\n")
    except Exception:
        pass


def start_cloudflare():
    if not os.path.exists("./cloudflared"):
        print("Downloading Cloudflare Tunnel...")
        subprocess.run(
            "wget -q https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64 -O cloudflared && chmod +x cloudflared",
            shell=True,
            check=True,
        )

    proc = subprocess.Popen(
        ["./cloudflared", "tunnel", "--no-autoupdate", "--url", "http://127.0.0.1:8000"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )

    url = None
    registered = False
    deadline = time.time() + 25
    while time.time() < deadline and proc.poll() is None:
        line = proc.stdout.readline()
        if not line:
            continue
        if not url:
            m = re.search(r"https://[a-zA-Z0-9.-]+\.trycloudflare\.com", line)
            if m:
                url = m.group(0)
        if "Registered tunnel connection" in line:
            registered = True
        if url and registered:
            return proc, url

    if url:
        return proc, url

    try:
        proc.terminate()
    except Exception:
        pass
    return None, None


def start_pinggy_fallback():
    print("Cloudflare unavailable — switching to Pinggy HTTPS Tunnel...")
    proc = subprocess.Popen(
        [
            "ssh", "-T", "-o", "StrictHostKeyChecking=no", "-o", "ServerAliveInterval=30",
            "-p", "443", "-R0:127.0.0.1:8000", "a.pinggy.io",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )

    url = None
    deadline = time.time() + 25
    while time.time() < deadline and proc.poll() is None:
        line = proc.stdout.readline()
        if not line:
            continue
        m = re.search(r"https://[a-zA-Z0-9.-]+\.(?:pinggy\.(?:link|io|online)|a\.free\.pinggy\.link)", line)
        if m:
            url = m.group(0)
            return proc, url

    try:
        proc.terminate()
    except Exception:
        pass
    return None, None


def main():
    print("=== Checking NVIDIA GPU ===")
    subprocess.run(["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader"], check=False)

    print("\n1. Installing Python packages...")
    subprocess.run(
        [sys.executable, "-m", "pip", "install", "-q", "-U", "-r", "backend/requirements.txt"],
        check=True,
    )

    if not os.path.exists("/usr/local/bin/ffmpeg_btbn"):
        print("2. Installing FFmpeg with NVIDIA NVENC/CUVID...")
        subprocess.run(
            "wget -q https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-linux64-gpl.tar.xz -O /tmp/ff.tar.xz && "
            "tar -xf /tmp/ff.tar.xz -C /tmp && "
            "cp /tmp/ffmpeg-master-latest-linux64-gpl/bin/ffmpeg /usr/local/bin/ffmpeg && "
            "cp /tmp/ffmpeg-master-latest-linux64-gpl/bin/ffprobe /usr/local/bin/ffprobe && "
            "chmod +x /usr/local/bin/ffmpeg /usr/local/bin/ffprobe && "
            "rm -rf /tmp/ff.tar.xz /tmp/ffmpeg-master-latest-linux64-gpl && "
            "touch /usr/local/bin/ffmpeg_btbn",
            shell=True,
            check=True,
        )

    print("3. Starting FastAPI CUDA Server...")
    server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "backend.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
    )

    if not wait_for_server():
        print("❌ FastAPI failed to start on port 8000!")
        server.terminate()
        sys.exit(1)

    print("✅ FastAPI CUDA Server is READY!")
    print_colab_browser_link()

    print("4. Connecting Public Tunnel for your Redmi Note 13 5G...")
    tunnel_proc, public_url = start_cloudflare()
    if not public_url:
        tunnel_proc, public_url = start_pinggy_fallback()

    if public_url:
        print("\n" + "=" * 64)
        print("🚀 READY! Paste this URL into CUDA Forge APK (⚙ Settings) or Chrome:")
        print(f"   {public_url}")
        print("=" * 64 + "\n")
    else:
        print("⚠️ Public tunnel failed — use the Chrome Direct Link printed above.")

    try:
        while server.poll() is None:
            if tunnel_proc and tunnel_proc.stdout:
                line = tunnel_proc.stdout.readline()
                if not line and tunnel_proc.poll() is not None:
                    print("Tunnel dropped, reconnecting...")
                    tunnel_proc, new_url = start_cloudflare()
                    if not new_url:
                        tunnel_proc, new_url = start_pinggy_fallback()
                    if new_url:
                        print(f"\n🔄 NEW URL: {new_url}\n")
            else:
                time.sleep(2)
    except KeyboardInterrupt:
        if tunnel_proc:
            tunnel_proc.terminate()
        server.terminate()


if __name__ == "__main__":
    main()
