#!/usr/bin/env bash
set -e

echo "=== Checking NVIDIA GPU ==="
nvidia-smi

echo "1. Installing/verifying Python packages..."
pip install -q -r requirements.txt

echo "2. Downloading FFmpeg with NVIDIA NVENC/CUVID..."
if ! command -v ffmpeg >/dev/null 2>&1 || ! ffmpeg -encoders 2>/dev/null | grep -q h264_nvenc; then
  wget -q -O /tmp/ff.tar.xz https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-linux64-gpl.tar.xz
  mkdir -p /tmp/ff_extract
  tar -xf /tmp/ff.tar.xz -C /tmp/ff_extract --strip-components=1
  cp -f /tmp/ff_extract/bin/ffmpeg /usr/local/bin/ffmpeg
  cp -f /tmp/ff_extract/bin/ffprobe /usr/local/bin/ffprobe
  chmod +x /usr/local/bin/ffmpeg /usr/local/bin/ffprobe
  rm -rf /tmp/ff.tar.xz /tmp/ff_extract
fi

echo "3. Starting Turbo FastAPI CUDA Server..."
pkill -f "uvicorn main:app" || true
nohup uvicorn main:app --host 0.0.0.0 --port 8000 >/tmp/uvicorn.log 2>&1 &

# Wait until FastAPI actually answers on localhost:8000
for i in $(seq 1 15); do
  if curl -fsS http://127.0.0.1:8000/health >/dev/null 2>&1; then
    echo "FastAPI is UP on port 8000!"
    break
  fi
  sleep 1
done

if ! curl -fsS http://127.0.0.1:8000/health >/dev/null 2>&1; then
  echo "FastAPI failed to start. Logs:"
  cat /tmp/uvicorn.log
  exit 1
fi

echo "4. Opening HTTPS Tunnel..."
if [ -n "${CF_TOKEN:-}" ]; then
  echo "Using Cloudflare Named Tunnel (CF_TOKEN)..."
  if ! command -v cloudflared >/dev/null 2>&1; then
    wget -q -O /usr/local/bin/cloudflared https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64
    chmod +x /usr/local/bin/cloudflared
  fi
  cloudflared tunnel run --token "$CF_TOKEN"
else
  echo "Using Pinggy HTTPS Tunnel (avoids Cloudflare 429 & LocalTunnel white-screen)..."
  ssh -p 443 -o StrictHostKeyChecking=no -o ServerAliveInterval=30 -R0:127.0.0.1:8000 a.pinggy.io
fi
