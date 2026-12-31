#!/usr/bin/env bash
# Explicit one-time switch. Stop after a failure instead of reopening stale books.
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
dest="$HOME/.local/share/ornith"
units="$HOME/.config/systemd/user"
python="$dest/personal-venv/bin/python"
[[ $EUID != 0 && -x $python && -f $units/ornith.service ]] || {
    echo 'Run install-worker.sh and enable-personal.sh as the worker user first.' >&2
    exit 1
}
"$python" -B -c 'import agents, openpyxl, defusedxml'
mkdir -p "$units/ornith.service.d"
mapfile -t modules < worker-modules.txt
systemctl --user stop ornith.service
install -m 600 "${modules[@]}" "$dest/"
install -m 644 ornith-agent@.service "$units/"
install -D -m 644 ornith-austin-ssh.conf "$units/ornith-agent@Austin.service.d/20-ornith-ssh.conf"
if ! "$python" "$dest/agents.py" migrate; then
    if [[ ! -e $dest/agents && ! -e $units/ornith.service.d/zz-agents.conf ]]; then
        echo "Migration failed before cutover. Starting the original worker." >&2
        systemctl --user start ornith.service
    fi
    exit 1
fi
cat > "$units/ornith.service.d/zz-agents.conf" <<'UNIT'
[Unit]
Wants=ornith-agent@Jane.service ornith-agent@Lorry.service ornith-agent@Austin.service
After=ornith-agent@Jane.service ornith-agent@Lorry.service ornith-agent@Austin.service

[Service]
ExecStart=
ExecStart=%h/.local/share/ornith/personal-venv/bin/python %h/.local/share/ornith/agents.py Ornith
UNIT
systemctl --user daemon-reload
systemctl --user start ornith.service
sleep 3
for service in ornith ornith-agent@{Jane,Lorry,Austin}; do
    systemctl --user is-active --quiet "$service.service"
done
