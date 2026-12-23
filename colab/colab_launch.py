import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time

PORT = 8000
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(BASE_DIR)


def run_cmd(cmd):
    return subprocess.run(cmd, shell=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def ensure_tools():
    print("Checking dependencies and tunnel binaries...", flush=True)
    run_cmd("pip install -q -r backend/requirements.txt")

    if not shutil.which("sshpass"):
        run_cmd("apt-get -qq update && apt-get -qq install -y sshpass")

    if not shutil.which("bore"):
        run_cmd(
            "wget -qO /tmp/bore.tar.gz https://github.com/ekzhang/bore/releases/download/v0.5.2/bore-v0.5.2-x86_64-unknown-linux-musl.tar.gz "
            "&& tar -xzf /tmp/bore.tar.gz -C /usr/local/bin && chmod +x /usr/local/bin/bore"
        )

    if not shutil.which("cloudflared"):
        run_cmd(
            "wget -qO /usr/local/bin/cloudflared https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64 "
            "&& chmod +x /usr/local/bin/cloudflared"
        )


def wait_for_port(port, timeout=30):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                return True
        except OSError:
            time.sleep(0.5)
    return False


def start_uvicorn():
    run_cmd("pkill -f 'uvicorn backend.main:app' || true")
    time.sleep(1)

    log_file = open("/tmp/uvicorn.log", "w")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "backend.main:app", "--host", "0.0.0.0", "--port", str(PORT)],
        stdout=log_file,
        stderr=subprocess.STDOUT,
        cwd=BASE_DIR,
    )
    if not wait_for_port(PORT, timeout=30):
        print("FastAPI failed to start on port 8000! Log:", flush=True)
        with open("/tmp/uvicorn.log", "r") as f:
            print(f.read()[-1500:])
        sys.exit(1)
    print(f"FastAPI GPU Server running on port {PORT}", flush=True)
    return proc


def watch_tunnel(name, cmd, pattern, transform=None, ignore_substr=None):
    def _run():
        printed = set()
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        for line in iter(proc.stdout.readline, ""):
            match = re.search(pattern, line)
            if match:
                url = match.group(1).strip()
                if ignore_substr and ignore_substr in url:
                    continue
                if transform:
                    url = transform(url)
                if url not in printed:
                    printed.add(url)
                    print(f"\n✅ [{name}] READY:\n   {url}\n", flush=True)

    t = threading.Thread(target=_run, daemon=True)
    t.start()


def main():
    ensure_tools()
    server_proc = start_uvicorn()

    print("\nStarting tunnels (use Bore or Pinggy for Android APK & 5G)...\n", flush=True)

    # 1. Bore (Best for Android APK & Indian 5G, no 60-min timeout)
    watch_tunnel(
        "Bore - Best for APK & 5G",
        ["bore", "local", str(PORT), "--to", "bore.pub"],
        r"(bore\.pub:\d+)",
        transform=lambda u: f"http://{u}",
    )

    # 2. Pinggy (HTTPS, auto empty password, filters out dashboard.pinggy.io)
    watch_tunnel(
        "Pinggy - HTTPS Backup",
        [
            "sshpass", "-p", "",
            "ssh", "-T",
            "-o", "StrictHostKeyChecking=no",
            "-o", "UserKnownHostsFile=/dev/null",
            "-o", "ServerAliveInterval=30",
            "-p", "443",
            f"-R0:localhost:{PORT}",
            "a.pinggy.io",
        ],
        r"(https://[a-zA-Z0-9.-]+\.(?:run\.pinggy-free\.link|free\.pinggy\.net|pinggy\.link|pinggy\.io))",
        ignore_substr="dashboard.pinggy.io",
    )

    # 3. Cloudflare HTTP/2 (full .com URL)
    watch_tunnel(
        "Cloudflare - PC/Browser (Needs 1.1.1.1 DNS if blocked)",
        ["cloudflared", "tunnel", "--no-autoupdate", "--protocol", "http2", "--url", f"http://127.0.0.1:{PORT}"],
        r"(https://[a-z0-9-]+\.trycloudflare\.com)\b",
    )

    def shutdown(sig, frame):
        server_proc.terminate()
        sys.exit(0)

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)

    while server_proc.poll() is None:
        time.sleep(2)

    print("Server exited unexpectedly. Last logs:")
    with open("/tmp/uvicorn.log", "r") as f:
        print(f.read()[-1500:])


if __name__ == "__main__":
    main()
