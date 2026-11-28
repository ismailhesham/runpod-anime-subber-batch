#!/usr/bin/env bash
# Start the batch tool on port 7860 (stops an older copy of itself first).
cd "$(dirname "$0")"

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
echo "READY (batch) - open RunPod Connect > HTTP Service on port 7860"
