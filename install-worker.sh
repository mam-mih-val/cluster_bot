#!/usr/bin/env bash
# Run as the desktop user on the worker PC.
set -euo pipefail
if (( EUID == 0 )); then
    echo "Run as your desktop user without sudo." >&2
    exit 1
fi
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
mapfile -t modules < worker-modules.txt
for file in "${modules[@]}" ornith.service worker.env.example; do
    [[ -f $file ]] || { echo "Missing $file. Check your work branch checkout." >&2; exit 1; }
done
/usr/bin/python3 -B -c 'import worker, routing, production, monitor, personal, secretary, lorry, providers, agents'
config="$HOME/.config/ornith/worker.env"
dest="$HOME/.local/share/ornith"
units="$HOME/.config/systemd/user"
mkdir -p -- "${config%/*}" "$dest" "$units"
if [[ ! -e $config ]]; then
    install -m 600 worker.env.example "$config"
fi
if ! grep -Eq '^WORKER_TOKEN=.{32,}$' "$config" ||
   ! grep -Eq '^RELAY_URL=https?://.+' "$config" ||
   grep -Fq '100.x.y.z' "$config"; then
    echo "Edit RELAY_URL and WORKER_TOKEN in $config, then rerun this installer." >&2
    exit 1
fi
install -m 600 "${modules[@]}" "$dest/"
install -m 644 ornith.service "$units/"
if [[ -f $units/ornith.service.d/zz-agents.conf ]]; then
    install -m 644 ornith-agents.conf "$units/ornith.service.d/zz-agents.conf"
fi
systemctl --user daemon-reload
systemctl --user enable ornith.service
systemctl --user restart ornith.service
systemctl --user is-active ornith.service
