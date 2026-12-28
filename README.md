# Ornith

Telegram sends messages to a VPS relay. A Linux PC running the worker pulls
requests over Tailscale and uses local Ollama or optional cluster SSH.

- **Already have a working bot?** Start with [Worker PC](#worker-pc). Keep the existing VPS and bot.
- **First installation?** Set up the [VPS relay](#vps-relay) once, then the [worker PC](#worker-pc).
- [Troubleshooting](#troubleshooting) · [Automatic updates](#optional-automatic-updates) · [Cluster SSH](#optional-slurm-access)
- [Projects](#optional-bmn-production-workflow) · [Monitoring](#watch-slurm-jobs) · [Merging](#merge-root-files-with-approval) · [PDF reports](#run-a-report-over-ssh)

## Worker PC

Use your normal Linux desktop account without sudo. You need Git, Python 3.12+
at `/usr/bin/python3`, systemd user services, curl, Tailscale and Ollama.
The relay and worker share one queue. Run **one worker at a time**. Approvals,
monitors, project profiles, SSH settings, queued PDFs and chat history are local
to each PC. Finish pending work before switching.

### 1. Get the files on the new PC

Run this from any directory. It clones the work branch if the folder is missing.
For an existing checkout, check the remote and branch before pulling.

```bash
if [ ! -e "$HOME/cluster_bot" ]; then
    git clone --branch work https://github.com/mam-mih-val/cluster_bot.git "$HOME/cluster_bot"
fi
git -C ~/cluster_bot remote get-url origin
git -C ~/cluster_bot status -sb
```

Expect `mam-mih-val/cluster_bot`, branch `work` and no local edits. For a clean checkout run

```bash
git -C ~/cluster_bot pull --ff-only origin work
ls ~/cluster_bot/{install-worker.sh,worker.py,production.py,monitor.py,ornith.service}
```

### 2. Check connectivity on the new PC

Sign into the same [Tailscale network](https://tailscale.com/download/linux)
and allow the new PC to reach the VPS on TCP 8765. Get the VPS address with
`tailscale ip -4` **on the VPS**. On the new PC replace the placeholder below.

```bash
curl --noproxy '*' -fsS --max-time 10 http://100.x.y.z:8765/health
curl -fsS http://127.0.0.1:11434/api/tags
```

Expect `{"ok":true}` from the relay and the intended model in Ollama's list.
Try port `7777` for the custom Docker container. For standard Ollama use
`ollama pull ornith:9b` if needed. Keep Ollama bound to localhost.

### 3. Configure the new PC

This preserves any existing configuration. Use the **same WORKER_TOKEN** as
the VPS .env or the old worker. Never copy the bot token onto a worker.

```bash
mkdir -p ~/.config/ornith
if [ ! -e ~/.config/ornith/worker.env ]; then
    install -m 600 ~/cluster_bot/worker.env.example ~/.config/ornith/worker.env
fi
nano ~/.config/ornith/worker.env
```

Edit these lines using your VPS address, existing token and actual local port.
Leave CLUSTER_HOST empty until chat works.

```dotenv
RELAY_URL=http://100.x.y.z:8765
WORKER_TOKEN=replace_with_existing_token
OLLAMA_URL=http://127.0.0.1:11434
MODEL=ornith:9b
```

### 4. Stop the old PC's worker before switching

Skip for a first installation. On the **old PC**, wait for /queue to empty.
Disable its update timer first because updates can start the worker again.

```bash
systemctl --user disable --now ornith-update@worker.timer
systemctl --user disable --now ornith.service
```

A missing timer is fine if automatic updates were never enabled.

### 5. Start on the new PC

```bash
bash ~/cluster_bot/install-worker.sh
journalctl --user -u ornith.service -n 20 --no-pager
```

Send /status, /model and a short question in Telegram. Check the logs on
this PC too. Online status can reflect the previous worker for 75 seconds.
After editing worker.env, run `systemctl --user restart ornith.service`.
To switch back, repeat step 4 on the current PC and step 5 on the other one.
Enable [automatic updates](#optional-automatic-updates) only on the active PC.

For cluster access, configure [SSH](#optional-slurm-access) on this PC.
Use /projects to check registrations. Re-register missing projects or securely
transfer `~/.config/ornith/projects.json` from the old worker if aliases match.

## Troubleshooting

| Symptom | Check |
|---|---|
| cannot stat worker.py or unit does not exist | Complete step 1, then use the absolute installer path in step 5. |
| Failed to connect to bus | Run from a login session as the desktop user without sudo. |
| Connection refused or timeout | Test /health from the new PC. Check the VPS container, Tailscale policy and VPN exclusions for the VPS address. |
| /health works but worker logs HTTPError | Compare WORKER_TOKEN privately with the VPS value. An unauthenticated /poll returns 401 by design. |
| Worker online but no model | Check the local /api/tags port and MODEL spelling, then restart ornith.service. |
| Replies come from the wrong PC | Disable the old worker and its update timer. Both PCs consume the same queue. |

## VPS relay

Skip this section if your bot already has a relay. Use a Linux VPS with Git,
Docker Engine, Compose v2, Python 3 and OpenSSL. No public web port or domain
is needed. Keep work data out of Telegram unless your organization approves it.
Bot chats lack end-to-end encryption. Pending text is stored in plaintext on
the VPS. Delivered records are deleted without guaranteed secure erasure.

For a fresh installation on the VPS run

```bash
git clone --branch work https://github.com/mam-mih-val/cluster_bot.git ~/cluster_bot
cd ~/cluster_bot
```

Install [Tailscale](https://tailscale.com/download/linux) on both Linux hosts and sign in
to the same private network. Run `tailscale ip -4` on the VPS. Use its 100.x address
in both configuration files. Limit TCP 8765 to the laptop in Tailscale access rules.
HTTP here relies on Tailscale encryption. Never use a public IP or 0.0.0.0.

### Configure Telegram and Docker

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
test -e .env || install -m 600 vps.env.example .env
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

Continue with [Worker PC](#worker-pc).

## Run a report over SSH

Send one of these commands in the private Telegram chat.

```text
/report ncx_flo prod043 macro/Plot.C plots.pdf
/report ncx_flo prod043 scripts/report.sh report.pdf
```

Choose a registered project, existing output directory name, project-relative
script path and expected PDF basename. Review the preview and approve within
ten minutes. This runs directly on the SSH login host with your account's
permissions. Only approve trusted scripts and use lightweight workloads allowed
on that host. The worker checks the entry script hash again on approval.
Dependencies and setup files can change separately.

Ornith starts in `<project>/output/prod043` and calls `root -l -b -q` or
`bash` with the absolute script path. The script receives no additional
arguments. It must create the named PDF in this directory. A Bash wrapper can
supply arguments to a macro. Move any previous PDF first. Script runtime is
limited to five minutes. Output and errors go to a hidden
`.ornith-report-<id>.log` alongside the PDF.

If the noninteractive SSH environment needs ROOT initialization, set
`REPORT_SETUP` in the laptop's `~/.config/ornith/worker.env` to the absolute
path of a trusted Bash setup file on the cluster. Restart the worker with
`systemctl --user restart ornith.service`.

After successful execution, Ornith checks the PDF header, end marker and
20 MiB size limit. The laptop queues the PDF in approvals.db until the VPS
confirms Telegram delivery. Failed uploads retry without rerunning the script.
Only send data permitted on Telegram. The relay uses the configured owner chat.
An interruption between Telegram delivery and recording success can cause a duplicate.

## Watch SLURM jobs

Upgrade the relay first. The laptop needs worker.py, production.py and monitor.py.
Use /monitor to watch a snapshot of your current active jobs. /monitor 5156057
targets one job or its active array tasks. /monitor 5156057_268 targets an element.
Pending and suspended jobs count as active. New jobs submitted later are outside
the snapshot. With an empty queue no watch starts. /monitors shows the last
successful check. /unmonitor ID stops one watch and /unmonitor all stops all
watches on the configured cluster. Neither command cancels SLURM jobs.

The worker runs one shared squeue query per interval while watching. Set
MONITOR_SECONDS=300 in worker.env to change the interval (minimum 60 seconds).
After two successful checks with no active watched IDs, the bot sends one
completion alert per watch. With five-minute polling this normally takes five
to ten minutes after the last task leaves. Queue departure can mean success,
failure or cancellation. Check /failed, /history and your output files.
The worker needs an awake laptop and working SSH. It resumes from
~/.local/share/ornith/monitors.db after restarts. Failed checks do not advance
completion. Pending alerts retry after reconnection. The relay deduplicates
worker retries, though Telegram itself can deliver duplicates after a crash.

## Merge ROOT files with approval

Send `/merge ncx_flo prod043` without a mode to suggest previews from the last
500 lines of ~/.zsh_history on the configured cluster. Only simple standalone
hadd commands with literal filenames and the supported wildcard patterns are
recognized. Filtering happens remotely. Only mode names return over SSH.
History does not establish a working directory or success. The project and
output you supply determine the new paths. Explicit modes skip history.


Use the parent array ID and a registered project. For example, send
`/monitor 5156057 ncx_flo prod043 corr.root` while the production is active.
After the usual two empty checks the notification offers Approve and Reject.
For a finished run or an expired offer, send `/merge ncx_flo prod043 corr.root`.
Each merge has its own single-use ten-minute approval. Plain watches are unchanged.

Check the count before approving. You supply the association between the job
and output. Every numeric subdirectory of output/prod043 contributes corr.root,
including old tasks. Ornith checks for missing watched array directories and
requires readable nonempty regular files. It cannot detect absent tasks that
finished before monitoring began, failed physics processing or corrupt ROOT data.
The manual command has no watched task list.

Both commands accept `fill` for `corr.root` → `CnSn.h16.root` and
`correlations` for `correlations.root` → `<output-directory-name>.root`.
For example, `/merge ncx_flo prod043 correlations` writes `prod043.root`.
These two modes explicitly flag overwrites in the approval preview.
Other filenames produce `merged-<filename>` and refuse overwrites.

Approval submits a separate 32-CPU sbatch job using `hadd -j 32 -f`. Input names, sizes,
inode numbers and timestamps are checked again before submission and at job
startup. Keep inputs unchanged during the merge. The job publishes
the temporary result inside the production directory only after hadd succeeds
and the destination still matches the preview. See ornith-hadd-JOBID.log in the same
directory and use /monitor JOBID for the merge itself.

The compute environment needs Bash, GNU tools and ROOT hadd with @list support.
If hadd is unavailable by default, set HADD_SETUP in the laptop worker.env to
an absolute path to a trusted cluster Bash script that loads ROOT, then restart
ornith.service. Leave this empty if ROOT is already available.

## Optional automatic updates

This updates Ornith only. It trusts everyone able to push to origin/work to run
code on the laptop and VPS. Protect that branch. Use a clean ~/cluster_bot clone
on branch work and make sure git fetch origin works without prompting from a
user service. Check git remote get-url origin before enabling. Preserve the same
Compose directory and project name so the queue volume stays attached.

After this version is on origin/work, run once from ~/cluster_bot on each host.
Run git pull --ff-only origin work first. Start with the VPS.

* VPS — bash enable-updates.sh vps
* Laptop — bash enable-updates.sh worker

The installer deploys immediately and enables a systemd user timer every 30 minutes
with up to 90 seconds of jitter. Use your normal user. VPS deployment needs
Docker Compose v2 with --wait and Docker access without sudo in the user service.
Membership in the Docker group gives root-equivalent access. If only sudo works,
keep VPS updates manual until service access is configured. For VPS checks after
logout, enable lingering once with sudo loginctl enable-linger "$USER".
User timers run independently. Upgrading the relay first avoids temporary
notification delays. If upgrading manually, follow the installation steps above.

Check systemctl --user list-timers 'ornith-update*' and
journalctl --user -u ornith-update@worker.service -n 40 (use @vps on the server).
To disable, run systemctl --user disable --now ornith-update@worker.timer
or use @vps.timer. Re-run the installer for future changes to timer definitions.

The updater refuses dirty or divergent checkouts. It preserves local env files,
data and the Docker volume. It tests worker imports and tries to restore previous
modules on startup failure. The VPS builds before replacing the relay and checks
HTTP and SQLite health. It tries to restore the previous image if startup fails.
These checks cannot verify SSH, Telegram or model access. Failed deployments retry
on the next tick. An update may briefly interrupt service.

## NCX monitor (experimental)

Upgrade the relay and laptop modules. Send /unhealthy to fetch
https://bmn.jinr.int/cluster_inspector/api/v1/run_list/listbad through curl on the configured SSH login
node. This requires access from that node and a trusted TLS certificate.
The SSH alias must be ncx or match NCX_HOST in worker.env.

Use /submit ncx_flo run_fill.sh prod043 --exclude-unhealthy for a one-off
filtered preview. The final argument is consumed by Ornith. The script still
receives prod043 as its first argument. After verifying /unhealthy against the
dashboard, set NCX_AUTO_EXCLUDE=true in worker.env and restart the worker to
filter all new submissions on that alias. Other clusters are unaffected.

The listbad endpoint is built in. NCX_HOSTLIST_URL is an optional override
on bmn.jinr.int. The dashboard itself only contains counts. Explicit NCX lists
(comma or whitespace separated) and ncx[111-112,115] syntax are supported.
Do not include credentials or signed URLs.
The listbad JSON array is supported. An empty array means no unhealthy nodes.
Other supported samples include a visible line like
"Unhealthy nodes: ncx111, ncx112", "Unhealthy nodes: none", a standalone
"--exclude=ncx111,ncx112" line or JSON with an unhealthy_nodes string array.
Only explicit ncx followed by three digits is accepted. The monitor is queried
at preview and approval. An error or changed list stops filtered submission.
Check the preview against the site. The dashboard itself may be stale.
Simple #SBATCH -x and --exclude lists are merged. Complex directives may
require manual review. Existing submitted jobs are never modified.

## Optional BMN production workflow

Upgrade the relay and install worker.py, production.py and monitor.py on the laptop.
The VPS operator and Telegram owner are trusted to authorize changes. Protect both
accounts. Never enable this on a shared or untrusted relay. Only use a trusted
repository, remote and scripts. Jobs run under your cluster account.

### Register from Telegram

After setting CLUSTER_HOST, send these commands individually. Replace the example
path with your checkout root. Approve the first request before continuing.

```text
/addproject bmn /path/to/qntools_macros
/projects
/project bmn
/scripts bmn
```

You can also say “Register a project called bmn located at /path/to/qntools_macros
on my cluster.” This wording is parsed locally without inference. Registration
checks the directory and Git HEAD over SSH and counts regular batch/*.sh
files with supported names. Zero scripts is allowed. Review the host, path and
commit. Approval rechecks the checkout and creates or updates the laptop file
~/.config/ornith/projects.json. No restart or manual JSON setup is needed.
Use simple aliases and absolute paths without spaces. Existing aliases cannot
be overwritten. /scripts lists eligible filenames, without validating job behavior.

Use /removeproject bmn and approve to unregister locally even if SSH is offline.
No repository, outputs or scheduled jobs are removed. Registration and removal
share the single ten-minute approval slot with pulls and submissions. Paths and
script names pass through Telegram and the VPS. Only register trusted checkouts.
Manual configuration via projects.example.json remains supported.

1. Check /projects and /gitstatus bmn. Keep generated files and output ignored by
   Git. Resolve changes to tracked files locally.
2. Optionally use /pull bmn. Check the branch and target SHA before approving.
   Uses origin and the current branch, with noninteractive Git on the cluster.
   Only fast-forward merges are attempted. Fetch can change remote tracking refs.
   Untracked files are fine. Git refuses to overwrite conflicting local files.
   After pulling, optionally send `/build bmn` and approve the displayed revision.
   This runs `cmake --build build -j4` over SSH in the project root, even if
   Git was already up to date. Configure build/ first. The worker sources the
   project setup script if configured (otherwise REPORT_SETUP if set).
   Only approve trusted build trees. Check build/ornith-build.* for logs.
   The worker waits up to nine minutes for the build.
3. Verify any inputs your script requires. The output directory can be new or
   contain staged inputs. Ornith does not require a specific calibration file.
4. Send /submit bmn run.sh run42, replacing run.sh with one regular file directly in
   batch/. The output argument is a single name. Review the script in Git, its
   revision and active directives. The script controls the array, resources and
   behavior. The preview is not a sandbox or a full script review.
5. Approve or reject via Telegram. Only the newest preview is valid for ten minutes.
   Approval is consumed before execution. Use Reject to invalidate a preview.
   /cancel clears queued requests and cannot undo an action already started.
   An approved pull never triggers a submission. Natural language cannot authorize actions.

Generated and Git-ignored scripts appear with [untracked]. Submission permits
untracked files but still blocks tracked changes. Pull keeps its clean-tree check.
Review generated scripts before approval. Ornith checks the script content hash
again and submits a private temporary copy with the same basename from the
checkout root. A regenerated script with different content requires a new preview.
Numeric task directories and an existing .ornith-submitted marker block reuse.
An atomic mkdir reserves output/run42/.ornith-submitted just before sbatch.
If SSH drops or sbatch fails, the marker may remain. Check /jobs, accounting and
the output before manually clearing a stale marker. Never retry blindly.
Keep the checkout, dependencies and input files stable while jobs are queued or
running. External changes can race the checks. This version does not pin binaries
or calibration files or manage job cancellation.

## Optional SLURM access

Use only where your site allows SSH automation and sharing the returned metadata
with Telegram and the VPS. Keep cluster credentials on the laptop. Leave
CLUSTER_HOST blank to disable every cluster query. Upgrade both components
using the installation instructions above before enabling it.

Use an existing trusted OpenSSH alias, here called hpc, with HostName, User and
any IdentityFile set in ~/.ssh/config. Confirm the host fingerprint through your
site before trusting the host. Test on the laptop as your desktop user.

```bash
ssh hpc 'squeue --version'
ssh -o BatchMode=yes -o PreferredAuthentications=publickey -S none hpc 'squeue --version'
```

For unattended key access add these settings to ~/.config/ornith/worker.env

```dotenv
CLUSTER_HOST=hpc
CLUSTER_AUTH=key
```

Restart with `systemctl --user restart ornith.service` and try /cluster and /jobs.
If your key uses an agent, ensure the service can reach the unlocked agent.
For a desktop agent, run `systemctl --user import-environment SSH_AUTH_SOCK`
from your logged-in terminal before restarting. No password prompts run inside the worker.

### Password option

If permitted by your site, change CLUSTER_AUTH to password and restart the service.
Open a dedicated OpenSSH connection in a separate laptop terminal as the same user.
Replace hpc with exactly the alias used in CLUSTER_HOST.

```bash
ssh -M -N -S ~/.ssh/ornith-%n -o ControlPersist=no \
  -o StrictHostKeyChecking=yes -o ClearAllForwardings=yes \
  -o ForwardAgent=no -o ForwardX11=no -o PubkeyAuthentication=no \
  -o PreferredAuthentications=keyboard-interactive,password hpc
```

Enter the password only at the OpenSSH prompt. Keep the terminal open while using
the bot. Ctrl+C closes the connection. The service uses the private control socket
in ~/.ssh (directory mode 700). Other processes under your user can also use
that connection. The worker cannot reopen it when it expires. Repeat the command
to reconnect, or change CLUSTER_AUTH back to key and restart. No password goes
in the environment file, chat, model prompt or VPS.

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

The login node needs Bash and the relevant commands in its noninteractive PATH.
Accounting requires sacct. Sites with custom quota commands may need adaptation.
Queries time out after 22 seconds and show up to 30 lines, 180 bytes per line.
These queries remain read-only. Production commands require separate configuration.
Try “Which of my jobs failed today?” then /stats. Large results return directly.
Model summaries can be inaccurate. Use direct commands to verify.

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
empty arguments except for slurm_job, which takes a validated job_id string. The worker validates the entire batch before reading anything.
It sends results back to local Ollama once for a summary. No shell, arbitrary
paths or submissions are available to the model. Replies including readings travel
through the VPS and Telegram. Summaries can remain in conversation memory.

Native calls are enabled by default. For models without tool support or to skip
the extra prompt overhead, set NATIVE_TOOLS=false in the laptop worker.env
and restart the service. Direct commands remain available.

## Settings and privacy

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


## flo_env Run 8 via Telegram

Update both relay and worker. On the worker, copy the `flo` entry from
`projects.example.json` into `~/.config/ornith/projects.json`. Set the host to
the configured SSH alias. All paths refer to the cluster. Use a clean tracked
checkout configured and built in place with CMake, a directory of input lists
containing absolute data paths and a combined v1/v2 truth model. The optional
`setup` script (default `REPORT_SETUP`) should activate ROOT including hadd
on the login node and export the environment for Slurm. Optional `efficiency`
overrides the toolkit's default efficiency file. Only use trusted projects and
scripts. Approving a stage permits execution under your cluster account.

Send each command separately and approve its preview within ten minutes.
Wait for each Slurm job to succeed before requesting the next stage.
Use `/monitor ID` with the returned job number for completion notices.

| Telegram command | Result under output/run42/ |
| --- | --- |
| `/flo flo run42 fill` | One task per visible regular list file, producing fill/ID/calib.root |
| `/flo flo run42 calibrate` | 32-CPU hadd job producing calib.root |
| `/flo flo run42 correlations` | Second array using that calibration, producing correlations/ID/correlations.root |
| `/flo flo run42 merge` | 32-CPU hadd job producing correlations.root |
| `/flo flo run42 report` | Direct SSH execution of ./process, then report/report.pdf queued for the Telegram owner |

Use a fresh run name. Keep the checkout, build, lists and data unchanged
throughout. The bot records the input fingerprint in .flo and requires a
.done marker from every successful array task before merging. Existing
standalone runs lack these markers. Failed submissions can leave reserved
directories. Inspect /jobs, batch/log, the run's Slurm logs and process.log
before starting a fresh run. Report execution has a 360-second SSH timeout
and delivery has a 20 MiB limit. The existing /merge fill alias is for
legacy corr.root files, so use /flo for this entire workflow.

## Development

In a Python 3.12 virtual environment run `pip install -r requirements.txt`
and `python -m unittest -v`. Tests use fake services.
Future submissions, resubmissions, cancellations and merges must each require
explicit approval of the exact operation. Never execute model output as shell commands.
