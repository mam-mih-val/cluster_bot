# Ornith

Use Ornith to chat with a local Ollama model or manage Slurm jobs from Telegram.

The **relay** runs on a virtual private server (VPS). It receives Telegram messages
and puts them in a queue. The **worker** runs on your Linux PC. It reads the queue
over Tailscale and sends replies through the relay. For cluster commands, the worker
connects to the cluster over SSH.

| Task | Start here |
| --- | --- |
| Install Ornith for the first time | Set up the [VPS relay](#vps-relay), then the [worker PC](#worker-pc). |
| Run Luv, Austin, Jane and Lorry independently | [Optional specialist services](#optional-specialist-services) |
| Move to another PC | Keep the relay. Follow the [worker PC instructions](#worker-pc). |
| Maintain the bot | [Troubleshooting](#troubleshooting) · [Manual updates](#manual-bot-updates) · [Automatic updates](#optional-automatic-updates) |
| Use the bot | [Meet the team](#meet-the-team) · [Chat settings](#settings-and-privacy) · [PC readings](#read-only-laptop-tools) |
| Manage personal information | [Accountant and secretary](#accountant-and-secretary) |
| Use a cluster | [SSH setup](#optional-slurm-access) · [Projects and builds](#optional-bmn-production-workflow) · [NCX](#ncx-monitor-experimental) |
| Process data | [Run 8 with flo_env](#flo_env-run-8-via-telegram) · [Job alerts](#watch-slurm-jobs) · [ROOT merges](#merge-root-files-with-approval) · [PDF reports](#run-a-report-over-ssh) |

## VPS relay

Skip this section if your relay already works. Use a Linux VPS with Git,
Docker Engine, Docker Compose v2, Python 3 and OpenSSL. You do not need
a domain name or a public web port.

**Check your data policy first.** Telegram bot chats have no end-to-end encryption.
The relay stores pending text in plain text. It deletes delivered records, but
copies may remain on disk. Send work data only if your organization permits it.

### Connect the VPS and PC

Clone the repository on the VPS.

```bash
git clone --branch work https://github.com/mam-mih-val/cluster_bot.git ~/cluster_bot
cd ~/cluster_bot
```

Install [Tailscale](https://tailscale.com/download/linux) on both machines.
Join the same private network. Run `tailscale ip -4` on the VPS.
Use this address in both configuration files. Allow only the worker PC to
reach TCP port 8765 in your Tailscale rules.

Tailscale encrypts the HTTP connection. Never bind the relay to a public
address or `0.0.0.0`. Ornith does not change your firewall rules.

### Configure Telegram and Docker

1. Send `/newbot` to @BotFather in Telegram. Create a bot for Ornith.
2. Send `/start` to your new bot.
3. Find your numeric user ID in the personal information section of a Telegram
   Desktop JSON export. Or use the Python command below before you start the
   relay. Match your username to the ID in the output.
4. Run the remaining commands in the same VPS terminal. They prepare `.env`,
   generate a random worker token and open the file. Keep all tokens out of chat.

```bash
python3 - <<'PY'
import getpass, json, urllib.request
token = getpass.getpass("Bot token ")
with urllib.request.urlopen("https://api.telegram.org/bot"+token+"/getUpdates") as r:
    for update in json.load(r)["result"]:
        sender = update.get("message", {}).get("from", {})
        print(sender.get("username"), sender.get("id"))
PY
test -e .env || install -m 600 vps.env.example .env
openssl rand -hex 32
nano .env
```

| VPS setting | Value |
| --- | --- |
| `OWNER_ID` | Your numeric Telegram user ID |
| `BOT_TOKEN` | The token from @BotFather |
| `WORKER_TOKEN` | The value from `openssl rand -hex 32` |
| `TAILSCALE_IP` | The Tailscale IPv4 address of the VPS |

Send only the worker token and private IP to your PC over a secure connection.
Save `.env` and start the relay.

```bash
docker compose up -d --build
docker compose logs --tail=30
```

Send `/status` in Telegram. For a new installation, expect **Worker offline**.
Run only one relay process and one Telegram poller. If Telegram reports repeated
errors, check for another poller, a webhook or an invalid token.
Keep the Docker queue volume when you stop the relay. It holds pending requests.

## Worker PC

Use your normal Linux account without `sudo`. Install Git, Python 3.12 or later
at `/usr/bin/python3`, systemd user services, curl, Tailscale and Ollama.

**Run only one worker at a time.** All workers use the same queue. Each PC
keeps its own approvals, job watches, project settings, SSH settings, pending
PDFs and chat history. Finish pending work before you switch PCs.

### 1. Get the files

Run these commands on the new PC. The first command downloads the `work`
branch if the folder does not exist.

```bash
if [ ! -e "$HOME/cluster_bot" ]; then
    git clone --branch work https://github.com/mam-mih-val/cluster_bot.git "$HOME/cluster_bot"
fi
git -C ~/cluster_bot remote get-url origin
git -C ~/cluster_bot status -sb
```

Check that the repository is `mam-mih-val/cluster_bot` and the branch is `work`.
If there are no local changes, update the files.

```bash
git -C ~/cluster_bot pull --ff-only origin work
ls ~/cluster_bot/{install-worker.sh,worker.py,production.py,monitor.py,ornith.service}
```

### 2. Test the connections

Join the same Tailscale network as the VPS. Replace `100.x.y.z` with the
address from `tailscale ip -4` on the VPS. Run these tests on the PC.

```bash
curl --noproxy '*' -fsS --max-time 10 http://100.x.y.z:8765/health
curl -fsS http://127.0.0.1:11434/api/tags
```

The relay should return `{"ok":true}`. The Ollama response should list your model.
For the custom Docker image, try port `7777`. For standard Ollama, run
`ollama pull ornith:9b` if the model is missing. Keep Ollama on localhost.

### 3. Configure the worker

These commands keep any existing settings. **Never copy the Telegram bot token to the PC.**

```bash
mkdir -p ~/.config/ornith
if [ ! -e ~/.config/ornith/worker.env ]; then
    install -m 600 ~/cluster_bot/worker.env.example ~/.config/ornith/worker.env
fi
nano ~/.config/ornith/worker.env
```

Use the same `WORKER_TOKEN` as the VPS. Set the VPS address and the local
Ollama port. Leave `CLUSTER_HOST` empty until chat works.

```dotenv
RELAY_URL=http://100.x.y.z:8765
WORKER_TOKEN=replace_with_existing_token
OLLAMA_URL=http://127.0.0.1:11434
MODEL=ornith:9b
```

### 4. Stop the old worker

Skip this step on your first installation. Wait until `/status` shows zero pending requests.
On the old PC, stop the update timer first. An update can restart the worker.

```bash
systemctl --user disable --now ornith-update@worker.timer
systemctl --user disable --now ornith-manual@worker.timer
systemctl --user disable --now ornith.service
```

If you never enabled updates, the timer may be missing.

### 5. Start the new worker

```bash
bash ~/cluster_bot/install-worker.sh
journalctl --user -u ornith.service -n 20 --no-pager
```

Send `/status`, `/model` and a short question in Telegram. Check the new PC's
logs. For up to 75 seconds, `/status` may still show the old worker as online.

After each change to `worker.env`, run `systemctl --user restart ornith.service`.
To switch back, repeat steps 4 and 5 with the PCs reversed. Enable automatic
updates only on the active worker.

For cluster access, set up [SSH](#optional-slurm-access) on the new PC.
Check `/project`. Register missing projects again or transfer
`~/.config/ornith/projects.json` securely if the SSH aliases match.

## Optional specialist services

One PC can run four agent processes under systemd user services. The VPS relay still authenticates
the owner, stores Telegram updates, tracks pending questions and sends replies.
Only Luv claims work from the relay. No new TCP ports or model installations
are required. The original single worker remains the default until migration.

| Service | Work | Persistent data under ~/.local/share/ornith |
| --- | --- | --- |
| ornith.service | Start, stop and restart the group | No separate process in split mode |
| ornith-agent@Luv.service | Routing, final review, follow-ups, chat, briefing and feedback | history.json, history.state.db, history.performance.db |
| ornith-agent@Lorry.service | Statements, categories, budgets, forecasts, exports | agents/lorry.db, agents/charts.db |
| ornith-agent@Jane.service | Tasks, mail, calendar and reminders | agents/jane.db |
| ornith-agent@Austin.service | SSH, Slurm, approvals, production, monitoring | approvals.db, monitors.db |

### Update an existing split installation

Update the VPS relay and then the PC worker from the same checkout revision.
The worker updater and installer replace the old coordinator drop-in on
split installations. Existing databases stay in place. The old
`agents.py Ornith` entry point shares Luv’s lock to prevent two pollers.

```bash
systemctl --user status ornith-agent@Luv.service
journalctl --user -u ornith-agent@Luv.service -n 30 --no-pager
# Restart just Luv after active requests finish
systemctl --user restart ornith-agent@Luv.service
```

Use `/health luv` or `/errors luv` in Telegram. The old `ornith` name
still works in diagnostics. The group unit normally shows active (exited).
Restarting the group restarts all four processes. In single-worker mode
the same coordinator and reviewer run inside `ornith.service`.

### Switch an existing worker

1. Update the VPS relay first. Confirm the current worker has the matching checkout,
   a configured worker.env and the personal Python environment from
   `bash ~/cluster_bot/enable-personal.sh`. Finish pending jobs and approvals.
2. On the worker PC run `bash ~/cluster_bot/enable-agents.sh` as the desktop user.
   This stops the worker, installs the local modules and unit template, and runs
   the migration before starting the coordinator and three specialists.
3. Send `/agents`, then check `/accounts` and `/tasks` against your records.
   Send `/briefing` for the Slurm job count,
   open tasks and spending forecast. Each specialist contributes a separate
   read-only section. A failed or busy specialist can be omitted with a status.
4. For diagnostics use `journalctl --user -u ornith-agent@Lorry.service -n 50`.
   Restart one idle specialist with `systemctl --user restart ornith-agent@Lorry.service`.
   Restarting ornith.service restarts the whole group. Normal worker updates
   refresh Python modules together, the group configuration and the Austin SSH override.
   Rerun enable-agents.sh for other unit changes.

### Specialist diagnostics

Send `/health` for a summary or `/health lorry` for one service. It shows
uptime, number of traced requests, last request ID, queue wait, elapsed time
and time in model calls. Each process also reports mean queue, elapsed,
model time and model call count for its last 50 completed requests or
fewer since restart. Luv reports mean time waiting for the specialist.
That interval includes the specialist’s work and its local socket round trip.
Parallel consultations add up the time across branches, so total specialist
or model time can exceed the elapsed time for a joint request.
Do not add it to specialist elapsed time. Both services see the same relay
queue wait. The specialist’s final review timing includes its round trip to Luv.
When Ollama supplies its internal timings, the Ollama line separates model
loading, prompt processing and generation and shows generated tokens per
second. Timings from calls that overlap are cumulative.
For the latest request, the Calls line gives the duration of each routing,
access, selection, assistant, verification, answer, final review or team call,
including calls that timed out. Assistant reports and Final review show
counts for the latest request, without report or draft text. Completed
calls also show Ollama's prompt tokens, requested context size and generated tokens.
Zero can mean the server omitted a count. `/errors lorry` distinguishes
timeouts, empty replies, incomplete streams and context or output limits.
The Rejected decisions line counts selector failures by stage, including
invalid JSON, tool choices, arguments, scope and response checks. A
recovered rejection can appear on a successful request. For an argument
failure, Argument check identifies the registered tool and field when
available and reports whether the field was missing, unexpected or invalid.
A fixed lookup can appear as `fixed`. The worker omits argument values,
unknown field names, prompts and ledger rows.

In split mode, `/health Austin` shows the current request ID, elapsed time
and active model stage separately from the last completed request. The
aliases `/austin health` and `/austin errors` also work for Jane and Lorry
with their corresponding names. Update the relay as well as the PC to
let the aliases bypass a busy specialist. The canonical `/health Austin`
already supports that route.

High queue times can reflect the one-second polling interval, a busy
specialist or a request awaiting routing. When model time dominates,
check the call count. Jane can make 20 sequential model calls for 100
messages in batches of five. When elapsed time dominates model time,
check external services. Austin may run separate SSH queries for live
and historical job status. Jane fetches messages with four Gmail workers.
These timings exclude Telegram delivery.
The database check opens one table read-only with a short timeout. It does
not validate every record or contact Google or the cluster.

Use `/errors` or `/errors jane` to see up to five recent request issues
per process since restart. These include unavailable specialists, invalid
vendor responses, model failures and relay retries. A retry may subsequently
succeed. Background timers and normal validation replies are outside this
request history. Health checks and team briefings do not count as traced jobs.

To follow a request, substitute the numeric ID from the reply below.

```bash
journalctl --user -u ornith-agent@Luv.service -u ornith-agent@Lorry.service --since today | grep -F 'id=123 '
```

Luv, the specialist and the relay use the same Telegram update ID.
These diagnostics record timings, tool names, outcomes and issue codes without prompts, file
contents, credentials or replies. The in-memory list resets on restart.
The system journal and Docker logs follow your host's retention settings.

### Data and recovery

The offline migration copies a single SQLite snapshot into two private files,
removes unrelated tables, checks integrity and retained row counts, then
publishes both files together. Unknown tables stop migration. A completed
migration is never replayed. The original personal.db and its backups remain
unchanged. In split mode, paths below for Excel, CSV and providers.json move
to the agents/ subdirectory. Jane and Lorry each keep up to seven daily snapshots of their main
database under agents/backups/.
Existing report and approval queues remain on the worker.

If migration fails before the first cutover and no agents directory or split
configuration exists, the installer restarts the original worker. Check the
reported table names before retrying. Never delete unrecognized tables.
Without an agents/ready marker the original database is still authoritative.
After a successful split, personal.db is a historical copy. Never switch
back to that copy after new changes. Stop the group before restoring data,
preserve the whole data directory and restore the affected specialist database
from its matching backup. There is no automatic merge back into personal.db.

### Routing and isolation

Luv asks local Ollama to select an evidence source for ordinary messages,
including those addressed to a specialist. The model cannot supply commands.
The coordinator passes the original text and routed job over a private HTTP
Unix socket under `$XDG_RUNTIME_DIR/ornith`. Specialists use the original
lease for attachments and return their result to Luv on the private socket.
Luv checks the active request and lease before publishing. Specialists save
memory and scores only after the relay accepts the reply. A specialist sends
the draft, question, execution summary and relevant evidence to Luv’s
private `luv.sock` for final review. The reviewer has no tool access.
If the socket is unavailable, the draft stays private. Only explicit slash commands with known destinations
can run alongside a leased request. Prose and follow-ups wait for Luv
in queue order. A slow model call already in progress cannot be preempted.
By default the worker serializes local inference, including classification,
with a process lock or the shared lock file in split mode. Database and
cluster reads can still overlap. Set `SERIAL_INFERENCE=false` on all workers
only if the serving hardware can handle concurrent model requests.

This separates processes and data ownership. All four services still trust
the same Linux user and worker credentials, share Python handler code and
use the same Ollama instance. General, Jane and Austin chat turns remain
in separate sections of history.json. Lorry's finance history stays in
lorry.db. Specialists do not have an OS security boundary between them.

## Troubleshooting

| Symptom | Check |
|---|---|
| cannot stat worker.py or unit does not exist | Complete step 1, then use the absolute installer path in step 5. |
| Failed to connect to bus | Run from a login session as the desktop user without sudo. |
| Connection refused or timeout | Test /health from the new PC. Check the VPS container, Tailscale policy and VPN exclusions for the VPS address. |
| /health works but worker logs HTTPError | Compare WORKER_TOKEN privately with the VPS value. An unauthenticated /poll returns 401 by design. |
| Worker online but no model | Check the local /api/tags port and MODEL spelling, then restart ornith.service. |
| Replies come from the wrong PC | Disable the old worker and its update timer. Both PCs consume the same queue. |

## Manual bot updates

Use these commands to update Ornith itself from `origin/work`.
Use `/pull PROJECT` for a cluster project. Anyone with push access to
`work` can run code on both hosts. Check the remote and protect the branch.
Wait for active work to finish before you restart services.

### Update from a terminal

Run as the checkout owner in a clean `~/cluster_bot` checkout on branch
`work`. Git must work without a password prompt. The VPS user needs Docker
access and Compose v2 with `--wait`. These commands work without timers.

| Machine | Run on that machine |
| --- | --- |
| VPS first | `bash ~/cluster_bot/update.sh vps` |
| Active PC | `bash ~/cluster_bot/update.sh worker` |

### Enable Telegram updates once

Install this version on both hosts first. Run the terminal commands above
after this version reaches Git. Then run each setup command once.

| Machine | Setup command |
| --- | --- |
| VPS | `bash ~/cluster_bot/enable-manual.sh vps` |
| Active PC | `bash ~/cluster_bot/enable-manual.sh worker` |

The installer uses the existing user service for updates. It starts a
separate user timer that checks the relay every 30 seconds for requests.
This timer only checks Git after approval. The automatic update timer
remains independent. The VPS uses a link from `~/.config/ornith/vps.env`
to the existing Compose `.env`. The PC uses its own `worker.env`.
Keep the user services running after logout as described below.

### Request an update in Telegram

| Owner command | Target |
| --- | --- |
| `/updatebot` or `/updatebot both` | Both machines independently |
| `/updatebot vps` | VPS relay only |
| `/updatebot pc` | Active worker PC only |
| `/updatebot status` | Last request on each machine |

Approve within ten minutes. Each host has ten minutes after approval to
claim the request. The PC waits while an automated stage is ready or running.
A restart during a Slurm wait preserves the job ID. The updater installs
the latest revision available when each host fetches Git. Check the reported
revisions. If the relay is offline, use the terminal command on the VPS.

If a request expires, check the timer and network connection. For an
unconfirmed or failed request, check the logs before you retry.
Use `journalctl --user -u ornith-manual@worker.service -u ornith-update@worker.service -n 40`
on the PC. Use `@vps` on the server. To stop Telegram updates on one host,
run `systemctl --user disable --now ornith-manual@worker.timer` or its VPS equivalent.

## Optional automatic updates

The updater installs Ornith from `origin/work`. Anyone who can push to that
branch can run code on both machines. Protect the branch.

1. Use your normal account. Open `~/cluster_bot` on each machine.
2. Check `git remote get-url origin` and `git status -sb`. Use the `work`
   branch with no local changes. The user service must be able to run
   `git fetch origin` without a prompt.
3. On the VPS, keep the same Compose directory and project name to keep the queue.
   The user service needs Docker access without `sudo` and Compose v2 with `--wait`.
   Docker group members have root privileges. If you need `sudo` for Docker,
   update the VPS manually.
4. Run `git pull --ff-only origin work` on each machine. Install on the VPS
   first with `bash enable-updates.sh vps`. Then run `bash enable-updates.sh worker`
   on the active PC.

The installer checks for updates immediately. Each timer then runs independently
every 30 minutes, with a random delay of up to 90 seconds. To keep the VPS timer
active after logout, run `sudo loginctl enable-linger "$USER"` once on the VPS.

| Task | Command |
| --- | --- |
| Check timers | `systemctl --user list-timers 'ornith-update*'` |
| Read worker update logs | `journalctl --user -u ornith-update@worker.service -n 40` |
| Stop worker updates | `systemctl --user disable --now ornith-update@worker.timer` |

Use `@vps` in place of `@worker` on the server. Run the installer again if the
timer definition changes. For manual updates, repeat the installation steps.

The updater stops if the local files have changes or Git cannot fast-forward.
It keeps local settings, data and the queue volume. The worker checks Python
imports. The VPS builds the new image before it replaces the relay, then checks
HTTP and SQLite. These checks do not test SSH, Telegram or Ollama.
If startup fails, the updater tries to restore the previous modules or image.
It retries at the next check. Service may stop briefly during an update.

## Meet the team

Luv is your point of contact. Ask in plain English, start with “Luv, …” or
send `/luv QUESTION`. Try “Luv, how much did I spend on gas each month?”
or “Luv, check my tasks and my spending.” The local model can choose a
laptop reading, an inspection, a specialist, an authorized joint check
or general chat. Luv interprets names in context. For example, “Jane,
ask Austin about my queue” can reach Austin. Luv answers in her own voice. Progress updates show
who is working. Explicit Luv requests support lookups and previews.
Use the existing owner commands for changes and confirmations.

### Review history and feedback

| Request | What you get |
| --- | --- |
| `/scores` or `/scores Lorry` | Owner rating with sample count, mean model score and approval count |
| `/trace` or `/trace 123` | Request ID, selected source, delegation, tools, review decisions and outcome |
| “Luv, how is Jane doing?” | Service health or recent performance |
| “Luv, how many memories does Austin have?” | Memory setting and entry count |
| `/scores clear` | Erase PC review history and the relay’s feedback mappings |

React with ❤️ excellent (100), 👍 good (80), 👎 poor (20) or 🤡 missed the
point (0). You can also send one of these emoji as a separate message to
rate the latest published, rateable answer. Reply to a specific answer
with the emoji, `/rate 👍` or `/rate clear` to target that answer.
Luv uses the model to interpret a standalone emoji. Native Telegram
reactions and exact /rate commands work without inference.
Changing or removing a rating replaces the earlier result. The worker
receives changes on the next queued request, including `/scores`.
Unrated answers do not change the owner average. A single delegated
answer counts for Luv and its specialist. A joint rating applies to Luv
alone. Each specialist keeps its own review result.

The performance log keeps up to 500 requests for 30 days when
`AGENT_PERFORMANCE=true` and `HISTORY_MESSAGES` is positive. The relay
keeps the corresponding Telegram message and request IDs, expiry and
current feedback. The PC stores role, tool names, decisions and scores.
These logs exclude question text, records, drafts and private reasoning.
Normal chat and optional long-term memory have separate settings.
Planning can use recent role-specific ratings and short reminders to
check intent, evidence or units. These hints never authorize additional
reads or writes. They do not retrain the local model.

### Naming a specialist

Ask “Who are your assistants?” or “Who is Austin?” for the built-in directory.
Each agent knows the team’s public roles. Their private records stay separate.
Use the agent's name with or without a comma. You can also say
“Ask Austin to show my jobs”, “Hey Jane, what’s on my calendar tomorrow?”
or “Show my spending for 2026-12 RUB, Lorry”. Luv interprets these messages in context.
Use the exact command `/jobs` for a queue snapshot without Ollama.

You can omit the name for common requests such as “Show my jobs”,
“Check my inbox”, “Show my tasks” or “What’s my budget?”.
Ask “Jane, what tools do you have?” or use Austin’s or Lorry’s name to
see that assistant’s capabilities. You can combine supported
lookups for one assistant in a message.

- “Austin, please show my jobs and check my quota.”
- “Jane, show my tasks and check my calendar tomorrow.”
- “Lorry, list my accounts and show my forecast.”

### How the specialists answer

Every plain-language message goes to the same Luv decision, including
names, greetings, follow-ups and messages that quote commands. The relay
passes the message unchanged with any pending question as a hint. Luv sees
the same allowed sources for every wording. The local model chooses a
source, a division of work, a preview, conversation, feedback or clarification.
For example, `financial_records` sends the original question to Lorry.
If Luv initially chooses general chat, she checks once more whether the
request needs personal records. That second decision can delegate a lookup
or ask for clarification. It cannot authorize a change. Direct specialist
lookups skip this extra call. Invalid or missing choices stop the request.
Check `/trace` for the outcome.

Only complete slash commands use the command grammar in `routing.py`.
The slash must be the first character. The relay preserves leading
whitespace and passes such a message to Luv as ordinary text.
An address such as `/jane QUESTION` goes to Luv. A nested slash command
or an unknown command gets a usage error. A backslash has no special meaning.
Use `/briefing` for the combined report. For a list of commands send `/help`.

After Luv selects Jane, a separate model call identifies the requested
sources and mail filters from the current message. The worker checks
that a mail request and any sender or topic occur in that message before
offering Gmail. Missing or invalid scope stops the lookup. This check
depends on the model interpreting permission correctly. For an exact
task or calendar read, use `/tasks` or `/agenda`.

### Trying one step at a time

Set `AGENT_STEPWISE=Lorry` in the worker environment to try the new loop
for finance. Use a comma-separated list of names such as
`AGENT_STEPWISE=Lorry,Austin`, or `AGENT_STEPWISE=all` to include Jane
and Luv. Keep `AGENT_SUPERVISION=true` and `AGENT_DELEGATION=true`.
Restart the worker or the split services after changing the setting.
An empty value selects the default planner. Saved investigations still
resume through the existing planner so their validated scope is preserved.

Luv's intake and Jane's private-source authorization run as before.
For a new specialist request the model states the goal in plain English.
Each next action starts with that goal and the owner's wording. For a
new goal the previous exchange is supplied only if the model asks to
resolve a reference. A pending clarification keeps its original goal
when the owner answers it.

The model picks one action. Only the arguments for that action are
requested. Common spending, job and project reads are available directly.
A group such as payment investigations opens a smaller set of operations.
The worker runs the selected operation and checks its results. Tools do
not start their own planning loops.

| Role | Available operations |
| --- | --- |
| Luv | Ask one authorized specialist at a time on joint requests. Bind the next assignment only after the last result. |
| Lorry | Look up spending, inspect entries, trace payments, check a plan, calculate with verified amounts or prepare a draft. |
| Austin | List jobs, inspect one job, check a project or FLO run, or read a resource measurement. |
| Jane | Read authorized calendar events, tasks or mail, identify an organizer or prepare a reminder draft. |

The worker follows validated pages within a list operation. After each
result the model decides whether it answers the question, needs an
explanation, requires another lookup or needs clarification.

For a single complete read, the model can see the exact table the owner
would receive. If the model decides it answers the question, Python
checks the evidence and rebuilds the table before delivery. This covers
eligible spending totals, category amounts, spending series, calendar
listings and complete Slurm ID lists. The worker checks the returned
scope, page coverage and relevant amounts, dates or IDs. It rejects
altered text. The `table_approve` counter identifies these approvals in
the request diagnostics. They have no model review score.

The model still interprets what the owner meant. A valid table can answer
the wrong question if the model chose the wrong period or filters.
Explanations, recommendations, other model-written replies and joint
synthesis still need independent model review. The existing draft
permission checks and explicit commands for changes remain in force.

Spending totals and time series use integer cents in SQL. Lorry's
calculator adds or subtracts two same-currency amounts by reference.
It accepts neither expressions nor arbitrary amounts. The worker handles
calendar bounds. For example, `monthly_spending` with `period="2024"`
and `category="gas"` uses January 1 through December 31 and groups the
records by month. Weekly and yearly totals are separate operations.
A single date on Jane's calendar covers just that day. A date range
includes both endpoints.

The worker uses explicit currency codes from the owner's message. If
the model quotes a spelled-out unit, a separate translation can return
an ISO code or decline the quote. A rejected quote cannot supply a
currency filter. No currency conversion is performed. A single mention of
the specialist's own name is ambiguous and cannot supply an account or
merchant filter.

Joint requests first establish which domains the owner requested.
Luv selects from the remaining authorized sources. Each assignment
uses the owner's wording. For independent assignments, Luv quotes from
the portions of the request that have not yet been assigned. An
event-dependent lookup still requires dates
from Jane's verified calendar result. Team reconciliation and final
approval remain in place. The one-step path runs consultations serially,
including when `TEAM_PARALLEL=true`.

A smaller prompt can take more calls. `AGENT_MAX_CALLS` and
`AGENT_TURN_SECONDS` still apply. A request can end with a clarification
or partial result if a tool, scope or answer cannot be verified.
See [the benchmark instructions](BENCHMARKS.md#one-step-comparison).

### Default specialist planner

Luv delegates the original question. Each specialist sees the authorized
tools, their descriptions and supported inputs. The specialist's model
sets goals and chooses tools, assignments, dependencies, comparison
dimensions and pagination. Registering a tool never runs it. An invalid
or missing decision cannot launch a default lookup.

With delegation enabled, Austin, Jane and Lorry first decide whether one
authorized tool can answer the question. The `intent` call can choose a
single read, a complete paged list, a count, `divide`, a specific question
for the owner or conversation. A direct lookup uses the original question
or assigned objective as its goal. Only the chosen tool's inputs are bound.
A saved investigation needs fresh evidence and can use this same path.
If required sources already rule out a single read, planning starts with
the necessary assignments. A draft requires a separate `access` check
for an explicit proposal. Read plans and joint checks cannot select a
draft. Only a confirmed slash command can save a change.

For “Lorry, please check the budget”, Lorry can choose `budget` for
income, spending and historical averages, `plan` for saved targets
versus actuals, or `forecast` for projected bills. The model can choose
several tools or ask for clarification. The budget tool accepts a currency
and 1 to 24 recorded months of history. Without a currency it reports
each currency separately. The direct `/budget` command keeps its combined
report including the forecast.

The `spending` read can pool all imported accounts and filter by category,
merchant, currency, month or inclusive date interval. It returns separate
totals per currency with purchase counts and the filters used. The
`aggregate` read produces a series by week, month or year. Both exclude
transfers and credits. These tools and `spending_overview` support
`by_account` for separate figures in one read.

For a direct spending question, Lorry selects the time grouping, date scope,
account split and requested filters separately. The worker limits the second
model call to the remaining inputs. The model quotes the original words for
relative dates and localized currency names. Merchant and account names must
appear in the owner request or its continuation. A merchant alone covers
all purchase categories. The ledger computes amounts in integer cents and
keeps currencies separate. Reviewers see the requested filters alongside the
executed arguments. If an interpretation fails the amount checks, a
complete spending table can go to final review on its own. The owner
receives only the exact draft that passes review. A recheck uses the same filters and may advance only to
a page returned by the adapter. A resumed investigation repeats the query
against fresh records.

For spending, Lorry's model distinguishes the previous calendar month,
a monthly history and a specified set of months. For a history without
a stated start or count, the worker sets the end to the last day of the
previous month and leaves the start open. Only recorded months appear.
Missing imports cannot establish zero spending. If Lorry selects a
single total for a monthly breakdown, the worker asks her to correct the
plan once before reading any records. She can select a monthly series,
divide the work or ask which period you meant.

Specialists call read functions directly. The worker validates each
tool choice and its arguments before accessing the requested records.
For example, “Austin, show my jobs and check my quota” can produce two
assignments. The worker checks the entire plan before running either
lookup. Conversation history, saved references and available currency
codes can help with planning. They cannot establish the answer.

A plan can contain up to six assignments. Each has an ID such as T1, a
goal ID such as G1, a permitted source and a focus. A goal can require
several checks. The reviewer must cite each check under the right goal. Two assistants can use the same source for
different checks. Shell and Aldi can each have a transactions lookup.
Each assistant binds inputs in a separate fast call using its own schema,
the question and any required earlier result. Fixed reads need no binding
call. The worker checks field types, literal restrictions, dates and
pagination. Austin checks job IDs against the request, a previous job
reference or the declared prerequisite. A repository lookup can use an
exact project name returned by its prerequisite project listing. An
assistant's prose cannot supply that authorization.

Jane accepts “has Sam emailed me?” and “check my emails sent by Sam”
as sender searches. For “check my inbox only if my calendar is clear
tomorrow”, the plan must put the calendar first. Gmail requires a
successful, complete, empty result for tomorrow in the worker's local
time zone. An unavailable calendar, unknown filter or unsupported
condition keeps Gmail closed. For “remind me to call Sam tomorrow at
09:00”, Jane can draft a local reminder. Send the displayed `/task`
command to create it.

The default read budget is six, increasing to ten for investigations.
Each page counts. During review, progress on required months or pages
can extend the budget one read at a time up to 12.
An error or a request for missing inputs does not satisfy a required check. For monthly comparisons,
Lorry checks the months, categories, accounts and currencies in the plan. For example, comparing January and February
in RUB and USD requires four supported month and currency pairs. Each pair
needs a citation. If no currency is specified, January in RUB and February
in USD still leave two gaps. Lorry computes changes within each currency.
When the question pairs January gas with February groceries, the planner
can give each assignment its own month and category. Only those two
pairs require evidence. A monthly series that starts or ends partway
through a month cannot establish a full total for that month. A direct
account breakdown records the grouping decision before binding inputs.
The worker keeps that split and supplies the account figures for review.

For spending comparisons, a monthly breakdown covers the requested ledger
categories. Ask about accounts explicitly and quote their names, for example
`Compare groceries in accounts "Main" and "Savings" for January and February 2025`.
Lorry checks that account amounts add up to the category totals and that the
quoted accounts are present. A zero means no matching imported spending.
The statements themselves may be incomplete.

The worker permits one correction to a rejected scope or binding. A
binding retry exposes only the assigned tool's fields. After two rejected
bindings the lead can select a different authorized read when it preserves
required scope, or ask for a missing input. No proposed read, draft or
clarification can authorize a write.

For flexible plans the `progress` call reviews the assistant's finding and
the evidence before the next assignment. A replacement tool must support
the original requirement. The lead can end optional work early. When an
optional check fails, the reviewer sees its status and can still approve
the required results. Failed prerequisites block their dependents.
Independent checks can still run. If a required result is missing, the
worker can return separately approved findings as a partial answer.
A recoverable gap, such as a missing month, can reopen a specific lookup within
the same two-round review budget.

When the plan requests every page, the worker follows
consecutive pages of a structured result with the same filters. Each page
uses one read from the existing budget. A missing required page keeps the
request incomplete. Ordinary snapshots and native count tools can use one
read. For simple counts from a paged list, the worker follows every page,
checks the filters, page sequence and unique IDs, and reconciles reported
totals. Jane reads 15 open tasks per page. Austin reads 10
Slurm rows on the first page and up to 20 on later pages. A queue-only
investigation can read up to 230 rows within the 12-read ceiling. Live
queues can change during pagination. A different job ID at a checked
page boundary makes the result incomplete. This check cannot detect
every change. Context and reply size can further limit long listings.

#### Assistants and final approval

The default planner uses the same local model in separate calls.
The worker assigns checks before fetching records. Both direct and
divided work require evidence review and final approval.

| Lead | Examples of separate assignments |
| --- | --- |
| Austin | Match Slurm jobs to their states, check resource limits, inspect a recorded build failure |
| Jane | Identify requests in email, check task deadlines, compare calendar times |
| Lorry | Check imported transactions, compare monthly spending, reconcile possible payments |

1. A lead that chooses `divide` uses `goal` to define up to five goals,
   the intent, assignments and up to three possible causes. Investigating
   a cause uses the same tools and review loop as any other question.
2. A direct lookup goes straight to evidence review unless an analyst
   can request a relevant follow-up. For divided work, each `assistant`
   call sees the question, its assigned focus, limited
   context and its own observations. Pages stay with their assignment.
   The assistant supplies a short finding, uncertainty and citations.
   Other reports and private chat history stay outside this call.
   An assistant can request a next page with unchanged filters or details
   for a Slurm job ID present in both the question and the records. The
   worker offers fixed choices and allows up to two such follow-up reads
   per specialist turn within the existing read budget. These follow-ups use fixed options. Assistants
   cannot run commands or change data.
3. The lead judges the reports against the original observations in
   `verify`. Each goal needs support. Citations must cover every checked
   source, requested month and currency pair, and required page. For proposed causes the
   lead checks evidence for and against each explanation. An unsupported
   cause or conflicting reports can trigger another lookup. If the combined
   records exceed the context window, Luv can first check each finding
   against its complete assignment. Only approved findings can stand in
   for those records. The worker keeps the originals for local checks.
4. The lead writes an answer. Python checks recognized Slurm job and state
   pairs, monthly amounts, currencies, categories and changes. It computes
   supported differences in integer cents. These checks cover common
   phrasings and cannot establish causality or validate arbitrary prose.
5. Luv makes a separate `final` call to check the exact draft against the question,
   goals, checked facts and fresh observations. The verifier receives
   the original evidence or individually approved findings. It does
   not receive the lead's verdict. Approval requires all supporting
   citations and a model score of at least 80/100.
   The rubric assigns 50 points for evidence, 30 for coverage and 20 for
   clarity. The score cannot override a rejection or a failed evidence check.
   Luv can request a revision, ask for another read or
   declare insufficient evidence. The worker allows one rewrite and up to
   two rounds of additional reads across both reviews. A revised answer
   must pass review again. Only assistants with new observations rerun.

If the final verifier requests more evidence, Austin can refresh one
isolated live query once. The replacement gets a new read ID and timestamp.
The worker retires the old result and its citations and repeats review.
If the refresh fails, the worker reports the failure and withholds the
old state. A paginated queue or a read with dependent results cannot be
replaced in isolation.

For an unfiltered count of tasks, calendar events or jobs, a specialist
can choose the `count` intent. The worker follows all pages and validates
the total against the records. It retains full rows for unfamiliar wording.
For explicit count-only questions, the worker can give reviewers validated
page counts, IDs and totals while keeping full records for the current
turn. Separate calendar ranges each have their own sequence of pages.
The worker renders the verified counts beside the dates. A lookup for
specific IDs can retain just the requested rows in the prompt. Requests for full lists or other details still need the records.
A local consistency check and final approval are recorded separately.
For a complete queue listing the worker checks page order, unique IDs
and the end of the list, then appends the ID list to the draft for review.
A repeated request for the same complete snapshot revalidates the pages
before a second review. It cannot grant approval.

In a joint request each specialist reviews its assigned question.
The original owner request still controls access and tool arguments.
Joint answers require approval of each specialist's contribution.
Luv also checks the combined answer. The team can make one targeted
recheck or revision. Without approval, only the individual checked
findings and limitations are shown.

A rejected draft stays private. When a check fails, the worker can ask for
clarification or mark the investigation incomplete. Missing pages, inconsistent ledger totals, unreviewed mail and
clipped evidence cannot establish a verified answer. The same model can
repeat errors across calls. A separate review adds a check, with no
guarantee of correctness.

For “Austin, why did the ncx-flo build fail?” the worker looks up the last
recorded build for the named registered project. Only a saved receipt on
the configured host can select a log. The model receives a fixed diagnostic
hint, status and scope. Raw log text and arbitrary paths stay outside
inference. Other job queries still depend on Slurm and recorded run data.

Exact slash commands and worker-generated receipts stay deterministic.
Use `/jobs` or `/flo status` for a quick status without Ollama. A single
plain-English lookup typically takes five calls including Luv’s routing
decision, plus one for binding if it needs inputs. Jane adds a scope
check before planning. The initial choice, progress check, analyst and
binder run with thinking off.
The [specialist token budgets](#specialist-token-budgets)
allow more space for analysis on larger windows. Check `/health jane` in
split mode for timings, verdicts and reductions in output limits.
Set `AGENT_DELEGATION=false` for the previous goal and evidence review,
or `AGENT_SUPERVISION=false` to disable both review layers. Restart the
worker or specialist services after changing the environment.

#### Specialist replies

Lorry offers typed spending, forecast and plan queries.
The lead must still select the read and get approval for the reply. If
planning fails, the worker withholds the answer. There is no free-form
budget advice fallback.
A category report compares the current month with up to six prior recorded
months. If spending is unusually low, it can flag a larger charge seen in
at least two prior months and a possible match within 10% elsewhere in
the same currency. These leads never change a total or a classification.
Questions about discrepancies and combined requests can still use the
full investigation loop.

Each read-only specialist turn allows up to 32 model calls, including
inference retries and nested helpers. Set `AGENT_MAX_CALLS` to change it.
The default time limit is 360 seconds, set by `AGENT_TURN_SECONDS`.
For a single specialist this clock starts when its reasoning loop begins.
For joint checks, the branches, recheck and synthesis share one budget
starting after routing. In the final 60
seconds new calls use fast mode. In the final 30 seconds the reviewer skips
optional corrective rounds. At expiry the worker discards late model output,
stops new reads and returns available reports marked incomplete. Checks
happen between operations and at stream boundaries. An in-flight tool or
blocking socket read can still take longer. Pre-authorized actions retain
their existing execution and receipt handling.

The worker watches for long stretches of thinking before the first visible
token. It allows 45 seconds from the first thinking chunk for goal planning,
selection and verification, and 90 seconds for a final explanation. It
checks elapsed time as chunks arrive, excluding model startup. These are
limits on thinking alone, not deadlines for the whole request.

If thinking runs over that allowance, stalls until a timeout before visible
output, or hits the generation limit, the worker discards the incomplete
response and retries that model call once with thinking off. Only that stage
stays in fast mode for the turn. Later stages retain their thinking setting.
Existing observations and required checks survive the retry. No tool or action is replayed. The next turn
uses the configured preference again. A repeated stage in `/health` with
`model_thinking_limit`, `model_timeout` or `model_output_limit` can indicate
this recovery even when the final answer succeeded.

The first full plan uses the specialist thinking setting. If scope validation
fails, the model gets one correction attempt with thinking off. The worker
streams full plans privately in both modes, so longer responses can keep
making progress within the turn deadline. A `Plan check` line in
`/health lorry` identifies rejected fields without exposing personal data.
The worker sends the approved answer to Telegram. A
timeout leaves unapproved answers and transaction rows private. A repeat
lookup of page 1 with the same filters counts as the original read.
With history
enabled, the specialist keeps an incomplete question and the names of its
checks in short-lived context for follow-ups. It rechecks the source for facts.

- “Austin, which of my array jobs are waiting for resources?” Austin can
  page through the queue and inspect a specific array task by ID.
- “Jane, compare emails from Sam with tomorrow's meetings.” Jane can
  review mail and inspect calendar dates and end times. Mention mail
  explicitly for a Gmail review. A calendar search covers up to 32 days.
- “Lorry, what was my January 2020 USD total at ABC?” Lorry can search
  imported transactions by currency, date, merchant, category and amount.
  Totals cover all matching rows. A page holds ten rows.
- “Jane and Austin, check my calendar for tomorrow and my Slurm queue.”
  Luv can divide work across specialists and local inspections. Each
  specialist receives the original question and a focused objective
  without chat history and returns an answer with structured evidence. Each source ID
  belongs to one specialist. The report links goals to successful reads
  and includes the review verdict, time, failures and outstanding checks.
  Depending on the source, it can also include date ranges, currencies,
  totals, page counts and Slurm states. The evidence fields exclude raw
  rows, event handles, filter arguments, mail bodies and log text.
  Specialists' answers and goal descriptions may contain personal details.
  Luv checks the references before combining reports. When a report
  is incomplete, inconsistent or unavailable, each role gets space in the
  reply and Luv skips synthesis. Joint consultations do not create or
  replace a specialist's private investigation.

#### Joint checks and follow-ups

Try “Jane and Austin, can my production run finish before my presentation?”
Jane can check the calendar and Austin can inspect the cluster. A queue
snapshot alone may leave the finishing time unknown. Ask for mail explicitly
to include a Gmail review.

Luv can assign two to six read-only checks in a single plan.
For example, “Check Lorry's health and my spending” combines a local
health check and a ledger lookup. Each branch needs its own citations.

For “Use my calendar trip dates to total my spending”, Luv can make
Lorry's assignment depend on Jane's calendar check. Jane must return one
verified event from a complete calendar result. The worker converts its
end to the last included local date and passes only the inclusive dates
to Lorry. Spending lookups are restricted to that interval. If you also
ask for a comparison with a saved budget, Luv can give Lorry a second
objective that permits a separate budget or plan lookup. Ambiguous,
missing or stale dates block the lookup. If a recheck changes the dates,
the worker discards the old totals. This is the only supported transfer of
evidence between specialists.

By default independent specialists start in parallel in both worker modes.
Each gets its own read-only turn. With `SERIAL_INFERENCE=true` only one
worker model call runs at once. Set `TEAM_PARALLEL=false` to run entire
branches sequentially. Update all worker modules together so the coordinator
and specialist services use matching report formats.

Luv accepts reports tied to the requested role, job and check. A
specialist can request a peer check, or Luv can request one when
reconciling results. A joint request gets **one extra consultation total**.
The recipient keeps the original question and assigned objective, with
a fixed focus on timing, coverage, current status or financial totals.
Peer answers and proposed commands stay outside that specialist's turn.
The new report replaces the earlier one. A recheck cannot delegate again.

The coordinator treats reports older than five minutes from consultation
start as stale. This is an age limit on the lookup, not a guarantee of
fresh upstream data. If possible it uses the extra consultation to refresh
a stale report. It skips new follow-ups in the last 30 seconds of the
shared `AGENT_TURN_SECONDS` budget. Blocking reads may run longer.

The final review checks dates, scope, units and disagreements. Python
requires the supporting reads cited for every goal from each role and
rejects disjoint date ranges for explicit
same-day or same-month requests when comparable ranges are available.
Luv checks recognized monetary amounts in the combined answer against
Lorry's approved figures and their periods when available. The model
judges other semantic conflicts. With delegation enabled the
combined draft needs its own final approval against the specialist reports.
If that approval fails, the combined draft is withheld. When checks remain unresolved,
Luv returns labeled results in role order, flags incomplete findings and
withholds expired answers. Only the coordinator sends a Telegram reply.

The worker validates each call against the selected tool's fields. It
keeps SQL, shell commands and approval tokens out of model control.
Explicit commands, approval prompts and file processing retain their
direct handlers. A budget change has a separate receipt even if the last
model call fails. Use slash commands for raw reports.

#### Compare performance and answer quality

See [the benchmark guide](BENCHMARKS.md) for the measured packing results,
model and context comparisons, optional local tokenizer setup, and regression
reports. Run from the project checkout. The offline check needs no Ollama
server or worker credentials.

```bash
python3 benchmark_agents.py --offline --contexts 16384 32768 --repeat 20 --output packing.json
```

#### Test the configured local model

For a quick check of the worker without Ollama, run
`python3 -m unittest test_runtime test_semantic_scope test_delegation`.
Use `python3 -m unittest discover` for the full regression suite.

To measure how well the local model selects tools and fills their inputs
on the first attempt, run `python3 eval_ollama.py --intents`. These
English and Russian prompts cover all three specialists. The evaluation
gives Luv each question without a specialist name, then checks the
destination, first selected tool and arguments before tool execution.
See [the benchmark guide](BENCHMARKS.md) for interpretation.

From the checkout with the worker environment loaded, run
`python3 eval_ollama.py`. It uses your local Ollama model, temporary
databases and synthetic service results. It sends no Telegram messages
and requires no cluster or Google connection. It prints the answer,
checks used, latency and pass criteria for each scenario. Compare
`AGENT_CONTEXT_SIZE=16384 python3 eval_ollama.py` and
`AGENT_CONTEXT_SIZE=32768 python3 eval_ollama.py` on the same model host.
Each case reports generation counts and context reductions when available.
Review the answers alongside the scores. The finance cases include a broad spending
question, a category lookup with final review, a narrower follow-up and a disputed
payment without a saved target. They also test a dated transfer, a
month-specific budget draft and a misspelled planning request.
Text checks can miss a good paraphrase
or accept a misleading answer. The regular unit tests supply simulated
model decisions and run without Ollama.

| Agent | Role | Try it |
| --- | --- | --- |
| Austin (`/austin`) | Irish cluster operator with a sharp sense of humour and a foul mouth | “Austin, show my jobs” or “Austin, update the ncx-flo project from git” |
| Lorry (`/lorry`) | A meticulous accountant who calls out overspending | “Lorry, show my spending for 2026-12 USD” |
| Jane (`/jane`) | A cheerful secretary who helps you plan a busy day | “Jane, show my tasks” or “Jane, what’s on my calendar?” |

“Austin, how are my jobs?” can use a first-page snapshot. Counts describe
up to ten visible rows and array tasks may share a row. Use `/jobs count`
for the full running task count. For a run literally named `jobs`, use
`/flo PROJECT jobs status`.

For a diagnosis, try “Austin, why did FLO ncx-flo/run42 fail?” or
“Austin, why did job 123_7 fail?” Austin checks the run checkpoint or
array task first. “Why did it stop?” can reuse a single recent reference
and read its state again. A different active run does not replace an
explicit historical target. Diagnosis is read-only.

Ask “Oi Austin, what’s the progress?” or send `/flo status` for the active
production run or recent results. During array jobs, Austin checks Slurm
accounting and marks tasks without records as unreported. Ask for the running task
count to include it in a status check. Use `/jobs` for individual
rows. You can ask “What’s the status of flo task?” or “Where’s the report?”
without repeating the run name for an active automation. “How’s the FLO
task going?” and “Is FLO run42 done?” use the same planning flow. A specific
run must match a recorded run. If several projects use the same name,
send `/flo PROJECT RUN status`. For a separately submitted job, use `/jobs ID`.

Say “Austin, please run flo auto for ncx-flo”. Austin asks for the new
run name before preparing a preview. If you reverse the parts of a registered
name, Austin can suggest the matching project. Check the name in the preview
before approving.

Austin also recognizes “what failed” and “show my projects”. Jane recognizes
“show my agenda” and “check my mail”. Luv sends the replies and alerts. The worker
formats financial totals, reminders and approval previews directly.

For general advice, try `/jane Help me break a big project into three steps`.
Austin and Jane use local Ollama and keep separate chat histories on the worker.
Ask “Jane, did I miss anything in Gmail?” for a mail review. Do not paste account details or private mail
into chat. You can omit the name and let Luv choose.

### Answer a follow-up

A pending chat is a hint. For example, if Jane asks a question, you can
still ask “What’s the status of flo task?” and Luv can consult Austin.
The worker also remembers recent job IDs, FLO targets, calendar event IDs
and monthly summary currencies for up to 30 minutes. Try asking
“Who organized that?” after viewing a calendar event or “And February
2026?” after `/month 2026-01 USD`. The worker saves these references and unresolved
questions in `~/.local/share/ornith/history.state.db` after the relay
accepts the response. They survive a worker restart. Jane keeps event
references in presentation order when the model supplies event handles
or quotes the titles. Send `/clear` to remove this state. Set
`HISTORY_MESSAGES=0` to disable it.

#### Resume an investigation

After delivery, the worker keeps one investigation per specialist in
`history.state.db` for 30 minutes, including across restarts. An ordinary
lookup can change the current topic without replacing that investigation
or extending its expiry. The next investigation for that role replaces it.

- After “Austin, investigate why my jobs failed”, try “What about the other
  jobs?” or “Does that explain all of them?”
- After switching topics, name the specialist explicitly, for example
  “Lorry, resume the investigation” or “Jane, continue”.

The saved record includes the original request (up to 1,200 characters),
up to three recent follow-ups, goals, source summaries, unresolved checks
and the latest review outcome. These records can contain sensitive details
and financial totals. The specialist uses the record to plan fresh checks.
Resuming a comparison restores the requested months, comparison
dimensions and any explicit pairs. Previous citations cannot satisfy a
new review. Resuming does not grant permission to write or open Gmail. Mention mail explicitly in a new request
when needed. Use `/clear` to remove these records or `HISTORY_MESSAGES=0`
to disable investigation memory. The database updates automatically.

#### Persistent specialist memory

Persistent memory starts **off** for each specialist. Update the VPS relay
and worker together, starting with the relay. Send these commands in the
owner's private chat. Replace Austin with Jane or Lorry as needed.

| Command | Effect |
| --- | --- |
| `/memory Austin on` | Enable saving and recall for Austin. |
| `/memory Austin prefer Show runtime in minutes` | Save an explicit preference. |
| `/memory Austin list` | Inspect status, dates, entry IDs and text. Use `list 2` for the next five entries. |
| `/memory Austin search merge quota` | Show up to five matching entries. |
| `/memory Austin correct 12 The scratch volume is shared` | Replace entry 12 with an owner correction. The old text leaves the archive. |
| `/memory Austin forget 12` | Delete one entry belonging to Austin. |
| `/memory Austin off` | Pause saving and recall. You can still inspect and erase entries. |
| `/memory Austin clear` | Delete Austin's persistent entries and switch his memory off. |

The worker saves up to 100 complete, reviewed investigations per enabled
specialist after relay acceptance. Each contains a UTC date, the first 200
characters of the request, 240 of the answer and up to 80 of the tool names.
These excerpts may include sensitive information. They expire after 30
days. Expired records are excluded immediately and removed on a subsequent
write or memory command. Preferences and corrections are explicit owner
notes, up to 12 per role and 180 characters each. Correcting an investigation
turns it into a note that stays until deleted. Corrections appear on matching
queries. Newly corrected preferences still apply across topics. Older
corrections lack the original entry type and appear only on matching queries.
The model cannot save notes.

A supervised lookup can use up to two relevant earlier investigations and
four notes to plan fresh checks. Search uses a temporary SQLite FTS5 index
with English stemming and a word-matching fallback. Recall favors the newest
episode for an identical request. It skips hints naming a different explicit
job ID for Austin or a different ISO month for Jane and Lorry. Answers can
use notes for preferences.
The verifier gets no archive entries. Historical matches cannot satisfy a
required read. The worker drops saved hints before removing current evidence
to fit the context window. Joint consultations, pre-authorized actions,
general chat and fixed command responses do not use this archive.

The archive is plain text inside `history.state.db` on the worker PC.
Memory commands and replies pass through the VPS and Telegram. Deleting an
entry leaves separate recent chat and 30-minute follow-up records intact.
Use `/clear` to remove all persistent entries, turn off all three archives
and clear the usual conversation state. Lorry's separate finance dialogue
has its own controls. `/forget` and `/lorry reset` also clear and
disable Lorry's archive. Setting `HISTORY_MESSAGES=0` suspends archive
saving and recall without erasing existing entries. The controls do not
remove Telegram messages or backup copies.

#### Reply to a pending question

The relay remembers one delivered question per agent for 30 minutes,
including across restarts. Telegram **Reply** identifies the pending
question. Luv receives the agent and question type as context and decides
whether your new message continues it. A reply like “RUB” or “8” stays
plain text. Use `/memory` to see pending questions and `/cancel` to clear them.

For predictable results, send the full command. For example, use
`/build ncx-flo` for a build preview, `/schedule 8 preview tomorrow 14:00`
to check a calendar entry or `/forecast RUB` for a forecast. Use the
approval buttons for cluster changes. Uploads and approvals expire after
ten minutes.

## Accountant and secretary

Both assistants run on the worker PC. Basic commands work without Ollama and SSH.
Send `/help lorry` or `/help jane` for examples. Use the commands below so
you can work directly with saved records. See Lorry’s model access below.

### Install on the worker PC

Update the relay and worker first. If upgrading from a version that only
installs three Python modules, pull the new installer before starting it.
Run as the worker user with Python 3.12 or later and the Python venv package.

```bash
cd ~/cluster_bot
git pull --ff-only origin work
bash install-worker.sh
bash enable-personal.sh
```

The last command creates a private Python environment and restarts the
worker. Repeat it if `personal-requirements.txt` changes. Set `PERSONAL_TZ`
in `~/.config/ornith/worker.env` to an IANA time zone such as `Europe/Paris`.
Restart the worker after changes. The default is the PC's local time.

**Privacy.** The PC stores entries, budgets, task titles and reminder records
in `~/.local/share/ornith/personal.db`. This file is private to the user but
is not encrypted. Protect the PC and backups. The chat command `/clear` does
not remove this database. Telegram and the VPS see bot messages, including
summaries, task titles, calendar reminders and any attached files. Telegram
bot chats have no end-to-end encryption. Never send bank logins or Google
credentials. Use a local import if the statement contains sensitive data.

### Import a PDF or Excel statement

Use an unlocked, text-based `.pdf` or a plain `.xlsx` file. Use one account and one currency per file.
Choose a short nickname for the account instead of its account number.
For a private import, run this on the worker PC with your own path and currency.

```bash
~/.local/share/ornith/personal-venv/bin/python ~/cluster_bot/personal.py ~/Downloads/statement.xlsx USD checking
```

Replace `statement.xlsx` with `statement.pdf` for a PDF.
To import in Telegram without a caption, follow these steps.

1. Send `/lorry` in your private bot chat. A name alone goes to Luv.
2. Send one PDF or Excel document within ten minutes. Leave the caption empty.
3. Lorry checks for an account number and lists the accounts on the worker.
   Reply within ten minutes. Send `/account RUB checking` to use that existing account
   or `/account new RUB savings` to create one. Use your currency and a nickname.
   Never type your bank account number into chat.

Plain `/lorry` asks every time. To choose the destination in advance, send
`/lorry RUB savings` before the file or use the caption `/statement USD checking`.
These shortcuts select or create that account for one file. Use `/cancel` to
clear the pending upload and queue.

Lorry checks for a full numeric account number in the PDF or Excel header,
for example under `Номер счёта` or `Account number`. The worker compares a
keyed hash (HMAC-SHA256) and saves it with the import. It keeps the key in
the private database. Lorry suggests the matching nickname and blocks a
conflicting number or nickname in the same currency. Masked numbers, card
numbers and unsupported layouts require manual selection. For an older
account, import a known statement again to teach Lorry its number.

The relay can download a file twice, first for account selection and then
for import. It keeps the Telegram file ID while waiting for your choice.
Telegram may retain the original document, including any account numbers.

**PDF statements.** Use a PDF with selectable text, up to 5 MiB and 100 pages.
For Russian debit card statements with “ДАТА ОПЕРАЦИИ (МСК)” and
“СУММА В ВАЛЮТЕ СЧЁТА”, include all pages with the RUB account summary.
Lorry pairs each transaction with its description and ignores the running
balance. A plus sign marks a credit. Unsigned charges count as debits.
Both totals must match “Пополнение” and “Списание”. Use a separate account
nickname for each account, for example `Lorry RUB debit-card`.

For other layouts, use one header line and one line per transaction.
Each row must start with a date in YYYY-MM-DD or DD.MM.YYYY format.
Use Description and a signed Amount, or separate Debit and Credit columns.
The reader ignores a labelled Balance column. Positive amounts count as credits.
Use the currency from the statement in your caption. Check the transaction
count and totals against the original, especially on your first import.
Bank layouts vary. Image-only scans, locked files and other multiline tables
are unsupported. Use a local OCR tool first for scans and verify the text.
If you already installed the Excel reader, rerun `bash ~/cluster_bot/enable-personal.sh`
after updating the PC and relay.

**Excel statements.** Lorry reads all visible sheets with transaction headers.
Keep one account per workbook. Remove overlapping transaction tables or use
stable transaction IDs. Hidden sheets and sheets without recognized headers
are skipped. Put the header in the first 50 rows and the data
in the first 80 columns. Keep the workbook below 5 MiB and 20,000 entries.
Remove totals, footers and formulas. English and common Russian column names
are supported. For Alfa Bank exports, Lorry uses the operation date and the
amount in account currency. Leave the bank signature and page number in place.
Lorry includes pending HOLD charges in spending and shows their count. Check
for reversals or changed amounts after settlement. This example uses sample data.

| Date | Description | Amount | Currency | Transaction ID |
| --- | --- | ---: | --- | --- |
| 2026-12-01 | Salary | 1200.00 | USD | t1 |
| 2026-12-02 | Supermarket | -46.25 | USD | t2 |

**Multiple months.** You can import a whole year in one PDF or Excel file.
Lorry uses each transaction date to assign its month. For more than three
months the reply lists income, spending and net by month, newest first.
If the reply reaches the Telegram size limit, older months are still saved.
Use `/month 2026-12 USD` to see categories and the budget for one month.

Use Excel dates, YYYY-MM-DD or DD.MM.YYYY. Positive amounts are credits.
Negative amounts are spending. You can replace Amount with Debit and Credit.
Use up to two decimal places. Currency and Transaction ID are optional.
Keep the same account nickname when importing overlapping statements.
Without transaction IDs, matching uses date, amount, description and occurrence
within the file. Check identical purchases when importing partial statements.

| Command | Action |
| --- | --- |
| `/month 2026-12 USD` | Show income, spending by category, net income and a possible saving. |
| `/budget 2026-12 USD 750` | Set a spending limit for that month. Check the balance after imports or with `/month`. |
| `/entries 2026-12 USD 1` | Review 15 transactions. Increase the page number to see more. |
| `/category 17 groceries` | Correct the category of transaction 17. |
| `/category 18 transfer` | Exclude one transfer entry from both totals. |
| `/transfer 18` | Look up the opposite entry or list up to five possible matches without changing the books. |
| `/transfer 18 29` | Mark both sides of a transfer. Use equal and opposite amounts in the same currency from different accounts. |
| `/transfer review` | Check existing entries again and show up to 12 recent automatic matches. |
| `/accounts` | List account names, dates and transaction counts. |
| `/undostatement RUB checking` | Ask for the original file and preview removing one import. |
| `/clearaccount RUB checking` | Preview clearing every transaction for this currency and nickname. |
| `/export 2026-12` | Send December transactions across accounts and currencies as a CSV attachment. |
| `/ledger` | Rebuild and send the full Excel workbook as a Telegram attachment. |

Categories use keywords. Check the results, especially transfers and refunds.
Refunds count as credits. Net income is credits minus spending. The budget
uses gross spending. The summary combines accounts in one currency and never
converts between currencies. Balances reflect only the statements you import.

### Correct a statement imported into the wrong account

1. Send `/accounts` to find the exact nickname.
2. Send `/undostatement RUB main-alfa` and attach the same original file
   without a caption. Lorry verifies the file and its transactions.
3. Check the number of transactions, dates, credits and debits. Send the
   exact `/confirmcleanup` command from the preview within ten minutes.
4. Send `/lorry`, upload the file again and select the correct account.

Lorry keeps transactions shared with other tracked statements. Earlier
versions did not record these links. If Lorry warns about older imports,
re-import the other original statements under the correct nickname first.
This protects identical rows. Then request a fresh preview.

Use `/clearaccount RUB main-alfa` only to start that account over. It also
requires confirmation. Both commands remove the selected import records
and keep budgets, saved rules and other accounts.
Only the latest preview works. Changes to the account invalidate it.

### Reset all transactions

Send `/lorry reset` as a standalone message in your private
bot chat. **This immediately clears every account and currency without a
confirmation step.** It removes transactions, account number matches and
import records. It cancels pending account selection and cleanup previews.
Existing exports and backups remain on disk. You can import the same files again.

Budget limits, saved classification rules, finance chat history and Jane's
tasks stay in place. To remove just one statement, use `/undostatement`.

### Use one budget for several accounts

1. Send `/lorry RUB main-alfa` and attach the first account statement.
2. Send `/lorry RUB debit-card` and attach the second account statement.
3. Send `/month 2026-12 RUB` to check the combined totals and account breakdown.
4. Set one monthly limit for both accounts with `/budget 2026-12 RUB 75000`.

Use the same nickname every time you import from that account.
Lorry rejects an identical file already imported with this feature under a
different nickname in the same currency. Review transfers with `/entries`.
The remaining budget is the
monthly limit minus recorded spending. It does not represent your bank balance.

Lorry excludes transfers between your own accounts from income and spending.
An explicit description such as “Внутрибанковский перевод между счетами”
is enough even when you have imported only one side. For less specific
descriptions, both entries must mention a transfer. A saved transfer rule
also counts as evidence for the outgoing side. A debit on the sending
account should have a credit on the receiving account. Lorry matches a debit
and a credit in different accounts only when the amounts and currencies
match, the dates are at most one day apart and each entry has one possible
match. Fees and purchases still count as spending.

Two unrelated transfers can look alike. Use `/transfer review` to check the results.
Correct a false match with `/category ID CATEGORY` or use `/transfer ID ID`
to mark a missed pair. Lorry keeps your manual corrections.

SQLite holds the live ledger. Only `/ledger` rebuilds
`~/.local/share/ornith/lorry.xlsx` on the worker. The workbook has three
sheets for monthly budgets, account totals and individual transactions.
It includes all existing records from the local database. Use `/ledger`
to refresh it without uploading another statement. The worker keeps an unencrypted local copy. Edits to the workbook are overwritten on the next refresh.
Make corrections through the bot. If the export fails, the database keeps
the changes. Run `/export YYYY-MM` to replace `lorry-YYYY-MM.csv` in the
same directory. The UTF-8 file includes transfers, signed amounts and a
currency column. Empty months produce a header only. Both commands also send the
requested file through the relay to the owner’s Telegram chat. The relay
accepts files up to 20 MiB. Larger exports stay on the worker. If delivery
is unconfirmed, check the chat before repeating the command. Earlier copies
may include records you have since removed. Backups and `providers.json`
stay on the worker.

The worker checks hourly and saves one SQLite snapshot per local day to
`~/.local/share/ornith/backups/personal-YYYY-MM-DD.db` when the database exists.
It keeps the seven latest snapshots. Each contains the entire personal database,
including tasks. Protect these unencrypted copies. A reset leaves them intact.
Copies on the same disk cannot protect against disk loss.

### Forecast bills and money left to spend

Send `/forecast RUB` or ask `Lorry, how much free money do I have?`.
Lorry also shows a short forecast after a statement import when a past
month is available. The forecast combines all accounts in one currency.

Lorry averages income over the last six recorded past months. Refunds
and internal transfers do not count as income. A lower monthly budget
limits the amount available. Lorry subtracts current spending, estimated
unpaid bills and the remaining cost of necessities in each category.
He shows a shortfall if these costs exceed the amount available.
Without income history, a saved limit shows only room in the budget.

Estimated payment dates use past transaction days. Lorry looks for charges
in consecutive months. A matching payment this month counts as paid. Check
the dates and amounts against your bills. Partial statements, one-time
income, missed transfers and changes in your payment schedule can affect the
estimate. It does not show the balance available in your bank accounts.

### Review similar vendors

Use `/vendors` to review existing statements across all accounts, or
`/vendors RUB checking` for one account. Lorry groups purchases separately
by account and currency. He checks for repeated charges even within one
month. Use `/recurring RUB` for charges in consecutive months.

Lorry compares merchant names after removing common variations such as
terminal numbers and location suffixes. For example, `gazprom*123*gpn moskva rus`
and `gazprom gpn` can match. Check the examples before setting a rule.

After a manual `/category` correction or an import, Lorry rechecks uncertain
purchases and model guesses against your corrections. If your answers for
a vendor disagree, he stops applying that inference. Individual corrections
stay in place.

### Investigate spending

Ask “Lorry, please check how much did I spend on gas each month?” or
“Which week had the highest grocery spending in 2026?” The local model
chooses a spending category, grouping and filters. Python sums imported
debits in integer cents, excluding transfers. A single spending series
includes a worker-generated table alongside Lorry's interpretation. With
supervision and delegation enabled, the verifier sees the exact draft
including the table before approval.

For example, “How much did I spend at Shell each month?” requires a
merchant filter and monthly grouping. The worker restricts the model's
allowed inputs when it recognizes explicit filters. For two stores, use
“at Shell and at Aldi” so each needs a separate check and citation. Quote
multi-word names such as “at `"Shell Oil"` each month”.

Group by week (Monday start), month or year. You can ask for changes
since the previous recorded period, or the highest periods including ties.
Optional filters include inclusive dates, currency, account and merchant.
Each currency stays separate. Zero means the ledger has entries for that
period and currency but no matching debits. Missing periods are unknown.
Statements and boundary periods may be incomplete. Incorrect category
tags affect the totals. Each page contains up to 36 rows, newest first.
For long ranges, specify a year or ask for a particular page.

For broad questions about living costs, Lorry can retrieve monthly totals
across all categories, a subtotal using essential category preferences,
and the largest debit. These are imported expenses excluding transfers.
The current month is the default. Specify a currency if you keep several.

When a payment seems missing, give the approximate amount. Lorry can
check the current and six prior months across all accounts, including
transfers, without a saved plan. All model tools take amounts in currency
units with up to two decimal places. The recurring comparison defaults
to a 10% tolerance. It shows the two closest candidates per
month and the count of matches. Matching amounts alone cannot confirm
a payment's purpose. A past payment estimate does not authorize a plan edit.

For a specific payment, give the amount and date. Lorry can compare
exact debits on that date and within three days on either side across
all accounts, including transfers. The comparison stays in one currency
and never changes the requested category total. If the explanation fails,
the payment check can still report candidate IDs, dates and categories
without forwarding bank descriptions. A missing match leaves payment
status unresolved.

Ask “Lorry, my housing expenses look suspiciously low. Can you investigate?”
or “Lorry, why was gas spending high in January 2022?” Lorry can
assign a category breakdown and a cross-check to separate assistants.
Both tools accept the category and month. The lead can also request
saved plans, forecasts and recurring merchants within the read limit.

The cross-check looks at the requested month and the previous six across
accounts. It defaults to this month when you omit the period. It flags similar merchant labels and amounts within 10% of the
three largest distinct charges in that category, including transfers.
A match is a lead to verify. Months without imported debits may reflect
incomplete statements. If Ollama fails, Lorry shows the available checks. Investigations use a read-only SQLite connection
for lookups and cannot reclassify transactions or edit plans.

### Declare monthly rent

Ask Luv to investigate a rent payment or draft a housing target. To
save a recurring target, send `/plan 34000 RUB housing monthly`. A plain
statement about your rent leaves the plan unchanged. Use `/category 4030 housing`
for a verified payment or `/classify 4030 housing` for a merchant rule.

### Refresh merchant categories

Send `/classify` without an ID to check all accounts. A request in prose
can produce advice or a draft. Only the explicit command starts the scan.

To investigate a missing recurring payment, say “Lorry, I pay Alex Smith
34,000 RUB every month”. Lorry checks imported debits across accounts,
including transfers, for the current month and six prior recorded budget
months. Add “around the 3rd” to specify a monthly due date. Otherwise Lorry
estimates the day from past name matches within 10% of the amount when
at least two months and a majority agree within three days. Lorry lists
name matches at any amount separately from other labels within ±10%.
Within each month it favors payments within three days of the due date,
then closer amounts. A due date beyond month end uses the last day. It never adds missing payments or changes categories during a check.
Use `/category ID housing` only for a verified individual expense.
No statement upload is needed. The refresh
keeps individual corrections, learned corrections, saved vendor rules, transfers
and incoming money. It reports how many purchases changed. New imports use
these mappings automatically.

### Confirm a budget

Lorry saves confirmed spending plans locally in SQLite. Use a decimal
amount without thousands separators, a currency, a category or `total`,
and either `monthly` or a specific month.

- `/plan 200000 RUB total monthly` sets a recurring overall limit.
- `/plan 40000 RUB housing monthly` sets a recurring category target.
- `/plan 42000 RUB housing 2027-01` overrides that target for January.
- `/plan remove RUB housing 2027-01` restores the recurring amount.
- `/plan remove RUB housing monthly` removes the recurring target.

Forecasts reserve the unspent part of each target in place of the
historical estimate. Plans never create charges.

“Oi, Lorry, what’s the budget for January?” reads the saved plan and
limits for that month. If the ledger has several currencies, each has a
separate report. “Okay, please plan 45000 as a housing for January”
produces a one-month draft.
If several currencies are available, Lorry can ask which to use. Luv
interprets a reply such as “RUB” in context. To save the draft, use the
full command, for example `/plan 45000 RUB housing 2027-01`.

For less structured phrasing, Lorry can draft a target for confirmation.
For example, “Lorry, put aside 8500 RUB for utilities in January” can
produce a one-month draft. A month name without a year resolves to the
current or next occurrence. Check the displayed year, amount and category
before sending the suggested message to save it. If the draft lacks a
period, Lorry asks whether you mean one month or every month. A draft
alone never changes the plan.

| Names or transaction details | Category | Default |
| --- | --- | --- |
| Lavka, VkusVill, VV, Diksy, Diksi, Dixy, Magnit, Pyatyorochka, Perekrestok | groceries | essential |
| Yandex Eda, Yeda, Eda | dining | flexible |
| Gazprom, Lukoil, Lukoyl, Tatneft, Rosneft | gas | essential |
| Gosuslugi | fees | flexible |
| Yandex Go, Go | taxi | flexible |
| Metro, train, bus fare, transit merchant codes | public transport | essential |

Use `/classify 42 public transport` to set a vendor rule. You can still use
`transport` for other travel costs. Public transport inherits an existing
transport preference until you give it a separate one.

### Answer a question about a recurring charge

After importing a statement, Lorry may ask about one repeated charge.
The question shows the latest transaction ID next to the merchant, the
account nickname, charge count, total and up to three examples. The forecast also shows the latest
ID for each listed charge. Telegram and the VPS can see these details. You can answer in your next message within 30 minutes, even after a restart.
For an older question, use Telegram **Reply** on that question or give the ID.

For example, send `/classify 2601 transfer` or `/classify 2601 groceries`.
Check the transaction ID and the merchant before sending. A plain-language
reply can produce a suggestion. Confirm it with the full command.
An unmatched credit may still count as income.

| Answer | How Lorry will treat matching charges |
| --- | --- |
| `housing` | Reserve a bill and show the estimated date. |
| `groceries`, `transport`, `gas` or `public transport` | Include the cost in everyday necessities. |
| `fees`, `other` and remaining spending categories | Default to flexible spending. |
| `transfer` | Exclude matching outgoing transfers. Review incoming entries separately. |

The type is optional. Override the default with
`/classify 2601 fees essential` or `/classify 2601 utilities bill`. Lorry uses your saved essential
or flexible preferences for non-housing categories. Existing vendor rules
stay in place. Run `/vendors` to recheck earlier purchases for name variations
such as an extra country code or a terminal number.

Use `/recurring RUB` to review later, including charges from earlier
imports. For example, `/classify 42 groceries` uses transaction 42
to identify the merchant. You can also use `/classify #42 groceries`.
Send `/classify` for all categories and the next charge to review. If there
are no pending questions, it lists up to five recent expenses with IDs. You can
change an answer by classifying the same ID again. The rule applies to
matching debits on that account in that currency, including earlier
entries. Individual corrections made with `/category` or `/transfer`
after this update take priority. Use `/forecast RUB` to see the revised estimate.

Until you answer, Lorry reserves an unconfirmed charge if it appears once
per month and the largest amount is within 15% of the smallest. Check
variable charges with `/recurring`. Merchant names can change and two
purchases at the same merchant can serve different purposes.

### Ask Lorry about your budget

After updating both machines, run `bash ~/cluster_bot/enable-personal.sh`
on the worker again to install Matplotlib.

- `Lorry, what's my budget?`
- `/lorry What spending can't I avoid? RUB`
- `/needs transport flexible` or `/needs groceries essential`
- `Lorry, where could I save money over the next month? RUB`
- `/chart RUB 12`

Use one currency per question. You can omit it if you have only one.
Lorry averages the last six recorded past months by default. Ask for 1 to
24 months. Missing months do not count. A category with no purchases in a
recorded month counts as zero. Check the dates because partial imports count
as recorded months. If only the current month exists, Lorry shows it separately
without estimating a monthly budget.

The estimate is average spending capped at average income when credits exist.
It never changes a saved limit. Housing, utilities, health, groceries and
transport start as likely essentials. Your category choices apply across
accounts and currencies until you change them. Lorry keeps the last eight
finance exchanges on the worker. Send `/forget` to clear that history
and those choices, including merchant rules. Existing entry categories and
budget limits stay in place.

**Learning statement layouts.** Lorry tries the built-in readers first.
For an unfamiliar table in a Telegram upload, local Ollama can map candidate
column headings to positions. Lorry masks digits in the headings. Python
checks the positions, reads each transaction and compares gross credits and
debits with recognized statement totals before excluding transfers. The
supported totals include Alfa's Поступления and Расходы, Total credits and
Total debits. A mismatch cancels the import. Check the amount columns and
the statement period before retrying.

Lorry checks the first 50 Excel rows for a known transaction header before
asking Ollama about an unfamiliar table. He can reuse a verified mapping
across accounts with the same currency, format and column headings.
Check the inferred column numbers in the receipt.
If totals are missing, verify the import with `/entries`. AI mapping can
make mistakes. Dates, amounts and PDF text still need to meet the reader
requirements above. Rename ambiguous columns in a copy if needed.

**Vendor review.** Run `/classify` to check the whole ledger. Telegram imports
check the destination account. Lorry collects unique merchant names and
applies existing rules first. He sends unfamiliar names to local Ollama in
batches of eight, with digits masked and names shortened to 48 characters.
The first pass proposes a provider and spending category. The second checks
the proposals against related names. Two confident, matching category
decisions update eligible purchases. These estimates can be wrong.
Use `/category ID CATEGORY` to correct one purchase.

For monthly totals you can ask “What did I spend in January 2026 USD?”
or “What did I spend at ABC in January 2026 USD?” Merchant searches match
text in imported descriptions. Without a month they cover all recorded
months. Transfers are excluded.

Ask about a charge in prose for a suggestion. Verify the entry ID and
send `/category ID CATEGORY` for one entry or `/classify ID CATEGORY`
to apply a rule to matching aliases in that account and currency.
Saved rules, individual corrections, income and transfers
stay protected. The worker saves each batch in the local database. Retry
`/classify` after an interruption to resume. The first full scan can take
time on a slow model. Telegram shows batch progress.

The `/ledger` command also writes a private provider list to
`~/.local/share/ornith/providers.json` beside `lorry.xlsx`. It contains masked
merchant names, proposed provider names, categories and counts. It does
not include amounts or transaction dates. Do not share it publicly.

For advice, the model receives your question, recent finance exchanges,
preferences and summary figures. These features require a loopback HTTP
Ollama URL and a local model. If Ollama is offline, keyword matching,
calculations and charts still work. Local command-line imports skip the model.
Charts arrive as a PDF through Telegram and the VPS.

### Manage tasks and reminders

Local tasks work without Google. Keep the worker awake and connected.
Reminders run about once a minute. Do not rely on the bot as your only
alarm. A sleeping PC can miss meetings.

| Command | Action |
| --- | --- |
| `/task 2027-01-15 14:00 Send the draft` | Create a local task. Replace the date and time as needed. |
| `/tasks` or `/tasks 2` | Show open tasks, calendar tasks and email suggestions by page. |
| `/done 3` | Complete a task and stop its local reminders. |
| `/dismiss 4` | Hide an unwanted suggestion. |
| `/mail` | Check the latest 100 received Gmail messages for new tasks. |
| `/recheckmail` | Reassess pending Gmail suggestions from those 100 messages. This can retire or replace suggestions. |
| `/mail review` | Review recent requests, meetings and deadlines without changing tasks. |
| `/mail travel` | Look for travel messages. Replace travel with a topic or question. |
| `/schedule 3` | Confirm the displayed task time and create a private 30-minute event on your primary Google Calendar. |
| `/schedule 3 2027-01-15 15:30` | Confirm a different time and create the event immediately. |
| `/agenda` | Show up to 20 Google events for the next seven days. |

Tasks have reminders within 24 hours, within 15 minutes and when due.
Timed meetings have reminders up to 15 minutes before the start and while
in progress. All-day events appear in the agenda. Edit or delete existing
calendar events in Google Calendar. Completing a local task does not delete
the event.

### Connect Gmail and Google Calendar

1. In [Google Cloud Console](https://console.cloud.google.com/), enable the
   Gmail API and Google Calendar API. Configure OAuth consent. Add your
   account as a test user if the app is in testing.
2. Create an OAuth client of type **Desktop app**. Save its JSON file on
   the PC as `~/.config/ornith/google-client.json`. Keep it out of Git.
3. Run these commands on the PC. Sign in through the local browser.

```bash
chmod 600 ~/.config/ornith/google-client.json
~/.local/share/ornith/personal-venv/bin/python ~/cluster_bot/secretary.py
```

4. Review the permissions. Google grants read access to Gmail and permission
   to manage events on calendars you own. Jane uses the primary calendar.
   The worker stores the refresh token in `~/.config/ornith/google-token.json`.
   Reconnect if Google expires the grant.
5. Jane checks up to 100 recent messages only when you ask. She sends no
   automatic Gmail alerts. No Gmail label or filter is required.
   Read, unread and archived messages qualify. Sent messages, drafts,
   chats, spam and trash are excluded.
6. Review suggestions with `/tasks`. Compare the title and time with the
   original message. Only `/schedule` creates an event. No guests are invited.

Ask `Jane, did I miss anything in Gmail?` or `Jane, any emails about the meeting?`
to review the current 100 messages again. Jane checks permission for each
source before loading records. A question about how Gmail works or help
writing a message leaves the mailbox closed. Asking to check tasks and
exclude the calendar keeps the calendar closed. Reviews are read-only and show
up to 15 matches. Jane cannot tell whether you already replied from this
view. Narrow the topic with `/mail TOPIC`.

For “Any emails from Sam?” Jane searches Gmail by sender and reads only
sender and subject headers plus message metadata for up to 15 results.
This search can find messages older than the latest 100 in the inbox.
“Did I miss any meetings today?” checks your calendar from local midnight
to now. Calendar entries cannot confirm whether you attended.

The worker reads plain text or a Gmail snippet. It sends the sender, subject,
receipt time, unread status and up to 800 characters of text per message to
local Ollama in batches. Use a trusted local model. Jane skips attachments.
Long messages, HTML-only mail and ambiguous requests can be missed.
Telegram and the VPS can see subjects and task titles in replies.
Jane stores message IDs, thread IDs and suggested tasks on the worker. She does not
save message bodies or change Gmail read status. For a natural-language
mail review, short filtered excerpts and temporary references let reviewers
check what the messages actually said. The worker checks for explicit
cancellation and confirmation conflicts. It skips saving that exchange
in specialist history and investigation checkpoints. Language checks and
redaction can miss indirect wording or unusual formats.

Jane asks local Ollama to distinguish requests, deadlines and confirmed
meetings from information such as receipts. She removes common quoted
reply blocks and checks each suggestion against the message text. A meeting
needs a clear future date and time. Other dates without times default to
09:00. Jane can miss ambiguous times, time zones and calendar attachments.
Check the original message before scheduling.

`/mail` shows only new suggestions and reports how many messages Ollama
classified. If a response is missing or invalid, Jane leaves the message
unchanged. Check `/ollama` and retry the same command. No keyword fallback
creates tasks. Use `/tasks` for the complete list.

Use `/recheckmail` to clean up earlier suggestions. Jane skips messages
with any scheduled, dismissed or completed task. A new assessment can
remove an old suggestion from the list or replace it with a new ID.
This leaves manual tasks and Google Calendar unchanged.

To disconnect, revoke access in your Google account and remove the local
token file.

## Direct commands

Send `/help` for the short menu. The VPS can show these guides while the PC is offline.

| Guide | Topics |
| --- | --- |
| `/help austin` | Jobs, watches and projects |
| `/help flo` | Production stages, automatic runs and reports |
| `/help lorry` | Statements, budgets and vendor review |
| `/help jane` | Tasks, mail and calendar |
| `/help bot` | Worker updates, chat settings and laptop readings |

Existing shortcuts still work. For example, `/queue` gives the same answer as
`/status`. Use `/jobs count` to count running tasks and `/jobs` to list active
jobs. Use `/monitor list` to inspect watches. Sending `/monitor` starts a watch.

## Settings and privacy

| Telegram command | What it does |
| --- | --- |
| `/help` | Show the topic menu. |
| `/status` | Check the worker or the request queue. |
| `/cancel` | Discard pending requests, including queued commands. It cannot undo an action or cancel a Slurm job. Local generation may continue until the next preview. |
| `/model` | Check the local model list. |
| `/mode fast` or `/mode think` | Set the response mode for general chat. This overrides `THINKING` and survives a restart. |
| `/stats` | Show tools and Ollama times for the last successful answer. Times exclude Telegram delays. |
| `/memory` or `/clear` | Inspect local chat history and specialist memory controls. Clearing deletes and disables all persistent specialist memories and keeps the response mode and statistics. |

The relay handles help, status, queue and cancel requests. The worker can
run one additional short read, such as `/jobs` or `/flo status`, while a
long request runs. It checks the next queued request only. Writes and
approvals stay serialized.

### Live progress in Telegram

Slow requests use a single editable message. After about three seconds
of work, Luv shows who is handling the request and what they are checking.
For example, you might see “Luv asked Lorry to investigate” followed by
“Lorry is searching the ledger” and “Luv is checking Lorry’s answer
against the evidence.” For a joint check, each specialist has a separate
line. The final reply replaces the status in the same message.

Updates follow actual work. Short stages can pass between updates, which
are spaced at least 2.5 seconds apart. Queued requests still get a waiting
message after about five seconds. Streaming chat and classification counts
take priority over status updates. The stage labels contain no questions,
record contents, drafts or private reasoning. They require no extra model
calls. The relay stores previews during delivery. Telegram keeps its own messages. Slow-request logs show queue, routing,
response and relay times without message text.

Update both machines to enable this behavior, starting with the VPS relay.
Both installations include `routing.py`. Keep a single worker running.

By default, the worker keeps up to five exchanges each for general chat,
Austin and Jane. The histories are separate and stored in plain text in
`~/.local/share/ornith/history.json`. It estimates message size in UTF-8
bytes and fits the most recent exchanges that have room. Direct command results do not
automatically enter these histories. To stop saving them, send `/clear` and
then set `HISTORY_MESSAGES=0`. Lorry keeps up to eight finance exchanges
separately in the local ledger database.

Specialists keep the most recent consecutive exchanges that fit. If the
latest exchange alone exceeds its budget, the worker preserves excerpts
from both ends. Older saved exchanges cannot regain text that was cut
before the upgrade. Longer excerpts may contain more private calendar,
financial or cluster information. Mail reviews stay out of specialist
history. Hidden reasoning is never saved. Clearing general chat leaves
finance history, saved rules, tasks, calendar entries and project settings
intact.

#### Specialist token budgets

For a 32K Ollama deployment, update the worker code first. Then edit
`~/.config/ornith/worker.env` on the worker machine. The updater preserves
this file, so replace any older numeric caps that you want to remove.

```dotenv
AGENT_CONTEXT_SIZE=32768
AGENT_MAX_TOKENS=auto
AGENT_HISTORY_TOKENS=auto
AGENT_SUPERVISION=true
AGENT_DELEGATION=true
AGENT_STEPWISE=
AGENT_MAX_CALLS=32
AGENT_TURN_SECONDS=360
SERIAL_INFERENCE=true
PERSONAL_THINKING=true
AUSTIN_THINKING=true
```

Restart with `systemctl --user restart ornith.service`. The split specialist
units share the environment and restart with that service. Check `/model`
for requested settings and `/ollama` for loaded context when the server
provides it. The worker sends `num_ctx` on each call. An explicit
`AGENT_CONTEXT_SIZE` wins. With `auto` or no setting, specialists use
the larger of 16,384 and the general chat setting `CONTEXT_SIZE`. Changing
only the Ollama image does not configure the worker.

| Stage | 16K target | 32K target | Override in worker.env |
| --- | ---: | ---: | --- |
| Specialist's initial choice | 256 | 256 | `AGENT_INTENT_TOKENS` |
| Reassess the next step | 128 | 128 | `AGENT_PROGRESS_TOKENS` |
| Plan goals | 1,536 | 2,048 | `AGENT_GOAL_TOKENS` |
| Select a tool during review | 2,048 | 2,048 | `AGENT_SELECT_TOKENS` |
| Bind inputs for the selected tool | 384 | 512 | `AGENT_BIND_TOKENS` |
| Assistant finding | 512 | 1,024 | `AGENT_ASSISTANT_TOKENS` |
| Lead evidence review | 2,048 | 4,096 | `AGENT_VERIFY_TOKENS` |
| Reviewed answer | 3,072 | 4,096 | `AGENT_ANSWER_TOKENS` |
| Final verifier | 1,536 | 3,072 | `AGENT_FINAL_TOKENS` |
| Route | 128 | 128 | `AGENT_ROUTE_TOKENS` |
| Access check or preview inputs | 384 | 512 | `AGENT_ACCESS_TOKENS` |
| Team synthesis | 3,072 | 3,072 | `AGENT_TEAM_TOKENS` |

With automatic settings the targets scale linearly between 16K and 32K.
Outside that range the nearest column applies. Positive integer overrides
replace individual targets. A numeric `AGENT_MAX_TOKENS` caps every target,
including thinking and the visible response together. Each generation
can use at most half the window. Simple answers have a 3,072-token ceiling.
With thinking off, a full plan gets up to 1,024 tokens, tool selection
and final verification up to 512 each, and lead review up to 768.

The worker reserves 256 tokens for the chat template. Recent specialist
dialogue gets a quarter of the remaining input space after reserving the
reviewed answer target. That gives 3,264 tokens at 16K and 7,104 at 32K.
Set `AGENT_HISTORY_TOKENS` to a token count up to half the usable input
or to zero to omit recent specialist dialogue. This setting does not erase
stored history or disable separately configured investigation memory.

The worker drops older dialogue before reducing generation room for
evidence. For example, a long 32K review can use some of its 4,096-token
allowance for source rows while preserving at least 1,024 tokens for
generation. Reviewed answers, verifiers and assistants cannot silently
lose evidence in transport. If the required records still do not fit,
the worker withholds approval. Nested helpers also request the specialist
context size and reject input that cannot fit intact.

By default the worker estimates input size before each
specialist decision and explanation. To use a matching local tokenizer,
see [token counting](BENCHMARKS.md#local-token-counting). It drops older exchanges and shortens
the previous reply before trimming current rows. It preserves totals and
marks omitted rows. Verification and composition use the same bounded
evidence. If packing drops any reviewed detail, the worker marks the answer
partial. Long specialist replies preserve both ends around a visible omission
marker. Text reports stay intact when they fit. For oversized reports the
worker preserves the beginning and ending and looks for a relevant passage
in the middle. It favors diagnostic terms and words or IDs from the question.
The same signals help prioritize rows without reordering them. These
heuristics can miss relevant details.

Named specialist chat also uses `AGENT_CONTEXT_SIZE` and reserves its actual
generation allowance before adding conversation history. By default,
general chat uses six threads, a 4096-token context and a
30-minute keep-alive time. The default 384-token general chat limit includes thinking.
Try `/mode fast` if the reply is empty. Set `STREAMING=false` for final replies
only. Use `SYSTEM_PROMPT` for style instructions. See [worker.env.example](worker.env.example).
Edit `~/.config/ornith/worker.env` and restart the worker.

Austin, Jane and Lorry request thinking for final explanations by default,
including after a restart or `/mode fast`. Thinking may take longer.
If your model cannot run in thinking mode, set `AUSTIN_THINKING=false` for Austin
and `PERSONAL_THINKING=false` for Jane and Lorry in the worker environment and restart the worker.

## Read-only laptop tools

Use these commands for exact readings. The worker takes each reading when it
processes the request. These commands do not use the model or change history
or statistics. Use `/ollama` before chatting because a chat can load the model.

| Telegram | Laptop reading |
| --- | --- |
| /time | Local date, time and UTC offset |
| /resources | Available and total RAM, logical CPUs and Linux load averages |
| /battery | BAT devices reporting a percentage and charging state |
| /disk | Free and total space on the home filesystem |
| /ollama | Ollama API availability and whether the configured model is loaded |

Try asking “How much RAM and disk space do I have free?” Then send `/stats`.
The model can skip a check or give an incorrect summary. Verify results with
the direct commands.

Luv can request up to five laptop readings together. The worker checks all
requests before running any of them and sends the results to local Ollama
once for a summary. Cluster requests go to Austin.
The model cannot run shell commands, choose file paths or submit jobs.
Replies pass through the VPS and Telegram. Summaries can stay in chat history.

If your model does not support tools, set `NATIVE_TOOLS=false` and restart
the worker. Direct commands still work.

## Optional Slurm access

Check that your site allows SSH automation and permits you to share job details
with Telegram and the VPS. Keep cluster credentials on the worker PC.
Leave `CLUSTER_HOST` empty to disable cluster access. Update the relay first,
then the worker.

### Connect with an SSH key

Set `HostName`, `User` and any `IdentityFile` for a trusted alias in
`~/.ssh/config`. The examples use `hpc`. Verify the host fingerprint
with your site before you accept it. Run both tests as the worker user.

```bash
ssh hpc 'squeue --version'
ssh -o BatchMode=yes -o PreferredAuthentications=publickey -S none hpc 'squeue --version'
```

Add these settings to `~/.config/ornith/worker.env`.

```dotenv
CLUSTER_HOST=hpc
CLUSTER_AUTH=key
```

Austin uses the host temporary directories. In a systemd user service,
`PrivateTmp=yes` can also create a user namespace where OpenSSH rejects
root-owned system configuration. Jane and Lorry keep private temporary
directories. Check Austin with
`systemctl --user show ornith-agent@Austin.service -p PrivateTmp`.
If it is still enabled after the first update, run
`bash ~/cluster_bot/update.sh worker` once more. The new updater installs
the instance override even if the old updater already recorded the revision.

If you use an SSH agent, unlock the key. Run
`systemctl --user import-environment SSH_AUTH_SOCK` from your desktop terminal.
Restart the worker and send `/cluster` and `/jobs`. The worker cannot answer
password prompts.

### Password option

If your site permits password access, set `CLUSTER_AUTH=password` and restart
the worker. Open a separate terminal as the same user. Replace `hpc` with
the exact alias in `CLUSTER_HOST`.

```bash
ssh -M -N -S ~/.ssh/ornith-%n -o ControlPersist=no \
  -o StrictHostKeyChecking=yes -o ClearAllForwardings=yes \
  -o ForwardAgent=no -o ForwardX11=no -o PubkeyAuthentication=no \
  -o PreferredAuthentications=keyboard-interactive,password hpc
```

Enter the password only at the OpenSSH prompt. Never put it in a file,
chat, model prompt or VPS setting. Keep this terminal open. Press Ctrl+C
to disconnect. The worker shares the connection through a socket in
`~/.ssh`. Set the directory permissions to `700`. Other processes under
your account can also use the connection.

If the connection expires, repeat the command. To return to key access,
set `CLUSTER_AUTH=key` and restart the worker.

### Commands

| Telegram | Query |
| --- | --- |
| /cluster | SSH login and squeue version |
| /jobs | Your active jobs, partition, elapsed time and reason |
| /jobs count | Your running jobs across all partitions, counting each running array task separately without the 30-row limit |
| /jobs 12345 or /jobs 12345_7 | Live queue first, then accounting for one job or array task |
| /jobs failed | Failed, cancelled, preempted and timed-out jobs in the past 24 hours |
| /jobs history | Completed jobs in the past 24 hours |
| /quota | Standard quota -s output |
| /nodes | Partition summary from sinfo -s |

These commands only read data. The login host needs Bash and the tools in
its noninteractive `PATH`. Job accounting needs `sacct`. Check with your site
if it uses a different quota command. Queries time out after 22 seconds.
Most results show up to 30 lines of 180 bytes each.

You can also ask “Which of my jobs failed today?” Austin sees an excerpt of large results.
Check model summaries with `/jobs failed` or `/jobs history`.

## Optional BMN production workflow

Use a private relay and protect both the VPS and Telegram accounts.
The VPS operator and Telegram owner can authorize actions under your cluster
account. Use only trusted repositories, Git remotes, build files and scripts.
Telegram and the VPS receive project paths and script names.

### Register from Telegram

Set `CLUSTER_HOST` first. Replace the example path with the full path to the
Git project on the cluster. Use simple names and paths without spaces.
Send each command separately. Approve the first request before you continue.

```text
/addproject bmn /path/to/qntools_macros
/project
/project bmn
/scripts bmn
```

Check the host, directory and commit in the preview. The worker checks the
project again on approval. It saves the settings in
`~/.config/ornith/projects.json`. You do not need to restart the worker.
Choose a new name if the project name already exists.

`/scripts bmn` lists regular `.sh` files directly under `batch/` with supported
names. A project can have no scripts. Review each script yourself before use.

The worker also recognizes “Register a project called bmn located at
/path/to/qntools_macros on my cluster.” It processes this wording locally.
You still need to approve the request. For manual setup, see
[projects.example.json](projects.example.json).

To remove a registration, send `/removeproject bmn` and approve it.
This works even when SSH is offline. The cluster keeps the files and jobs.

### Ask in English

Luv can ask Austin for a read or a preview. The model selects a supported
operation and supplies identifiers, which the worker validates before
preparing a preview. Use the registered spelling of the project. For a
particular operation or a pipeline with a source run, use the full command.

| Request | Command |
| --- | --- |
| Update the ncx-flo project on the cluster from git | `/pull ncx-flo` |
| Please rebuild the ncx-flo project | `/build ncx-flo` |
| Check git status for ncx-flo | `/gitstatus ncx-flo` |
| Start the full pipeline for ncx-flo as run42 | `/flo ncx-flo run42 auto` |
| Run the pipeline for ncx-flo as run43 from run42 | `/flo ncx-flo run43 auto from run42` |

Changes still require approval. For other wording, use the slash command
if the bot answers in chat instead of showing a preview.

### Update and build a project

| Step | Telegram command | What to check |
| --- | --- | --- |
| 1 | `/gitstatus bmn` | Check the current branch and commit. Resolve changes to tracked files on the cluster. |
| 2 | `/pull bmn` | Check the target commit on `origin`. Approve the fast-forward update of the current branch. |
| 3 | `/build bmn` | Check the revision and setup script. Approve `cmake --build build -- -j4` in the project directory. |

**Untracked files are allowed.** Git stops if the update would overwrite a
local file. Git must be able to fetch without a prompt. A fetch can update
remote tracking references even if the merge fails.

The `--` separator passes `-j4` to Make or Ninja. If the SSH session uses an
older CMake than the project requires, load the correct CMake version in
the cluster setup script. Check with `command -v cmake` and `cmake --version`.

Configure `build/` with CMake before the first build. The worker runs the
project's `setup` script if configured. Otherwise it uses `REPORT_SETUP` if set.
It waits up to nine minutes. The log stays in `build/ornith-build.*`.
You can build even if Git is up to date. A pull does not start a build or a job.

If `/flo ... auto` fails before approval, try `/gitstatus PROJECT`, then
`/pull PROJECT` and `/build PROJECT` separately. Leave the previews
unapproved. The pull preview checks the same branch on `origin` from the
cluster with prompts disabled and no forwarded SSH agent. The build preview
reads the CMake cache and the setup file. It does not run the setup script.

#### Set up the cluster environment

Austin runs `ssh -nT` and `bash -c`. This shell does not read `~/.zshrc`.
If a build works in your terminal, put the commands that load the matching
GCC runtime, CMake and ROOT in a Bash script on the cluster. Use the same
environment that you used to configure `build/`. Leave out prompts, aliases
and interactive commands. You can also source this script from `~/.zshrc`
if it works in both shells.

On the worker PC, add this field to the existing project in
`~/.config/ornith/projects.json`. Replace the example with the absolute
cluster path.

```json
"setup": "/path/to/flo-setup.sh"
```

Check the setup path in a new `/build ncx-flo` preview. No restart is needed.
The same setting applies to `/flo` builds, submissions, merges and reports.

If a log mentions `GLIBCXX_*` or `CXXABI_*` versions missing from
`/lib64/libstdc++.so.6`, check the CMake binary recorded in the build cache.
Make can call this binary even when your shell finds a different CMake.
Run this check from the project directory on the cluster.

```bash
bash -c '
  set -eo pipefail
  source /path/to/flo-setup.sh
  cached=$(sed -n "s/^CMAKE_COMMAND:INTERNAL=//p" build/CMakeCache.txt)
  cmake --version
  "$cached" --version
  ldd "$cached" | grep -F libstdc++
'
```

Both version checks must work. If the library is too old, load the site's
matching GCC environment in the setup script. Keep system libraries unchanged.

#### Read a build log

Send `/buildlog ncx-flo` or ask “Austin, did ncx-flo build successfully?”
Austin remembers the latest build for each cluster and project directory.
If there is no saved result, he checks the newest readable Austin log and
reports whether it shows completion. For a specific file, send
`/buildlog ncx-flo ornith-build.S982yGBD`. Austin only reads regular logs
owned by the cluster user in the registered project's `build/` directory.

For `/build` and `/flo ... auto`, Austin checks the CMake exit status and
scans the full log on the cluster. A nonzero exit, a recognized fatal error
or an unreadable log stops automation before submission. A quiet build can
succeed if CMake returns zero and the log has no recognized errors.
On failure Austin sends a diagnosis when possible and queues the log.
If a later stage fails, the message includes the successful build's log name.

For logs over 1 MiB, Austin sends the first and last 512 KiB. The full log
stays on the cluster. Austin filters common credential patterns, but build
output can still contain sensitive data. Telegram and the VPS receive this
output. Keep secrets out of build commands. Setup script output stays out
of the attachment.

### Submit a batch job

1. Check the script and its inputs. The output directory can be new or can
   contain input files. The script determines which calibration files it needs.
2. Send `/submit bmn run.sh run42`. Replace `run.sh` with a file from
   `/scripts bmn`. Use one directory name for the output.
3. Check the commit, script contents, array size and Slurm options.
   The script controls the job. A preview does not isolate the script.
4. Select **Approve** or **Reject** within ten minutes. Check `/jobs` after submission.

Registration, removal, pulls, builds, submissions and reports share one
approval slot. A new preview replaces the previous one. Each approval works
once, even if the action fails. Merge approvals are separate. A chat message
cannot approve an action.

Generated or ignored scripts can appear as `[untracked]`. The worker checks
the script hash again before submission. If the contents change, request a
new preview. The worker submits a private copy with the same filename from
the project root.

Existing numeric task directories or a `.ornith-submitted` marker block reuse.
The worker creates `output/run42/.ornith-submitted` just before `sbatch`.
If SSH or submission fails, check `/jobs`, accounting and the output directory
before removing a stale marker. A job may already be running.

Keep the project, dependencies, binaries, calibration and inputs unchanged
while jobs wait or run. The checks cannot prevent later changes.

## flo_env Run 8 via Telegram

Use `/flo` for all five stages. The older `/merge` command expects a different
input directory layout.

### Prepare the project

On the worker, copy the `flo` entry from [projects.example.json](projects.example.json)
into `~/.config/ornith/projects.json`. Replace the example values.
All file paths point to the cluster.

| Setting | What to supply |
| --- | --- |
| `host` | The SSH alias in `CLUSTER_HOST`. |
| `directory` | The flo_env project root. Configure and build it there with CMake. Resolve changes to tracked files. |
| `lists` | A directory of input lists. Use absolute data paths inside each list. |
| `model` | A ROOT file with both v1 and v2 truth references. |
| `setup` | Optional Bash script that loads ROOT and `hadd` and exports the environment for Slurm. The default is `REPORT_SETUP` if set. |
| `efficiency` | Optional path to use in place of the default efficiency file. |

### Automate a run

Choose **one** command. Replace `flo` after the command with your project
name. Use a new output name for each run. The examples use `run42` as a
source for later runs.

| Telegram command | Actions after the Git update and build |
| --- | --- |
| `/flo flo run42 auto` | Submit fill tasks, merge calibration, submit correlations, merge results and send the PDF. |
| `/flo flo run43 auto from run42` | Copy `run42/CnSn.h16.root`, submit correlations, merge results and send the PDF. |
| `/flo flo run44 auto only run42` | Copy the calibration, submit correlations and merge into `run44/run44.root`. Skip the PDF. |
| `/flo flo run45 auto from-fill run42` | Copy completed fill files, merge calibration and run all remaining stages through PDF delivery. |

1. Configure CMake and the project settings first. Check that the SSH host
   has access to Slurm accounting with `sacct -X --array`. For reuse, check
   that the source calibration or fill files match your inputs and analysis.
   Keep the source files unchanged. Copying fill files needs extra disk space.
2. Check the Git target, input paths and listed actions. Approve once within
   ten minutes. The worker updates the current branch from origin by fast-forward,
   runs `cmake --build build -- -j4` even if Git was current, then runs the
   approved stages in the background. This approval includes the new revision
   and the scripts it generates. Only approve a trusted project.
3. Keep one worker running. It runs one automated sequence at a time.
   Avoid manual changes, pulls, builds or submissions in the same project
   during a run. Use `/flo flo run42 status` to check progress.
4. The worker sends job numbers and completion or failure notices.
   It checks Slurm accounting every minute. When accounting is complete,
   only `COMPLETED` tasks with exit code `0:0` contribute files. Both merges run on the interactive SSH host with `hadd -j 32`.

**Partial results.** Each automated array can have up to two failed tasks.
At least one task must succeed. The worker skips failed tasks even if they
left files behind. It lists their IDs in Telegram notices and run status.
Check those IDs before using the results. More than two failures in one
array or no successful tasks stop the run. A missing output from a successful
task stops the merge.

If individual accounting records are missing, the worker can continue only
when no failed task is reported, a full queue check confirms the array is
absent, and every expected task has a completion marker and a nonempty
output file. Austin reports this fallback. He alerts you after five checks
without confirmation when the array is not known to be active.

Run completion and PDF delivery are separate. Check `/flo status` to see
whether the PDF is queued, being retried or accepted by Telegram.
To request another copy of an existing PDF, send `/flo flo run42 resend`
and approve the preview. This does not run the analysis again.

Use `/flo flo run42 stop` while the sequence is queued or waiting to stop
future stages. Submitted jobs continue. If the worker restarts during an
array wait, it resumes checking the saved job ID. If it restarts during a
write, it marks the run as interrupted. Check the files and job status before
starting another run. The PDF delivery queue retries failed uploads separately.

### Repeat the calibration merge before correlations

Send `/flo remerge` or “Austin, merge again and resume from the correlation step”.
Austin uses the failed FLO run in focus, even with an empty Slurm queue.
Check the source and proposed `SOURCE_RUN-remerge` destination before approving.
This uses `/flo PROJECT NEW_RUN auto from-fill SOURCE_RUN`, including its Git
update and build. It copies all completed fill files into a fresh directory,
reruns calibration, correlations, final merge and reporting, and preserves the
original run. Use the full command to select a different source or unused name.

### Resume a failed FLO automation

Send `/flo PROJECT RUN resume` or “Austin, resume flo PROJECT RUN”.
Austin reads the saved failed stage, checks the project configuration
and previews the remaining stages. Review the run, revision and proposed
recovery, then approve within ten minutes. The worker checks the checkpoint
again and continues in the same run directory. Completed, stopped and
active runs are ineligible. Only one automation can run at a time.

For an existing calibration or merged ROOT file, the preview should offer
to reuse it. Austin runs `rootls` after loading the project's environment
before advancing. An unreadable file or missing `rootls` stops recovery.
This checks readability only. Check the merge log and data quality as well.
Without a published file, the preview offers to retry the interrupted
stage. For runs started before this update, confirm that no old SSH
process is still working before approving a retry.

The seed stage allows five minutes for each input check and 30 minutes
per copy attempt, including verification. When resuming a fill copy, Austin
compares existing files with the approved source and copies missing tasks.
If an older worker left an unfinished file without a completion marker,
Austin preserves a matching partial prefix as a numbered backup before
publishing the complete file. A mismatched completed file stops recovery.

Automated SSH timeouts and lost connections get two additional attempts
after 15 and 60 seconds. Repeated failures leave a failed checkpoint.
The cluster needs `flock` and a checkout that supports filesystem locking.
A retry encountering a running stage's lock waits within this same budget.
Austin rechecks the approved inputs and can reuse a published PDF, completed
seed copy or a saved Slurm submission. It saves the job ID in
`fill/.ornith-job` or `correlations/.ornith-job` after submission. A stage
directory without a valid receipt blocks resubmission. Check Slurm and
the submission logs before further action. Reconnecting to an existing job
does not requeue failed tasks. Ordinary build, merge and task failures do
not trigger automatic retries. Accounting waits continue polling as before.

### Check a lost calibration connection

Calibration runs `hadd` on the SSH host. An empty Slurm queue cannot
establish whether that process finished. After a failed calibration,
send `/flo PROJECT RUN status`. If the registered host and project root
still match the run, Austin checks for the published `CnSn.h16.root`
and temporary merge directories over SSH. This read leaves the recorded
failure and the files unchanged.

Check `output/RUN/calibrate.*.log` and verify the output before proceeding.
A nonempty file alone cannot establish that the ROOT data is valid. If
the output is absent, confirm that the original merge has stopped before
requesting a new calibration preview. Review any skipped fill tasks first.
A manual stage runs only that stage. “Austin, please resume the flo run
on PROJECT with /flo PROJECT RUN” opens a resume preview when the two
project names match. Austin treats the pair as a run reference and
requires approval before continuing. Leave out any trailing action.

### Run the five stages manually

In these commands, the first `flo` is part of the command. The second is
the project name. Replace `run42` with a new run name. Use that same name
for all five stages. The table shows paths under `output/run42/`.

| Stage | Telegram command | Result |
| --- | --- | --- |
| 1 | `/flo flo run42 fill` | One task per visible regular list file writes `fill/ID/calib.root`. |
| 2 | `/flo flo run42 calibrate` | The worker runs `hadd -j 32` over SSH to create `CnSn.h16.root`. |
| 3 | `/flo flo run42 correlations` | Each task uses the calibration and writes `correlations/ID/correlations.root`. |
| 4 | `/flo flo run42 merge` | The worker runs `hadd -j 32` over SSH to create `run42.root`. |
| 5 | `/flo flo run42 report` | The worker runs `./process` over SSH and saves `report.run42.pdf` in the run directory and queues it for the Telegram owner. |

Send one command at a time. Approve each preview within ten minutes.
If Slurm rejects a submission, Austin sends the error and up to 1 MiB
of the submission log. Look in `fill/ornith-submit.*` or
`correlations/ornith-submit.*` under the run directory. Check `/jobs`
before retrying. Only the report stage writes `process.log`.
Use `/monitor ID` for the fill and correlations arrays only. **Verify that the job succeeded before
you start the next stage.** A queue alert alone does not confirm success.

Set the project SSH alias to the interactive node. The worker runs both
merges there in an automated SSH session. Check that the node permits
32 parallel processes. Wait for the merge confirmation before continuing.
The worker waits up to 30 minutes per merge. Check `calibrate.*.log` or
`merge.*.log` in the run directory if a merge fails or times out.

The report reads `output/run42/run42.root`. The original PDF stays in
`report/report.pdf`. The worker links it to `output/run42/report.run42.pdf`
and uses that name in Telegram. Choose a run name other than `CnSn.h16`
to keep the two ROOT filenames distinct.

Keep the project, build, lists and data unchanged. Ornith saves a fingerprint
in `.flo`. Each successful task creates a `.done` marker. Manual merges require
all task markers. Runs started outside Ornith lack these markers.

A failed submission can leave a reserved directory. Check `/jobs`, `batch/log`,
the Slurm logs in the run directory and `process.log` before starting a new run.
The report has a six-minute SSH timeout and a 20 MiB PDF limit.

## Watch Slurm jobs

| Telegram command | What it does |
| --- | --- |
| `/monitor` | Watch all jobs active now. If the queue is empty, no watch starts. |
| `/monitor 5156057` | Watch one job or its active array tasks. |
| `/monitor 5156057_268` | Watch one array task. |
| `/monitor list` | Show watches and the last successful check. |
| `/monitor stop ID` or `/monitor stop all` | Stop one watch or all watches on this cluster. Jobs continue to run. |

Active jobs include pending and suspended jobs. A watch excludes jobs you
submit later. Keep the worker awake and connected to SSH.

The worker runs one `squeue` check for all watches every five minutes.
Set `MONITOR_SECONDS` in `worker.env` to change the interval. The minimum is
60 seconds. After two successful checks with no watched jobs left, Ornith
sends one alert per watch. This usually takes five to ten minutes.

A job can leave the queue after success, failure or cancellation.
Check `/jobs failed`, `/jobs history` and your output files. Failed checks do not count.
The worker restores watches from `~/.local/share/ornith/monitors.db`
after a restart. It retries pending alerts after reconnection. The relay
filters duplicate retries, but a crash can still cause duplicate messages.

## Merge ROOT files with approval

Use these commands for general ROOT merges. For Run 8, follow the
[flo_env instructions](#flo_env-run-8-via-telegram).

| When | Telegram command |
| --- | --- |
| While the array runs | `/monitor 5156057 ncx_flo prod043 corr.root` |
| After the run or after an approval expires | `/merge ncx_flo prod043 corr.root` |
| To see possible merge commands | `/merge ncx_flo prod043` |

Use the parent array ID. Check that the project and output directory belong
to that job. After two empty checks, the watch offers **Approve** and **Reject**.
Each merge has its own approval. Use it once within ten minutes.

If you omit the filename, the cluster checks the last 500 lines of
`~/.zsh_history` for simple `hadd` commands. It accepts literal filenames
and supported wildcard patterns. Only the suggested modes return over SSH.
History cannot confirm the original directory or whether the command worked.
An explicit mode skips this check.

| Mode or filename | Input in each numeric directory | Result in `output/prod043/` |
| --- | --- | --- |
| `fill` or `corr.root` | `corr.root` | `CnSn.h16.root` |
| `correlations` or `correlations.root` | `correlations.root` | `prod043.root` |
| Another ROOT filename | The specified file | `merged-<filename>` |

The first two modes can replace an existing result. Check the preview for
an overwrite warning. Other filenames cannot replace an existing result.

**Check the input count.** Every numeric directory contributes a file, even
an old task directory. The worker checks for readable, nonempty regular files.
A watch also checks for missing directories for tasks it saw. It can miss
tasks that finished before the watch began. A manual merge has no task list.
These checks cannot detect invalid physics results or corrupt ROOT data.

Approval submits a 32-CPU Slurm job with `hadd -j 32 -f`. Ornith checks
filenames, sizes, inode numbers and timestamps before submission and again
when the job starts. Keep the files unchanged. The job publishes the result
only if `hadd` succeeds and the destination still matches the preview.
Check `ornith-hadd-JOBID.log` in the output directory. Send `/monitor JOBID`
to watch the merge.

Compute nodes need Bash, GNU tools and ROOT `hadd` with `@list` support.
If needed, set `HADD_SETUP` in `worker.env` to the absolute path of a trusted
cluster Bash script that loads ROOT. Restart the worker.

## Run a report over SSH

Send one command in your private Telegram chat.

```text
/report ncx_flo prod043 macro/Plot.C plots.pdf
/report ncx_flo prod043 scripts/report.sh report.pdf
```

1. Use a registered project and an existing output directory. Give the script
   path relative to the project root. Give only the filename for the PDF.
2. Move any previous PDF with that name. If SSH needs a ROOT setup script,
   set `REPORT_SETUP` in `worker.env` to its absolute cluster path.
   Restart the worker after any change.
3. Review the preview and approve within ten minutes. Only run trusted,
   lightweight scripts that your site permits on the login host.

The worker checks the entry script hash again on approval. Dependencies and
setup files can change separately. The worker starts in `<project>/output/prod043`
and runs `root -l -b -q` or `bash` with the absolute script path.
The script receives no extra arguments. Use a Bash wrapper if a macro needs
arguments. Write the PDF in the current directory within five minutes.
Check `.ornith-report-<id>.log` there for output and errors.

The worker checks the PDF header, end marker and 20 MiB limit. It stores the
PDF in `approvals.db` until the relay confirms delivery to the owner.
Failed uploads retry without running the script again. If delivery succeeds
but the relay stops before it records success, you may receive a duplicate.

## NCX monitor (experimental)

Send `/unhealthy` to check the [NCX node list](https://bmn.jinr.int/cluster_inspector/api/v1/run_list/listbad).
The SSH login host needs `curl`, network access and a trusted TLS certificate.
Use the SSH alias `ncx` or set `NCX_HOST` in `worker.env`.

1. Compare the result with the NCX dashboard. Its counts may be out of date.
2. For one submission, send `/submit ncx_flo run_fill.sh prod043 --exclude-unhealthy`.
   Ornith reads the flag. The script still receives `prod043` as its first argument.
3. To apply the filter automatically on this alias, set `NCX_AUTO_EXCLUDE=true`
   and restart the worker. Other clusters and existing jobs stay unchanged.

Ornith checks the list at preview and approval. A failed check or a changed
list stops submission. Ornith combines simple `#SBATCH -x` and `--exclude`
lists. Review complex directives manually.

Use `NCX_HOSTLIST_URL` only for an alternate source on `bmn.jinr.int`.
Never include credentials or signed URLs. The default source returns a JSON
array. An empty array means no unhealthy nodes.

Other accepted formats include a JSON `unhealthy_nodes` string array,
`Unhealthy nodes: ncx111, ncx112`, `Unhealthy nodes: none` and a standalone
`--exclude=ncx111,ncx112` line. Separate names with commas or spaces.
You can also use `ncx[111-112,115]`. Each expanded name must be `ncx`
followed by three digits.

## Development

Use a Python 3.12 virtual environment. Install CMake to include the build test.
Run these commands in the repository.

```bash
pip install -r requirements.txt -r personal-requirements.txt reportlab
python -m unittest -v
```

Tests use simulated services. Require explicit approval for each submission,
resubmission, cancellation or merge. Show the exact action before approval.
Never run model output as a shell command.
