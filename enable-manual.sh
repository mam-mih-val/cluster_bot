#!/usr/bin/env bash
set -euo pipefail
role=${1:-}
[[ $role == worker || $role == vps ]] || { echo "Use worker or vps"; exit 2; }
cd "$HOME/cluster_bot"
config=$HOME/.config/ornith
units=$HOME/.config/systemd/user
mkdir -p "$config" "$units"
if [[ $role == vps ]]; then
    docker info >/dev/null
    if [[ ! -e $config/vps.env ]]; then
        ln -s "$PWD/.env" "$config/vps.env"
    fi
fi
test -r "$config/$role.env"
install -m 644 ornith-update@.service ornith-manual@.{service,timer} "$units/"
systemctl --user daemon-reload
systemctl --user enable --now "ornith-manual@$role.timer"
