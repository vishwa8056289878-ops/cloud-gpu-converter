import os
import re
import socket
import subprocess
import sys
import threading
import time

sys.stdout.reconfigure(line_buffering=True)


def wait_for_port(host: str = "127.0.0.1", port: int = 8000, timeout: int = 60) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection((host, port), timeout=1):
                return True
        except OSError:
            time.sleep(0.3)
    return False


def watch_stream(proc, pattern, label, found_urls):
    if not proc.stdout:
        return
    for line in iter(proc.stdout.readline, ""):
        m = re.search(pattern, line)
        if m:
            url = m.group(0)
            if url not in found_urls:
                found_urls.add(url)
                print(f"\n✅ [{label}] READY:\n   {url}\n", flush=True)


def ensure_ssh_key():
    ssh_dir = os.path.expanduser("~/.ssh")
    key_path = os.path.join(ssh_dir, "id_ed25519")
    if not os.path.exists(key_path):
        os.makedirs(ssh_dir, exist_ok=True)
        subprocess.run(
            ["ssh-keygen", "-t", "ed25519", "-N", "", "-f", key_path],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )


def main():
    # Clean up any leftover server/tunnels from an earlier Colab run
    subprocess.run("pkill -f 'uvicorn backend.main:app' || true", shell=True, stderr=subprocess.DEVNULL)
    subprocess.run("pkill -f 'cloudflared tunnel' || true", shell=True, stderr=subprocess.DEVNULL)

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

    if not wait_for_port("127.0.0.1", 8000, timeout=60):
        print("❌ FastAPI failed to bind port 8000!")
        server.terminate()
        sys.exit(1)

    print("✅ FastAPI CUDA Server is READY on port 8000!")
    ensure_ssh_key()
    found_urls = set()
    procs = [server]

    print("4. Starting public tunnels (use ANY link printed below)...")

    # Tunnel A: localhost.run (usually best on Jio/Indian ISPs & Redmi 5G)
    lhr = subprocess.Popen(
        [
            "ssh", "-T", "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=no",
            "-o", "UserKnownHostsFile=/dev/null",
            "-o", "ServerAliveInterval=30",
            "-R", "80:127.0.0.1:8000", "nokey@localhost.run",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    procs.append(lhr)
    threading.Thread(
        target=watch_stream,
        args=(lhr, r"https://[a-zA-Z0-9.-]+\.lhr\.life", "localhost.run - Fast Mobile/PC", found_urls),
        daemon=True,
    ).start()

    # Tunnel B: Pinggy backup
    pinggy = subprocess.Popen(
        [
            "ssh", "-T", "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=no",
            "-o", "UserKnownHostsFile=/dev/null",
            "-o", "ServerAliveInterval=30",
            "-p", "443", "-R0:127.0.0.1:8000", "a.pinggy.io",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    procs.append(pinggy)
    threading.Thread(
        target=watch_stream,
        args=(pinggy, r"https://[a-zA-Z0-9.-]+\.(?:a\.free\.pinggy\.link|pinggy\.(?:link|io|online))", "Pinggy Backup", found_urls),
        daemon=True,
    ).start()

    # Tunnel C: Cloudflare HTTP/2
    if not os.path.exists("./cloudflared"):
        subprocess.run(
            "wget -q https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64 -O cloudflared && chmod +x cloudflared",
            shell=True,
            check=False,
        )
    if os.path.exists("./cloudflared"):
        cf = subprocess.Popen(
            ["./cloudflared", "tunnel", "--no-autoupdate", "--protocol", "http2", "--url", "http://127.0.0.1:8000"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        procs.append(cf)
        threading.Thread(
            target=watch_stream,
            args=(cf, r"https://[a-zA-Z0-9.-]+\.trycloudflare\.com", "Cloudflare", found_urls),
            daemon=True,
        ).start()

    try:
        server.wait()
    except KeyboardInterrupt:
        for p in procs:
            try:
                p.terminate()
            except Exception:
                pass


if __name__ == "__main__":
    main()
