#!/usr/bin/env bash
# Install shoppi as a systemd service, plus the nightly backup timer.
#
#   ./scripts/install_service.sh
#
# Run it from the Python environment the app uses (conda activate shoppi, or
# source .venv/bin/activate), or point SHOPPI_PYTHON at that interpreter.
# The service runs as the current user from this checkout, inside a sandbox
# (deploy/shoppi-hardening.conf) that lets it see only this folder, its Python
# environment and its data. Safe to run again after changing the unit files.
# Uses sudo.
#
#   SHOPPI_NO_HARDENING=1 ./scripts/install_service.sh    # install without the sandbox
set -euo pipefail

APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
PYTHON="${SHOPPI_PYTHON:-$(command -v python || true)}"
RUN_AS="$(id -un)"
# The port the unit itself sets, not whatever SHOPPI_PORT happens to be in this shell.
PORT="$(sed -n 's/^Environment=SHOPPI_PORT=//p' "$APP_DIR/deploy/shoppi.service" | tail -n 1)"
PORT="${PORT:-8000}"
DROPIN_DIR=/etc/systemd/system/shoppi.service.d

if [ -z "$PYTHON" ] || ! "$PYTHON" -c "import shoppi, uvicorn" >/dev/null 2>&1; then
  echo "No Python with shoppi installed found ('${PYTHON:-python}')." >&2
  echo "Activate the app's environment first, or set SHOPPI_PYTHON=/path/to/python." >&2
  exit 1
fi
if ! command -v curl >/dev/null 2>&1; then
  echo "curl is needed to check that the service came up. Install it and run this again." >&2
  exit 1
fi
PYTHON="$(cd "$(dirname "$PYTHON")" && pwd)/$(basename "$PYTHON")"   # absolute, for systemd
# Everything the interpreter loads from: the environment, and the installation a venv points back to.
PYTHON_PATHS="$("$PYTHON" -c 'import sys; print(" ".join(dict.fromkeys([sys.prefix, sys.base_prefix])))')"
DATA_DIR="$APP_DIR/data"

# The web app must not be able to read the schema owner's database URL, and nobody
# else on this machine should be able to read either file.
"$APP_DIR/scripts/split_env.sh"
mkdir -p "$DATA_DIR/uploads"
chmod 700 "$DATA_DIR"

fill() {
  sed -e "s|@USER@|$RUN_AS|g" -e "s|@APP_DIR@|$APP_DIR|g" -e "s|@PYTHON@|$PYTHON|g" \
      -e "s|@PYTHON_PATHS@|$PYTHON_PATHS|g" -e "s|@DATA_DIR@|$DATA_DIR|g" "$1"
}

for unit in shoppi.service shoppi-backup.service shoppi-backup.timer; do
  fill "$APP_DIR/deploy/$unit" | sudo tee "/etc/systemd/system/$unit" >/dev/null
done
if [ -z "${SHOPPI_NO_HARDENING:-}" ]; then
  sudo mkdir -p "$DROPIN_DIR"
  fill "$APP_DIR/deploy/shoppi-hardening.conf" | sudo tee "$DROPIN_DIR/hardening.conf" >/dev/null
else
  sudo rm -f "$DROPIN_DIR/hardening.conf"
fi
sudo systemctl daemon-reload
sudo systemctl enable shoppi.service shoppi-backup.timer
sudo systemctl start shoppi-backup.timer
sudo systemctl restart shoppi.service

up() {
  for _ in $(seq 1 30); do
    if curl -fsS -o /dev/null "http://127.0.0.1:${PORT}/api/health"; then return 0; fi
    sleep 1
  done
  return 1
}

if up; then
  echo "Installed: shoppi.service (user $RUN_AS, $PYTHON) and shoppi-backup.timer."
  if [ -z "${SHOPPI_NO_HARDENING:-}" ]; then echo "Sandbox: $DROPIN_DIR/hardening.conf (check it with: systemd-analyze security shoppi)"; fi
  echo "Logs: journalctl -u shoppi -f"
  exit 0
fi

echo "shoppi did not answer on 127.0.0.1:${PORT} within 30s. Last log lines:" >&2
sudo journalctl -u shoppi -n 25 --no-pager >&2 || true
if [ -z "${SHOPPI_NO_HARDENING:-}" ] && [ -f "$DROPIN_DIR/hardening.conf" ]; then
  # Was it the sandbox? Try once without it, so the shop isn't left without its app.
  echo >&2
  echo "Retrying WITHOUT the sandbox, to see whether the sandbox is the cause..." >&2
  sudo rm -f "$DROPIN_DIR/hardening.conf"
  sudo systemctl daemon-reload
  sudo systemctl restart shoppi.service
  if up; then
    echo >&2
    echo "WARNING: shoppi is running, but WITHOUT the sandbox: it only starts without it." >&2
    echo "Without the sandbox the service can read .env.migrate (the schema owner's database URL)" >&2
    echo "and the rest of your home directory. The log lines above say what the sandbox blocked." >&2
    echo "Fix that (or adjust deploy/shoppi-hardening.conf), then run this script again." >&2
    exit 1
  fi
  # It doesn't start either way, so the sandbox wasn't the problem: put it back, so the
  # service is protected once whatever is wrong (database down? bad .env?) is fixed.
  fill "$APP_DIR/deploy/shoppi-hardening.conf" | sudo tee "$DROPIN_DIR/hardening.conf" >/dev/null
  sudo systemctl daemon-reload
  sudo systemctl restart shoppi.service || true
  echo "The service does not start with or without the sandbox, so the sandbox has been left in place." >&2
fi
echo "shoppi is not running. See: journalctl -u shoppi -n 50" >&2
exit 1
