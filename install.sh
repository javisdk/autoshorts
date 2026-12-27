#!/usr/bin/env bash
# Optional Linux systemd user-service installer for AutoShorts.
# Creates .venv, installs requirements.txt, and enables autoshorts.service.
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
PORT="${AUTOSHORTS_PORT:-8790}"
HOST="${AUTOSHORTS_HOST:-127.0.0.1}"
UNIT="${HOME}/.config/systemd/user/autoshorts.service"

if ! command -v python3 >/dev/null 2>&1; then
  echo "Error: python3 is required." >&2
  exit 1
fi

if ! command -v ffprobe >/dev/null 2>&1 || ! command -v ffmpeg >/dev/null 2>&1; then
  echo "Warning: ffmpeg/ffprobe not found. Duration detection and thumbnails require ffmpeg."
fi

[ -d "${DIR}/.venv" ] || python3 -m venv "${DIR}/.venv"
"${DIR}/.venv/bin/pip" install -q --disable-pip-version-check -r "${DIR}/requirements.txt"

if ! command -v systemctl >/dev/null 2>&1; then
  echo "Virtualenv is ready. systemctl not found; start manually with:"
  echo "  ${DIR}/.venv/bin/python -m app"
  exit 0
fi

mkdir -p "$(dirname "${UNIT}")"
cat > "${UNIT}" <<UNIT
[Unit]
Description=AutoShorts - local short-video publisher (YouTube, TikTok, Instagram, Facebook)
After=network-online.target
Wants=network-online.target

[Service]
WorkingDirectory=${DIR}
Environment=AUTOSHORTS_HOST=${HOST}
Environment=AUTOSHORTS_PORT=${PORT}
Environment=PYTHONUNBUFFERED=1
NoNewPrivileges=true
UMask=0077
ExecStart=${DIR}/.venv/bin/python -m app
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
UNIT

systemctl --user daemon-reload
systemctl --user enable --now autoshorts.service
systemctl --user restart autoshorts.service

if command -v curl >/dev/null 2>&1; then
  sleep 2
  if curl -fsS "http://127.0.0.1:${PORT}/api/health" >/dev/null; then
    echo "AutoShorts running at http://localhost:${PORT}"
  else
    echo "Service did not respond yet. Check: journalctl --user -u autoshorts -n 50" >&2
    exit 1
  fi
fi
