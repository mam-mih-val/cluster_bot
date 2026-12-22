# Ornith chat • v0.1

Telegram → VPS (SQLite queue) ← laptop worker → local Ollama.
Extract the archive on both machines and run commands from the extracted directory.
No SSH key, domain or public web port is needed. No cluster operations are implemented.
Keep work data out of Telegram unless your organization approves it.
Bot chats lack end-to-end encryption. Pending text is stored in plaintext on the VPS.
Delivered records are deleted, without guaranteed secure erasure.

## 1. Connect the machines

Install [Tailscale](https://tailscale.com/download/linux) on both Linux hosts and sign in
to the same private network. Run `tailscale ip -4` on the VPS. Use its 100.x address
in both configuration files. Limit TCP 8765 to the laptop in Tailscale access rules.
HTTP here relies on Tailscale encryption. Never use a public IP or 0.0.0.0.

## 2. Configure the VPS

Create a dedicated bot in Telegram through @BotFather with /newbot. Send it /start.
Use the numeric ID in your Telegram Desktop JSON export (personal information),
or run this locally on the VPS before starting the relay to read recent sender IDs.
Identify your own username. Never paste tokens into chat.

```bash
python3 - <<'PY'
import getpass, json, urllib.request
token = getpass.getpass("Bot token ")
with urllib.request.urlopen("https://api.telegram.org/bot"+token+"/getUpdates") as r:
    for update in json.load(r)["result"]:
        sender = update.get("message", {}).get("from", {})
        print(sender.get("username"), sender.get("id"))
PY
install -m 600 vps.env.example .env
openssl rand -hex 32
nano .env
```

Set OWNER_ID to your numeric user ID, BOT_TOKEN to the BotFather token,
WORKER_TOKEN to the random hex value and TAILSCALE_IP to the VPS Tailscale IPv4.
Copy only the worker token and private IP to your laptop through a secure channel.
With Docker Engine and Compose v2 installed, run

```bash
docker compose up -d --build
docker compose logs --tail=30
```

Send /status. Expect **Worker offline**. Use one bot poller and one relay process.
Repeated Telegram errors can indicate another poller, a webhook or an invalid token.
The named queue volume survives restarts. Keep it when stopping the relay.

## 3. Configure the laptop

Keep your existing Ollama container. Check that the API lists ornith:9b.

```bash
curl -fsS http://127.0.0.1:11434/api/tags
```

If unavailable, check Docker port mappings. Publish the container port to
`127.0.0.1:11434:11434` in the existing deployment, preserving the model volume.
Do not expose Ollama publicly. Use Python 3.12 and run as your normal desktop user.

```bash
mkdir -p ~/.config/ornith ~/.local/share/ornith ~/.config/systemd/user
install -m 600 worker.env.example ~/.config/ornith/worker.env
nano ~/.config/ornith/worker.env
```

Replace the placeholder IP in RELAY_URL and fill WORKER_TOKEN with the same hex value.

```bash
install -m 644 worker.py ~/.local/share/ornith/
install -m 644 ornith.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now ornith.service
journalctl --user -u ornith.service -n 20
```

## 4. Check the round trip

Send /status again. **Online** means the worker checked in within 75 seconds.
Send “What is 7 times 8?” to verify inference. Stop the worker with
`systemctl --user stop ornith.service`, send another question, then use /queue.
Run `systemctl --user start ornith.service` and check that the reply arrives.
After configuration edits use `systemctl --user restart ornith.service`.

Each message is independent. Up to 25 pending questions are kept until answered
or cleared with /cancel. A dropped worker's request becomes eligible for retry after
10 minutes. A delivery interrupted after Telegram accepts a reply can produce duplicates.
Keep the laptop awake and logged in when away. Locking the screen is fine.
The laptop needs no inbound ports. The VPS cannot run inference on its own.

## Development

In a Python 3.12 virtual environment run `pip install -r requirements.txt`
and `python -m unittest -v`. Tests use fake services.
Future submissions, resubmissions, cancellations and merges must each require
explicit approval of the exact operation. Never execute model output as shell commands.
