#!/usr/bin/env bash
# Run as the checkout owner. Never execute Git updates as root.
set -euo pipefail
update_ornith() {
umask 077
export GIT_TERMINAL_PROMPT=0
role=${1:-}
[[ $role == worker || $role == vps ]] || { echo "Expected worker or vps"; exit 2; }
[[ $EUID != 0 ]] || { echo "Use the checkout owner's account"; exit 1; }
cd "$(dirname "$0")"
state="${XDG_STATE_HOME:-$HOME/.local/state}/ornith"
mkdir -p "$state"
exec 9>"$state/update.lock"
flock -n 9 || exit 0
[[ $(git branch --show-current) == work && -z $(git status --porcelain) ]] || {
    echo "Update skipped. Expected a clean work branch."; exit 1;
}
git fetch --no-tags origin refs/heads/work
target=$(git rev-parse FETCH_HEAD)
git merge-base --is-ancestor HEAD "$target" || { echo "Divergent history. Update skipped."; exit 1; }
git merge --ff-only "$target"
stamp="$state/$role.revision"
# The previous updater may have fetched and stamped this revision without
# installing its unit change. Reconcile the Austin drop-in even in that case.
units="$HOME/.config/systemd/user"
override="$units/ornith-agent@Austin.service.d/20-ornith-ssh.conf"
refresh_austin=false
if [[ $role == worker && -f $units/ornith.service.d/zz-agents.conf ]] &&
        ! cmp -s ornith-austin-ssh.conf "$override"; then
    refresh_austin=true
fi
if [[ $refresh_austin == false && -f $stamp && $(cat "$stamp") == "$target" ]]; then
    if [[ $role != worker || ! -f $state/austin-reload.pending ]]; then exit 0; fi
fi
if [[ $role == worker ]]; then
    dest="$HOME/.local/share/ornith"
    mkdir -p "$dest"
    mapfile -t modules < worker-modules.txt
    python3 -B -c 'import worker, routing, production, monitor, personal, secretary, lorry, providers, agents'
    if [[ $refresh_austin == true ]]; then
        # Leave a retry marker until the restarted worker passes its check.
        touch "$state/austin-reload.pending"
        install -D -m 644 ornith-austin-ssh.conf "$override"
    fi
    if [[ -f $state/austin-reload.pending ]]; then
        systemctl --user daemon-reload
    fi
    backup=$(mktemp -d "$state/previous.XXXXXX")
    for file in "${modules[@]}"; do
        if [[ -f $dest/$file ]]; then cp "$dest/$file" "$backup/"; fi
    done
    activate() {
        for file in "${modules[@]}"; do
            [[ -f $1/$file ]] || continue
            install -m 600 "$1/$file" "$dest/$file.new" || return 1
            mv "$dest/$file.new" "$dest/$file" || return 1
        done
        systemctl --user restart ornith.service && sleep 4 && systemctl --user is-active --quiet ornith.service
    }
    if ! activate "$PWD"; then
        echo "Worker startup failed. Restoring previous modules."
        activate "$backup"
        exit 1
    fi
    rm -f "$state/austin-reload.pending"
else
    docker compose config --quiet
    previous=$(docker compose ps -q relay)
    if [[ -n $previous ]]; then
        image=$(docker inspect --format '{{.Image}}' "$previous")
        tag=$(docker inspect --format '{{.Config.Image}}' "$previous")
    fi
    docker compose build relay
    if ! docker compose up -d --no-build --wait --wait-timeout 60 relay; then
        if [[ -n $previous ]]; then
            echo "Restoring previous relay image."
            docker tag "$image" "$tag"
            docker compose up -d --no-build --force-recreate relay
        fi
        exit 1
    fi
fi
printf '%s\n' "$target" > "$stamp"
echo "Deployed $role $target"

}
update_ornith "$@"
