#!/usr/bin/env bash
set -euo pipefail
[[ $EUID != 0 ]] || exit 1
cd "$(dirname "$0")"
venv="$HOME/.local/share/ornith/personal-venv"
/usr/bin/python3 -m venv "$venv"
"$venv/bin/python" -m pip install -r personal-requirements.txt
mkdir -p "$HOME/.config/systemd/user/ornith.service.d"
cat > "$HOME/.config/systemd/user/ornith.service.d/personal.conf" <<'UNIT'
[Service]
ExecStart=
ExecStart=%h/.local/share/ornith/personal-venv/bin/python %h/.local/share/ornith/worker.py
UNIT
systemctl --user daemon-reload
systemctl --user restart ornith.service
