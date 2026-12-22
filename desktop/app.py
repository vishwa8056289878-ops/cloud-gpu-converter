import os
import json
import webview

CONFIG_PATH = os.path.join(os.path.expanduser("~"), ".cuda_forge_config.json")


def load_url():
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                return json.load(f).get("url", "")
        except Exception:
            pass
    return ""


class Api:
    def save_url(self, url: str):
        clean = url.strip().rstrip("/")
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump({"url": clean}, f)
        return clean


def main():
    api = Api()
    saved = load_url()
    if saved:
        webview.create_window("CUDA Forge — Cloud GPU Converter", saved, width=1080, height=780)
    else:
        html = """
        <html><body style="background:#090d16;color:#f1f5f9;font-family:sans-serif;display:flex;align-items:center;justify-content:center;height:100vh;margin:0;">
          <div style="background:#111827;padding:30px;border-radius:16px;width:420px;border:1px solid #1f2937;">
            <h2 style="color:#34d399;margin-top:0;">CUDA Forge Desktop</h2>
            <p style="color:#94a3b8;font-size:14px;">Paste your Google Colab / Cloud GPU URL:</p>
            <input id="u" placeholder="https://xxxx.trycloudflare.com" style="width:100%;padding:10px;border-radius:8px;border:1px solid #334155;background:#0f172a;color:#fff;margin-bottom:12px;" />
            <button onclick="go()" style="width:100%;padding:12px;border:none;border-radius:8px;background:#34d399;color:#020617;font-weight:bold;cursor:pointer;">Connect</button>
          </div>
          <script>
            async function go(){
              const url = await window.pywebview.api.save_url(document.getElementById('u').value);
              if(url) window.location.href = url;
            }
          </script>
        </body></html>
        """
        webview.create_window("CUDA Forge Setup", html=html, js_api=api, width=520, height=400)
    webview.start()


if __name__ == "__main__":
    main()
