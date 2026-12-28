"""Host-side bridge for owner-approved updates. Run from the user timer."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import urllib.request


def post(role, action, data):
    url = ("http://" + os.environ["TAILSCALE_IP"] + ":8765" if role == "vps"
           else os.environ["RELAY_URL"].rstrip("/"))
    request = urllib.request.Request(
        f"{url}/bot-update/{role}/{action}", json.dumps(data).encode(),
        {"Authorization": "Bearer " + os.environ["WORKER_TOKEN"], "Content-Type": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=10) as response:
        return json.load(response)


def check(role):
    target = {"worker": "pc", "vps": "vps"}[role]
    if role == "worker":
        import production
        with production.closing(production.chain_db()) as con:
            if con.execute("SELECT 1 FROM chains WHERE state IN ('running','ready')").fetchone():
                return
    token = post(target, "claim", {}).get("token")
    if not token:
        return
    revision = "failed"
    try:
        subprocess.run(["systemctl", "--user", "start", f"ornith-update@{role}.service"], check=True)
        state = Path(os.getenv("XDG_STATE_HOME") or Path.home() / ".local/state") / "ornith"
        stamp = (state / f"{role}.revision").read_text().strip()
        if stamp == subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip():
            revision = stamp
    except (OSError, subprocess.CalledProcessError):
        pass
    for attempt in range(6):
        try:
            post(target, "finish", {"token": token, "revision": revision})
            return
        except OSError:
            if attempt == 5:
                raise
            time.sleep(10)


if __name__ == "__main__":
    check(sys.argv[1])
