# Ornith

Use Ornith to chat with a local Ollama model or manage Slurm jobs from Telegram.

The **relay** runs on a virtual private server (VPS). It receives Telegram messages
and puts them in a queue. The **worker** runs on your Linux PC. It reads the queue
over Tailscale and sends replies through the relay. For cluster commands, the worker
connects to the cluster over SSH.

| Task | Start here |
| --- | --- |
| Install Ornith for the first time | Set up the [VPS relay](#vps-relay), then the [worker PC](#worker-pc). |
| Move to another PC | Keep the relay. Follow the [worker PC instructions](#worker-pc). |
| Maintain the bot | [Troubleshooting](#troubleshooting) · [Manual updates](#manual-bot-updates) · [Automatic updates](#optional-automatic-updates) |
| Use the bot | [Chat settings](#settings-and-privacy) · [PC readings](#read-only-laptop-tools) |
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

Skip this step on your first installation. Wait until `/queue` is empty.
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
Check `/projects`. Register missing projects again or transfer
`~/.config/ornith/projects.json` securely if the SSH aliases match.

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

## Settings and privacy

| Telegram command | What it does |
| --- | --- |
| `/help` or `/start` | List commands. |
| `/status` or `/queue` | Check the worker or the request queue. |
| `/cancel` | Discard pending requests, including queued commands. It cannot undo an action or cancel a Slurm job. Local generation may continue until the next preview. |
| `/model` | Check the local model list. |
| `/fast` or `/think` | Set the response mode. This overrides `THINKING` and survives a restart. |
| `/stats` | Show tools and Ollama times for the last successful answer. Times exclude Telegram delays. |
| `/memory` or `/clear` | Check or clear local chat history. Clearing keeps the response mode and statistics. |

The relay handles help, status, queue and cancel requests. Other commands wait
for the worker in queue order. The relay stores reply previews during delivery.
Telegram keeps its own messages.

By default, the worker saves up to five exchanges in plain text in
`~/.local/share/ornith/history.json`. It estimates message size in UTF-8
bytes and drops the oldest exchanges first. To stop saving history, send
`/clear` and then set `HISTORY_MESSAGES=0`.

The default model settings use six threads, a 4096-token context and a
30-minute keep-alive time. The 384-token reply limit includes thinking.
Try `/fast` if the reply is empty. Set `STREAMING=false` for final replies
only. Use `SYSTEM_PROMPT` for style instructions. See [worker.env.example](worker.env.example).
Edit `~/.config/ornith/worker.env` and restart the worker.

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

The model can request up to five different checks at once. Only `slurm_job`
accepts an argument, a `job_id` string. The worker checks all requests before
it runs any of them. It sends the results to local Ollama once for a summary.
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
| /n_jobs | Your running jobs across all partitions, counting each running array task separately without the 30-row limit |
| /job 12345 or /job 12345_7 | Live queue first, then accounting for one job or array task |
| /failed | Failed, cancelled, preempted and timed-out jobs in the past 24 hours |
| /history | Completed jobs in the past 24 hours |
| /quota | Standard quota -s output |
| /nodes | Partition summary from sinfo -s |

These commands only read data. The login host needs Bash and the tools in
its noninteractive `PATH`. Job accounting needs `sacct`. Check with your site
if it uses a different quota command. Queries time out after 22 seconds.
Most results show up to 30 lines of 180 bytes each.

You can also ask “Which of my jobs failed today?” Large results go directly
to chat. Check model summaries with `/failed` or `/history`.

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
/projects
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

The worker recognizes these requests before it calls the chat model.
Use your registered project name. The worker checks the exact spelling
first. It can also match case and hyphen or underscore differences if
only one project matches.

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
| 3 | `/build bmn` | Check the revision and setup script. Approve `cmake --build build -j4` in the project directory. |

**Untracked files are allowed.** Git stops if the update would overwrite a
local file. Git must be able to fetch without a prompt. A fetch can update
remote tracking references even if the merge fails.

Configure `build/` with CMake before the first build. The worker runs the
project's `setup` script if configured. Otherwise it uses `REPORT_SETUP` if set.
It waits up to nine minutes. Check `build/ornith-build.*` for the log.
You can build even if Git is up to date. A pull does not start a build or a job.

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
   runs `cmake --build build -j4` even if Git was current, then runs the
   approved stages in the background. This approval includes the new revision
   and the scripts it generates. Only approve a trusted project.
3. Keep one worker running. It runs one automated sequence at a time.
   Avoid manual changes, pulls, builds or submissions in the same project
   during a run. Use `/flo flo run42 status` to check progress.
4. The worker sends job numbers and completion or failure notices.
   It checks Slurm accounting every minute. It waits for a final record
   for every task. Only `COMPLETED` tasks with exit code `0:0` contribute
   files. Both merges run on the interactive SSH host with `hadd -j 32`.

**Partial results.** Each automated array can have up to two failed tasks.
At least one task must succeed. The worker skips failed tasks even if they
left files behind. It lists their IDs in Telegram notices and run status.
Check those IDs before using the results. More than two failures in one
array or no successful tasks stop the run. Missing accounting records keep
the worker waiting. A missing output from a successful task stops the merge.

Use `/flo flo run42 stop` while the sequence is queued or waiting to stop
future stages. Submitted jobs continue. If the worker restarts during an
array wait, it resumes checking the saved job ID. If it restarts during a
write, it marks the run as interrupted. Check the files and job status before
starting another run. The PDF delivery queue retries failed uploads separately.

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
| `/monitors` | Show watches and the last successful check. |
| `/unmonitor ID` or `/unmonitor all` | Stop one watch or all watches on this cluster. Jobs continue to run. |

Active jobs include pending and suspended jobs. A watch excludes jobs you
submit later. Keep the worker awake and connected to SSH.

The worker runs one `squeue` check for all watches every five minutes.
Set `MONITOR_SECONDS` in `worker.env` to change the interval. The minimum is
60 seconds. After two successful checks with no watched jobs left, Ornith
sends one alert per watch. This usually takes five to ten minutes.

A job can leave the queue after success, failure or cancellation.
Check `/failed`, `/history` and your output files. Failed checks do not count.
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
pip install -r requirements.txt
python -m unittest -v
```

Tests use simulated services. Require explicit approval for each submission,
resubmission, cancellation or merge. Show the exact action before approval.
Never run model output as a shell command.
