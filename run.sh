#!/usr/bin/env bash
# Start the batch tool on port 7860 (plus desktop noVNC on port 6080).
cd "$(dirname "$0")"

# تأكد من وجود ffsubsync لضبط توقيت الترجمة على حلقات الـ RAW تلقائياً
if ! python3 -c "import ffsubsync" >/dev/null 2>&1; then
  pip install -q "ffsubsync>=0.4.25" >/dev/null 2>&1 || true
fi

FORCE_KEYS=0
SKIP_KEYS=0
for arg in "$@"; do
  case "$arg" in
    --keys|--vault) FORCE_KEYS=1 ;;
    --no-vault) SKIP_KEYS=1 ;;
  esac
done

# سحب المفاتيح تلقائياً من Cloudflare Worker لو مش محفوظة لسه (أو لو اتمرّر --keys)
if [ "$SKIP_KEYS" -eq 0 ] && [ -f "$PWD/vault_cli.py" ]; then
  if [ "$FORCE_KEYS" -eq 1 ] || ! python3 "$PWD/vault_cli.py" --check >/dev/null 2>&1; then
    if [ -n "${CF_VAULT_USER:-}" ] && [ -n "${CF_VAULT_PASS:-}" ]; then
      python3 "$PWD/vault_cli.py" --pull || true
    elif [ -t 0 ]; then
      python3 "$PWD/vault_cli.py" --pull --allow-skip || true
    fi
  fi
fi

# تأكيد تشغيل سطح المكتب على بورت 6080 (noVNC + Chrome للرفع اليدوي لو الـ API وقف)
VNCPASS_FILE=/workspace/.vnc_login
if [ ! -s "$VNCPASS_FILE" ]; then (umask 077; python3 -c "import secrets;print(secrets.token_urlsafe(6))" > "$VNCPASS_FILE"); fi
VNC_PASS_VALUE=$(cat "$VNCPASS_FILE")
if command -v Xvfb >/dev/null 2>&1 && command -v websockify >/dev/null 2>&1; then
  if ! pgrep -f "websockify.*6080" >/dev/null 2>&1; then
    mkdir -p /root/.vnc /workspace/chrome_profile /workspace/outputs
    ln -sf /usr/share/novnc/vnc.html /usr/share/novnc/index.html 2>/dev/null || true
    x11vnc -storepasswd "$VNC_PASS_VALUE" /root/.vnc/passwd >/dev/null 2>&1 || true
    pgrep -f "Xvfb :99" >/dev/null 2>&1 || (nohup Xvfb :99 -screen 0 1280x800x24 >/dev/null 2>&1 < /dev/null &)
    sleep 1
    pgrep -f "fluxbox" >/dev/null 2>&1 || (DISPLAY=:99 nohup fluxbox >/dev/null 2>&1 < /dev/null &)
    pgrep -f "x11vnc.*5900" >/dev/null 2>&1 || (nohup x11vnc -display :99 -rfbauth /root/.vnc/passwd -listen 127.0.0.1 -rfbport 5900 -forever -shared >/dev/null 2>&1 < /dev/null &)
    (nohup websockify --web=/usr/share/novnc 0.0.0.0:6080 127.0.0.1:5900 >/dev/null 2>&1 < /dev/null &)
    if command -v google-chrome >/dev/null 2>&1 && ! pgrep -f "google-chrome" >/dev/null 2>&1; then
      (DISPLAY=:99 nohup google-chrome --no-sandbox --disable-dev-shm-usage --user-data-dir=/workspace/chrome_profile https://playmogo.com https://www.mp4upload.com https://uqload.cx https://upfiles.com file:///workspace/outputs >/dev/null 2>&1 < /dev/null &)
    fi
  fi
fi

pkill -f "python3 $PWD/app.py" 2>/dev/null || true
sleep 1
# باسورد الواجهة: بيتعمل مرة واحدة ويتحفظ هنا (مش في الريبو)
LOGIN=/workspace/.ui_login
if [ ! -s "$LOGIN" ]; then (umask 077; python3 -c "import secrets;print(secrets.token_urlsafe(12))" > "$LOGIN"); fi
UI_PASS_VALUE=$(cat "$LOGIN")
(UI_USER=admin UI_PASS="$UI_PASS_VALUE" GRADIO_SHARE=false PORT=7860 RUNPOD_OUTPUT_ROOT=/workspace/outputs nohup python3 "$PWD/app.py" > /workspace/app.log 2>&1 < /dev/null &)
sleep 8
tail -n 5 /workspace/app.log
echo "UI login: user=admin  password=$UI_PASS_VALUE  (محفوظ في $LOGIN)"
echo "noVNC Desktop (port 6080): password=$VNC_PASS_VALUE  (للرفع اليدوي من Chrome)"
echo "READY (batch) - open RunPod Connect > HTTP Service on port 7860 (or 6080 for Desktop Chrome)"
