#!/usr/bin/env bash
# Removes the optional systemd user service. Keeps data/ intact.
set -eu

DIR="$(cd "$(dirname "$0")" && pwd)"
if command -v systemctl >/dev/null 2>&1; then
  systemctl --user disable --now autoshorts.service 2>/dev/null || true
  rm -f "${HOME}/.config/systemd/user/autoshorts.service"
  systemctl --user daemon-reload
fi
echo "Service removed. Local data (if any) remains in ${DIR}/data"
