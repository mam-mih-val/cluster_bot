# Ornith chat • v0.3

## Read-only laptop tools

Try “How much RAM and home disk space do I have free right now?” and then
`/stats`. The latest successful chat shows the tools used and combined Ollama
timings for tool selection and the final answer. A model can skip a tool or
misstate a result. For exact readings use the shortcuts below. They run on the
laptop without generating tokens and leave chat history and stats unchanged.

| Telegram | Laptop reading |
| --- | --- |
| /time | Local date, time and UTC offset |
| /resources | Available and total RAM, logical CPUs and Linux load averages |
| /battery | BAT devices reporting a percentage and charging state |
| /disk | Free and total space on the home filesystem |
| /ollama | Ollama API availability and whether the configured model is loaded |

A queued request samples the laptop when processed. Asking the model about its
own load status can load it, so use /ollama to check before chatting.
Natural language requests support one batch of up to five distinct calls with
empty arguments. The worker validates the entire batch before reading anything.
It sends results back to local Ollama once for a summary. No shell, arbitrary
paths, SSH or submissions are available. Replies including readings travel
through the VPS and Telegram. Summaries can remain in conversation memory.

Native calls are enabled by default. For models without tool support or to skip
the extra prompt overhead, set NATIVE_TOOLS=false in the laptop worker.env
and restart the service. Direct commands remain available.

## Upgrade from v0.1 or v0.2

Wait for /queue to show zero pending. Extract the new zip on each machine.
From the extracted directory on the **VPS**, copy the updated relay into
the existing deployment. Keep the original Compose directory and queue volume.

```bash
install -m 644 relay.py ~/cluster_bot/relay.py
cd ~/cluster_bot
sudo docker compose up -d --build
```

Then from the extracted directory on the **laptop** run

```bash
install -m 644 worker.py ~/.local/share/ornith/worker.py
systemctl --user restart ornith.service
```

Existing environment files stay in place. Check that OLLAMA_URL still points to
http://127.0.0.1:7777 for the custom container. Standard Ollama installs use 11434.
Send /model, ask “Remember my sample is pion-42”, then ask “Which sample?”
and try /stats and /clear. Watch for a typing indicator followed by edits every
two seconds during longer responses. Short responses can arrive in one message.

### Settings and privacy

The laptop stores up to five completed exchanges in plaintext at
`~/.local/share/ornith/history.json`. /memory reports usage. /clear removes the
local exchanges while retaining mode and stats. Telegram retains its own messages.
The relay stores previews while delivering. /cancel discards pending requests
including queued commands. Local generation may continue until the next preview.
Commands other than /status, /queue, /cancel and help wait for the laptop in queue order.

/fast and /think persist across restarts and override the initial THINKING setting.
/stats shows Ollama timing for the last successful answer, excluding Telegram latency.
/model checks the local model list. The worker uses six threads, a 4096-token
context, 384 generated tokens and a 30-minute keep-alive. The output budget
includes thinking. Try /fast if no visible text fits. Context trimming uses a
conservative UTF-8 byte estimate and drops oldest pairs first.

See worker.env.example for optional overrides. Edit ~/.config/ornith/worker.env
and restart the worker. Set HISTORY_MESSAGES=0 to disable history, after /clear.
Set STREAMING=false for final replies only. SYSTEM_PROMPT adds style instructions.
Keep your existing secrets private. No firewall settings are changed.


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
curl -fsS http://127.0.0.1:7777/api/tags
```

If unavailable, check Docker port mappings. Publish the container port to
`127.0.0.1:7777:11434` in the existing deployment, preserving the model volume.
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

Up to 25 pending questions are kept until answered
or cleared with /cancel. A dropped worker's request becomes eligible for retry after
10 minutes. A delivery interrupted after Telegram accepts a reply can produce duplicates.
Keep the laptop awake and logged in when away. Locking the screen is fine.
The laptop needs no inbound ports. The VPS cannot run inference on its own.

## Development

In a Python 3.12 virtual environment run `pip install -r requirements.txt`
and `python -m unittest -v`. Tests use fake services.
Future submissions, resubmissions, cancellations and merges must each require
explicit approval of the exact operation. Never execute model output as shell commands.
