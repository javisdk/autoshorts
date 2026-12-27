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

if [[ "${DIR}" =~ [[:space:]%\"] ]]; then
  echo "Warning: Install path contains whitespace, %, or \"; systemd unit directives or EnvironmentFile=-${DIR}/.env may not load properly." >&2
fi

[ -x "${DIR}/.venv/bin/pip" ] || python3 -m venv "${DIR}/.venv"
"${DIR}/.venv/bin/pip" install -q --disable-pip-version-check -r "${DIR}/requirements.txt"

if ! command -v systemctl >/dev/null 2>&1; then
  echo "Virtualenv is ready. systemctl not found; start manually with:"
  echo "  \"${DIR}/.venv/bin/python\" -m app"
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
EnvironmentFile=-${DIR}/.env
Environment=PYTHONUNBUFFERED=1
NoNewPrivileges=true
UMask=0077
ExecStart="${DIR}/.venv/bin/python" -m app
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
UNIT

systemctl --user daemon-reload
systemctl --user enable --now autoshorts.service
systemctl --user restart autoshorts.service

if command -v curl >/dev/null 2>&1; then
  ENV_PORT=""
  ENV_PORT_SET=0
  ENV_HOST=""
  _strip_env_val() {
    local val="$1"
    val="${val#"${val%%[![:space:]]*}"}"
    if [[ "${val}" == \"* ]]; then
      local rest="${val#\"}" out="" ch esc=0 i=0
      for ((i = 0; i < ${#rest}; i++)); do
        ch="${rest:i:1}"
        if [ "${esc}" -eq 1 ]; then
          out+="${ch}"; esc=0
        elif [ "${ch}" = "\\" ]; then
          out+="${ch}"; esc=1
        elif [ "${ch}" = "\"" ]; then
          val="\"${out}\""
          break
        else
          out+="${ch}"
        fi
      done
    elif [[ "${val}" == \'* ]]; then
      local rest="${val#\'}"
      if [[ "${rest}" == *\'* ]]; then
        val="'${rest%%\'*}'"
      fi
    else
      val="${val%%#*}"
      val="${val%"${val##*[![:space:]]}"}"
    fi
    if [[ "${val}" == \"*\" ]]; then
      val="${val#\"}"; val="${val%\"}"
    elif [[ "${val}" == \'*\' ]]; then
      val="${val#\'}"; val="${val%\'}"
    fi
    printf '%s' "${val}"
  }
  if [ -f "${DIR}/.env" ]; then
    while IFS= read -r line || [ -n "${line}" ]; do
      line="${line%$'\r'}"
      line="${line#"${line%%[![:space:]]*}"}"
      case "${line}" in
        AUTOSHORTS_PORT=*)
          ENV_PORT="$(_strip_env_val "${line#AUTOSHORTS_PORT=}")"
          ENV_PORT="${ENV_PORT#"${ENV_PORT%%[![:space:]]*}"}"
          ENV_PORT="${ENV_PORT%"${ENV_PORT##*[![:space:]]}"}"
          ENV_PORT_SET=1
          ;;
        AUTOSHORTS_HOST=*)
          ENV_HOST="$(_strip_env_val "${line#AUTOSHORTS_HOST=}")"
          ENV_HOST="${ENV_HOST#"${ENV_HOST%%[![:space:]]*}"}"
          ENV_HOST="${ENV_HOST%"${ENV_HOST##*[![:space:]]}"}"
          ;;
      esac
    done < "${DIR}/.env"
  fi
  if [ "${ENV_PORT_SET}" -eq 1 ]; then
    HEALTH_PORT="${ENV_PORT:-8790}"
  else
    HEALTH_PORT="${PORT}"
  fi
  HEALTH_HOST="${ENV_HOST:-${HOST}}"
  if [ "${HEALTH_HOST}" = "0.0.0.0" ] || [ -z "${HEALTH_HOST}" ]; then
    HEALTH_HOST="127.0.0.1"
  elif [ "${HEALTH_HOST}" = "::" ] || [ "${HEALTH_HOST}" = "[::]" ]; then
    HEALTH_HOST="::1"
  fi
  if [[ "${HEALTH_HOST}" == \[*\] ]]; then
    HEALTH_URL="http://${HEALTH_HOST}:${HEALTH_PORT}/api/health"
  elif [[ "${HEALTH_HOST}" == *:* ]]; then
    HEALTH_URL="http://[${HEALTH_HOST}]:${HEALTH_PORT}/api/health"
  else
    HEALTH_URL="http://${HEALTH_HOST}:${HEALTH_PORT}/api/health"
  fi
  OK=0
  for _ in $(seq 1 10); do
    if curl -fsS "${HEALTH_URL}" >/dev/null 2>&1; then
      OK=1
      break
    fi
    sleep 1
  done
  if [ "${OK}" -eq 1 ]; then
    echo "AutoShorts running at http://localhost:${HEALTH_PORT}"
  else
    echo "Service did not respond yet. Check: journalctl --user -u autoshorts -n 50" >&2
    exit 1
  fi
fi
