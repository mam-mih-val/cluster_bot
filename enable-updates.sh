#!/usr/bin/env bash
set -euo pipefail
role=${1:-}
[[ $role == worker || $role == vps ]] || { echo "Use worker or vps"; exit 2; }
cd "$HOME/cluster_bot"
if [[ $role == vps ]]; then
    docker info >/dev/null
fi
install -D -m 644 -t "$HOME/.config/systemd/user" ornith-update@.{service,timer}
if [[ $role == worker ]]; then
    install -m 644 ornith.service "$HOME/.config/systemd/user/"
fi
systemctl --user daemon-reload
systemctl --user start "ornith-update@$role.service"
systemctl --user enable --now "ornith-update@$role.timer"
