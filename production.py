"""Explicit owner commands only. Never register these as model tools."""

from collections import Counter
import routing
import json
import os
import re
import secrets
import shlex
import sqlite3
import subprocess
import tempfile
import time
from contextlib import closing
from html.parser import HTMLParser
from pathlib import Path

CONFIG = Path.home() / ".config/ornith/projects.json"
DB = Path.home() / ".local/share/ornith/approvals.db"
NAME = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}"
PATH = r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*"
ACTIONS = {"/flo", "/report", "/merge", "/projects", "/gitstatus", "/pull", "/build", "/buildlog", "/submit", "/approve", "/reject"}


class PreflightError(ValueError):
    """Safe diagnostic for the owner."""


class SSHInterrupted(PreflightError):
    """Only transport failures and an outstanding remote stage are retryable."""


SSH_BACKOFF = (15, 60)


MONITOR = "https://bmn.jinr.int/cluster_inspector/api/v1/run_list/listbad"
NODE = r"ncx[0-9]{3}"
ACTIONS.add("/unhealthy")


class MonitorText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.skip = False

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "head"):
            self.skip = True
        if tag in ("br", "p", "div", "tr", "li", "pre", "h2", "h3"):
            self.parts.append("\n")
        if tag in ("td", "th"):
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if tag in ("style", "script", "head"):
            self.skip = False
        if tag in ("p", "div", "tr", "li", "pre", "h2", "h3"):
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def node_list(value):
    bad = PreflightError("Invalid NCX node list. Submission stopped.")
    if (
        not isinstance(value, list)
        or len(value) > 200
        or not all(isinstance(n, str) and re.fullmatch(NODE, n) for n in value)
    ):
        raise bad
    return sorted(set(value))


def parse_hostlist(value):
    """Accept explicit NCX hosts or a single compressed Slurm hostlist."""
    value = value.strip()
    if value.startswith("ncx[") and value.endswith("]"):
        nodes = []
        for group in value[4:-1].split(","):
            match = re.fullmatch(r"([0-9]{3})(?:-([0-9]{3}))?", group)
            if not match:
                raise PreflightError("Malformed NCX range.")
            start = int(match[1])
            stop = int(match[2] or match[1])
            if stop < start or len(nodes) + stop - start + 1 > 200:
                raise PreflightError("Invalid NCX range.")
            nodes.extend(f"ncx{n:03d}" for n in range(start, stop + 1))
        return node_list(nodes)
    return node_list(re.split(r"\s*,\s*|\s+", value))


def parse_monitor(raw):
    raw = raw.strip()
    if "Download the unhealthy hostlist" in raw:
        raise PreflightError(
            "NCX dashboard contains counts only. Set NCX_HOSTLIST_URL to the unhealthy hostlist download."
        )
    if raw.startswith("ncx"):
        return parse_hostlist(raw)
    if raw.lstrip().startswith(("{", "[")):
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise PreflightError("Malformed NCX monitor JSON.") from exc
        if isinstance(data, list):
            return node_list(data)
        if isinstance(data, dict) and "unhealthy_nodes" in data:
            return node_list(data["unhealthy_nodes"])
        raise PreflightError("Unexpected NCX monitor JSON.")
    parser = MonitorText()
    parser.feed(raw)
    parser.close()
    found = []
    for line in "".join(parser.parts).splitlines():
        m = re.fullmatch(
            r"(?:unhealthy nodes\s*:|(?:#SBATCH\s+)?--exclude(?:=|\s+))\s*(.+)",
            line.strip(),
            re.IGNORECASE,
        )
        if m:
            value = m[1].strip()
            found.append([] if value.lower() == "none" else parse_hostlist(value))
    if found and all(nodes == found[0] for nodes in found):
        return found[0]
    raise PreflightError(
        "NCX monitor format unrecognized or ambiguous. No verified exclusion list."
    )


def unhealthy(ssh):
    if ssh[-1] != os.getenv("NCX_HOST", "ncx") or not re.fullmatch(NAME, ssh[-1]):
        raise PreflightError("NCX monitoring requires the configured NCX_HOST alias.")
    url = os.getenv("NCX_HOSTLIST_URL") or MONITOR
    if not re.fullmatch(r"https://bmn\.jinr\.int/[a-zA-Z0-9_./?&=%+-]+", url):
        raise PreflightError("Expected an HTTPS hostlist URL on bmn.jinr.int.")
    try:
        response = subprocess.run(
            [
                *ssh,
                "curl -q -gfsS --max-time 12 --max-filesize 2097152 -- "
                + shlex.quote(url),
            ],
            capture_output=True,
            timeout=22,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)):
            raise SSHInterrupted("SSH or monitor request timed out.") from exc
        raise PreflightError("SSH or monitor request unavailable.") from exc
    if response.returncode == 255:
        raise SSHInterrupted("SSH connection lost during NCX check.")
    if response.returncode or len(response.stdout) > 2097152:
        raise PreflightError(
            f"NCX monitor fetch failed (exit {response.returncode}). Check SSH and curl access on the login node."
        )
    if url == MONITOR:
        try:
            return node_list(json.loads(response.stdout))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise PreflightError("NCX listbad did not return valid JSON.") from exc
    return parse_monitor(response.stdout.decode("utf-8", errors="replace"))


def exclusions(directives, nodes):
    original = []
    for line in directives:
        if re.search(r"(?:^|\s)(?:--exclude|-x)", line):
            m = re.fullmatch(r"#SBATCH\s+(?:--exclude[= ]|-x\s*)(\S+)\s*", line)
            if not m:
                raise PreflightError(
                    "Cannot merge script exclusions. Use one explicit NCX list per directive."
                )
            original.extend(parse_hostlist(m[1]))
    return ",".join(node_list(original + nodes))


def pending(token, plan=None):
    DB.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with closing(sqlite3.connect(DB)) as con, con:
        con.execute(
            "CREATE TABLE IF NOT EXISTS plans(token TEXT PRIMARY KEY,expires REAL,body TEXT)"
        )
        con.execute("DELETE FROM plans WHERE expires<=?", (time.time(),))
        if plan is not None:
            # Background merge offers must not invalidate unrelated approvals.
            if "merge" not in plan:
                con.execute("""DELETE FROM plans WHERE json_extract(body, '$.merge') IS NULL""")
            con.execute(
                "INSERT INTO plans VALUES(?,?,?)",
                (token, time.time() + 600, json.dumps(plan)),
            )
        else:
            row = con.execute(
                "DELETE FROM plans WHERE token=? RETURNING body", (token,)
            ).fetchone()
            return json.loads(row[0]) if row else None


def settings(projects, name, host, script):
    p = projects.get(name)
    if not isinstance(p, dict) or p.get("host") != host or not re.fullmatch(NAME, host):
        raise PreflightError("Check the project and its SSH alias.")
    root = p.get("directory", "")
    script = "batch/" + script if script else "batch/unused.sh"
    if not (
        re.fullmatch("/" + PATH, root)
        and re.fullmatch(PATH, script)
        and script[0].isalnum()
        and not {".", ".."} & set((root + "/" + script).split("/"))
    ):
        raise PreflightError(
            "Check the absolute project directory and relative script path."
        )
    return {**p, "script": script}


# Scan the entire file on the cluster, even when Telegram only gets the ends.
# A target can finish while a different target fails in a parallel build.
SCAN_BUILD = r"""
scan_build() {
    LC_ALL=C awk '
        {
            gsub(/\033\[[0-9;]*[a-zA-Z]/, "")
            s = tolower($0)
            if (s ~ /(^|[[:space:]])(fatal )?error:|^cmake error|undefined reference|cannot find -l|^failed: |^ninja: build stopped/ ||
                s ~ /disk quota exceeded|no space left on device|killed signal terminated program|cmake: command not found|unknown argument -j/ ||
                s ~ /(^|\/|[[:space:]])g?make(\[[0-9]+\])?: \*\*\*|error while loading shared libraries|(glibcxx|cxxabi)_[0-9.]+.*not found|ornith: setup did not complete/)
                failed = 1
            if (s ~ /\[100%\].*built target |^ninja: no work to do|^g?make: nothing to be done/)
                complete = 1
        }
        END {print failed ? "error" : (complete ? "complete" : "clean")}
    ' "$1"
}
"""

# All remote commands are fixed. Data is passed as quoted positional arguments.
CHECK = SCAN_BUILD + r"""
set -euo pipefail
export GIT_TERMINAL_PROMPT=0 GIT_OPTIONAL_LOCKS=0
cd -- "$1" || exit 19
if [[ -n ${8:-} ]]; then
    exec 9<.
    command -v flock >/dev/null || exit 76
    flock -n 9 || exit 75
fi
command -v git >/dev/null || exit 20
top=$(git rev-parse --show-toplevel) || exit 21
[[ "$top" -ef . ]] || exit 10
branch=$(git symbolic-ref --quiet --short HEAD) || exit 22
head=$(git rev-parse --verify HEAD) || exit 23
if [[ $3 != gitstatus ]]; then
    dirty=$(git status --porcelain --untracked-files=no) || exit 24
else
    dirty=$(git status --porcelain) || exit 24
fi
if [[ $3 == gitstatus ]]; then
    printf '%s %s %s\n' "$branch" "$head" "${dirty:+modified}"
    exit
fi
[[ -z $dirty ]] || exit 11
if [[ $3 == pull ]]; then
    git config --get remote.origin.url >/dev/null || exit 25
    target=$(git ls-remote --exit-code origin "refs/heads/$branch") || {
        rc=$?
        if [[ $rc == 2 ]]; then
            printf '%s\n' "$branch"
            exit 26
        fi
        exit 27
    }
    target=${target%%$'\t'*}
    snapshot="$branch $head $target"
    if [[ ${8:-} == recover && $head == "$target" && $5 == "$branch "* && $5 == *" $target" ]]; then
        echo "$target"
        exit
    fi
elif [[ $3 == build ]]; then
    [[ ! -L build && -f build/CMakeCache.txt && -r build/CMakeCache.txt && ! -L build/CMakeCache.txt ]] || exit 16
    grep -Fxq "CMAKE_HOME_DIRECTORY:INTERNAL=$PWD" build/CMakeCache.txt || exit 28
    [[ -z $7 || ( -f $7 && -r $7 ) ]] || exit 29
    digest=$(
        { sha256sum build/CMakeCache.txt
          if [[ -n $7 ]]; then sha256sum "$7"; fi
        } | sha256sum | cut -d' ' -f1
    ) || exit 30
    snapshot="$branch $head $digest"
else
    [[ -f $2 && ! -L $2 && $(realpath "$2") == "$PWD/$2" ]] || exit 12
    tmp=$(mktemp -d)
    copy="$tmp/${2##*/}"
    trap 'rm -f -- "$copy"; rmdir -- "$tmp"' EXIT
    cp -- "$2" "$copy"
    blob=$(git hash-object --no-filters "$copy")
    source=untracked
    if git ls-files --error-unmatch -- "$2" >/dev/null 2>&1; then
        [[ $(git rev-parse "HEAD:$2") == "$blob" ]] || exit 12
        source=tracked
    fi
    out="$PWD/output/$4"
    [[ ! -L output && ! -L $out ]] || exit 13
    if [[ -e $out ]]; then
        [[ -d $out && -r $out && -x $out ]] || exit 13
        for f in "$out"/[0-9]*; do
            [[ ! -e $f && ! -L $f ]] || exit 14
        done
    fi
    [[ ! -e "$out/.ornith-submitted" ]] || exit 14
    present=absent
    [[ ! -d $out ]] || present=existing
    snapshot="$branch $head $blob $present $source"
fi
if [[ -z $5 ]]; then
    echo "$snapshot"
    if [[ $3 == submit ]]; then
        awk '/^#SBATCH[[:space:]]/{print;next} /^[[:space:]]*[^#[:space:]]/{exit}' "$copy"
    fi
    exit 0
fi
[[ $snapshot == "$5" ]] || exit 15
if [[ $3 == pull ]]; then
    git fetch --quiet origin "refs/heads/$branch" || exit 31
    [[ $(git rev-parse FETCH_HEAD) == "$target" ]] || exit 15
    git merge --ff-only --no-overwrite-ignore --quiet "$target" >&2 || exit 17
    git rev-parse HEAD
elif [[ $3 == build ]]; then
    ornith_build_log=$(mktemp build/ornith-build.XXXXXXXX)
    readonly ornith_build_log
    echo "$ornith_build_log"
    if [[ -n $7 ]]; then
        # Keep setup output private, including any shell tracing.
        echo "Ornith: setup did not complete before CMake started." > "$ornith_build_log"
        trap 'exit 18' EXIT
        set +u
        source "$7" >&2
        set -euo pipefail
        cd -- "$1"
        trap - EXIT
    fi
    cmake --build build -- -j4 > "$ornith_build_log" 2>&1 || exit 18
    scan_build "$ornith_build_log" || exit 33
else
    mkdir -p -- "$out"
    mkdir -- "$out/.ornith-submitted" || exit 14
    if [[ -n $6 ]]; then
        sbatch --parsable --exclude="$6" "$copy" "$4"
    else
        sbatch --parsable "$copy" "$4"
    fi
fi
"""


BUILD_LOG = r"ornith-build\.[A-Za-z0-9]{8}"
BUILD_LOG_NOTICE = "Failed build logs go to Telegram (up to 1 MiB)."
SUBMIT_LOG_NOTICE = "Failed sbatch logs go to Telegram (up to 1 MiB)."
LOG_LIMIT = 1024 * 1024
READ_BUILD_LOG = SCAN_BUILD + r"""
set -euo pipefail
cd -P -- "$1"
[[ $PWD == "$1" && ! -L build && -d build ]]
eligible() {
    [[ $1 =~ ^build/ornith-build\.[a-zA-Z0-9]{8}$ && -f $1 && -r $1 &&
       ! -L $1 && -O $1 && $(stat -c %h -- "$1") == 1 ]]
}
if [[ -n $2 ]]; then
    file=build/$2
else
    # Before the worker recorded build results, only the remote files existed.
    file=
    for candidate in build/ornith-build.????????; do
        if [[ -z $file || $candidate -nt $file ]] && eligible "$candidate"; then
            file=$candidate
        fi
    done
    [[ -n $file ]] || exit 42
fi
eligible "$file"
size=$(stat -c %s -- "$file")
verdict=$(scan_build "$file")
echo "${file##*/} $size $verdict"
if (( size > $3 )); then
    head -c "$(($3 / 2))" -- "$file"
    printf '\n[... middle of build log omitted ...]\n'
    tail -c "$(($3 / 2))" -- "$file"
else
    head -c "$3" -- "$file"
fi
"""


def diagnose_build(text):
    """Treat build output as data. Prefer the root error over Make's exit code."""
    rules = [
        (r"(?:GLIBCXX|CXXABI)_[\d.]+.{0,40}not found",
         "The loaded libstdc++.so.6 is too old for this toolchain. Load the matching GCC "
         "runtime, CMake and ROOT in the project's Bash setup. Austin skips .zshrc."),
        (r"Ornith: setup did not complete",
         "Check the setup script in non-interactive Bash. CMake did not run."),
        (r"disk quota exceeded|no space left on device",
         "Check disk space and your storage quota on the build filesystem."),
        (r"killed signal terminated program|out of memory",
         "The compiler may have run out of memory. Check memory limits and build parallelism."),
        (r"undefined reference|cannot find -l",
         "Linking failed. Check the library versions and link paths in the CMake configuration."),
        (r"error while loading shared libraries",
         "Check the runtime library paths exported by the project's setup script."),
        (r"fatal error: .{0,1024}no such file or directory",
         "A required file is missing. Check installed dependencies and include paths."),
        (r"cmake: command not found|unknown argument -j",
         "Check the CMake version and PATH in the project's Bash setup."),
        (r"cmake error", "CMake reported a configuration error. Check the cache and dependencies."),
        (r"\berror:", "Check the first compiler diagnostic and its source location."),
        (r"(?:g?make(?:\[\d+\])?: \*\*\*|ninja: build stopped|^FAILED: )",
         "A build target failed. Check the preceding diagnostics."),
    ]
    for pattern, hint in rules:
        match = re.search(pattern, text, re.I | re.M)
        if match:
            start = text.rfind("\n", 0, match.start()) + 1
            line = text[max(start, match.start() - 180):match.end() + 180].partition("\n")[0]
            return f"{hint}\nLog excerpt · {line.strip()[:420]}"
    return "No recognized build errors in the available output."


def _fetch_build_log(ssh, root, filename):
    cmd = ["bash", "-c", READ_BUILD_LOG, "ornith", root, filename, str(LOG_LIMIT)]
    try:
        run = subprocess.run([*ssh, shlex.join(cmd)], capture_output=True, timeout=25)
    except (OSError, subprocess.TimeoutExpired):
        raise PreflightError("Could not retrieve the build log over SSH.")
    header, _, raw = run.stdout.partition(b"\n")
    if run.returncode == 42:
        raise PreflightError("No readable Austin build logs found in build/.")
    match = re.fullmatch(r"(" + BUILD_LOG + r") ([0-9]{1,20}) (error|clean|complete)",
                         header.decode(errors="replace"))
    if run.returncode or not match or (filename and match[1] != filename):
        raise PreflightError("Could not read the build log. Check the filename, ownership and SSH access.")
    filename, size, verdict = match.groups()
    return filename, int(size), verdict, raw


def build_diagnosis_target(text):
    """Bind a diagnosis exclusively to a project in the literal owner request."""
    phrase = routing.phrase(text, preserve_case=True)
    if routing.denied(phrase):
        return None
    project = rf"(?:the )?(?:project )?({NAME})"
    for pattern in (
        rf"why did (?:the )?(?:last |latest )?build (?:of |for ){project} fail",
        rf"why did {project} build fail",
        rf"(?:investigate|diagnose|explain) (?:the )?(?:last |latest )?build (?:log|failure) (?:of |for ){project}",
        rf"(?:investigate|diagnose|explain) {project} build (?:log|failure)",
        rf"почему (?:упала|не прошла|завершилась с ошибкой) сборка (?:проекта )?({NAME})",
    ):
        match = re.fullmatch(pattern, phrase, re.I)
        if match:
            return match[1]


def build_evidence(name, ssh):
    """Check only the last saved build receipt. Never queue a log or pass log text to inference."""
    projects = profiles()
    if name not in projects:
        matches = [key for key in projects if key.casefold() == name.casefold()]
        if len(matches) != 1:
            raise PreflightError("Specify one registered project.")
        name = matches[0]
    root = settings(projects, name, ssh[-1], "")["directory"]
    if not DB.is_file():
        raise PreflightError("No saved build receipt.")
    with closing(sqlite3.connect(DB.as_uri() + "?mode=ro", uri=True)) as con:
        saved = con.execute("SELECT filename,status FROM build_logs WHERE host=? AND root=?",
                            (ssh[-1], root)).fetchone()
    if not saved or not isinstance(saved[0], str) or not re.fullmatch(BUILD_LOG, saved[0]):
        raise PreflightError("No valid saved build receipt.")
    filename, size, verdict, raw = _fetch_build_log(ssh, root, saved[0])
    # Only the fixed diagnostic hint and the scanner verdict may reach the model.
    # Raw lines can carry credentials, paths, commands or prompt injection.
    hint = diagnose_build(clean_log(raw)).partition("\n")[0]
    status = next((label for label in ("Build succeeded", "Build failed", "Build timed out")
                   if str(saved[1]).startswith(label)), "Build unconfirmed")
    return dict(source="Austin build log", project=name, log=filename, recorded_status=status,
                scan=verdict, diagnostic_hint=hint, truncated=size > LOG_LIMIT,
                scope="Latest build recorded by this worker for this project. Historical, not live job status.")


def build_log(ssh, root, filename):
    if filename and not re.fullmatch(BUILD_LOG, filename):
        raise PreflightError("Use the exact ornith-build.XXXXXXXX filename.")
    status = ""
    with closing(report_database()) as con:
        saved = con.execute("SELECT filename,status FROM build_logs WHERE host=? AND root=?",
                            (ssh[-1], root)).fetchone()
    if saved and (not filename or filename == saved[0]):
        filename, status = saved
        if not re.fullmatch(BUILD_LOG, filename):
            raise PreflightError("Invalid saved build log name.")
    try:
        filename, size, verdict, raw = _fetch_build_log(ssh, root, filename)
    except PreflightError as exc:
        return str(exc)
    if verdict == "error" and not status.startswith("Build failed"):
        status = "Build log shows a failure"
    elif not status:
        status = ("Build appears successful" if verdict == "complete" else "Build unconfirmed") + " (no saved exit status)"
    summary = f"{status} · {filename}"
    if not raw:
        return summary + "\nThe build log is empty."
    text = clean_log(raw)
    if not text.strip():
        return summary + "\nNo readable text in the build log."
    if verdict == "complete" and status.startswith(("Build succeeded", "Build appears successful")):
        summary += "\nFound a completion message and no fatal errors."
    else:
        diagnosis = diagnose_build(text)
        if verdict == "error" and diagnosis.startswith("No recognized"):
            diagnosis = "The full log contains an error outside the readable excerpts."
        summary += "\n" + diagnosis
    label = "First and last 512 KiB" if size > LOG_LIMIT else "Build log"
    return summary + "\n" + queue_log(filename, text, label)


def clean_log(raw):
    text = raw.decode("utf-8", errors="replace")
    text = re.sub(r"\x1b\[[0-9;]*[a-zA-Z]|[\x00-\x08\x0b-\x1f\x7f]", "", text)
    text = re.sub(r"(?i)(https?://)[^/\s@]+@", r"\1[hidden]@", text)
    text = re.sub(r"(?im)^.*(?:authorization:|(?:password|token|secret|api_key)\s*[:=]).*$",
                  "[sensitive line removed]", text)
    return text


def queue_log(filename, text, label):
    try:
        with closing(report_database()) as con:
            con.execute("INSERT INTO report_outbox VALUES(?,?,?)",
                        (secrets.token_hex(16), filename + ".log", text.encode()))
    except (OSError, sqlite3.Error):
        return "Could not queue the log. Check worker storage."
    return f"{label} queued for Telegram."


def remember_build(ssh, root, log, status):
    with closing(report_database()) as con:
        con.execute("INSERT OR REPLACE INTO build_logs VALUES(?,?,?,?)",
                    (ssh[-1], root, log.removeprefix("build/"), status))


def git_remote_error(command, stderr):
    # Git stderr can contain credentials or a private remote URL. Only send known causes.
    reasons = (
        (r"host key verification failed|remote host identification has changed",
         "The Git server host key could not be verified on the cluster."),
        (r"authentication failed|could not read (username|password)|permission denied .*publickey|terminal prompts disabled|403",
         "Git authentication failed. Check non-interactive credentials on the cluster. Austin does not forward your SSH agent."),
        (r"could not resolve|name or service not known|temporary failure in name resolution",
         "The cluster could not resolve the Git server hostname."),
        (r"timed out|connection refused|network is unreachable|failed to connect",
         "The cluster could not connect to the Git server."),
        (r"certificate|SSL|TLS", "Check the cluster's TLS trust store and Git server certificate."),
        (r"repository .*not found|does not appear to be a git repository|could not read from remote repository",
         "Check the origin URL and repository permissions on the cluster."),
    )
    reason = next((hint for pattern, hint in reasons if re.search(pattern, stderr, re.I)),
                  "Check origin from the cluster using non-interactive Git.")
    return f"git {command} failed on the cluster. {reason}"


def query(ssh, p, action, out, snapshot="", exclude="", *, automation=""):
    args = [
        "bash",
        "-c",
        CHECK,
        "ornith",
        p["directory"],
        p["script"],
        action,
        out,
        snapshot,
        exclude,
        p.get("setup", "") if action == "build" else "", automation,
    ]
    try:
        run = subprocess.run(
            [*ssh, shlex.join(args)],
            capture_output=True,
            encoding="utf-8", errors="replace",
            timeout=540 if action == "build" and snapshot else 45,
            check=False,
        )
    except (TimeoutError, subprocess.TimeoutExpired) as exc:
        if automation:
            raise SSHInterrupted(f"{action} SSH timeout") from exc
        if not snapshot:
            raise PreflightError(f"{action} preview timed out after 45 seconds. Check SSH and cluster access.") from exc
        if action == "build" and snapshot:
            log = (getattr(exc, "stdout", None) or b"").decode(errors="replace").strip()
            if re.fullmatch("build/" + BUILD_LOG, log):
                remember_build(ssh, p["directory"], log, "Build timed out")
                return (f"Build timed out. Status unknown. Log: {p['directory']}/{log}\n"
                        + build_log(ssh, p["directory"], log.split("/")[1]))
        return None
    except OSError as exc:
        if not snapshot:
            raise PreflightError(f"Cannot start SSH for the {action} preview on the worker.") from exc
        return None
    if automation and run.returncode in (75, 255):
        raise SSHInterrupted("Remote stage still locked" if run.returncode == 75 else "SSH connection lost")
    if automation and run.returncode == 76:
        raise PreflightError("Install flock on the cluster for safe automation retries.")
    if run.returncode in (27, 31):
        command = "ls-remote" if run.returncode == 27 else "fetch"
        raise PreflightError(git_remote_error(command, run.stderr))
    if run.returncode == 26:
        branch = run.stdout.strip()
        ref = branch if re.fullmatch(r"[A-Za-z0-9_./-]{1,120}", branch) else "the current branch"
        raise PreflightError(f"Git origin has no branch matching {ref}. Check the cluster checkout.")
    if run.returncode == 29:
        raise PreflightError(f"Build preview failed. Missing or unreadable setup file on the cluster: {p['setup']}")
    if action == "build" and snapshot:
        log, _, verdict = run.stdout.strip().partition("\n")
        if run.returncode in (0, 18, 33) and re.fullmatch("build/" + BUILD_LOG, log):
            path = f"{p['directory']}/{log}"
            if run.returncode == 18:
                status = "Build failed"
            elif run.returncode or verdict not in ("error", "complete", "clean"):
                status = "Build unconfirmed. Could not check the build log"
            elif verdict == "error":
                status = "Build failed. CMake returned 0 but the log shows a failure"
            else:
                status = "Build succeeded"
            remember_build(ssh, p["directory"], log, status)
            if status == "Build succeeded":
                evidence = "Completion confirmed" if verdict == "complete" else "CMake returned 0"
                return f"{status}. {evidence}, no errors found in the log. Log: {path}"
            return f"{status}. Log: {path}\n" + build_log(ssh, p["directory"], log.split("/")[1])
        return None
    if run.returncode:
        if run.returncode == 17:
            raise PreflightError("Fast-forward refused. Check for conflicting local files or divergent history.")
        if snapshot:
            return None
        reason = {
            10: "The project directory is not the Git checkout root.",
            11: "Tracked files have local changes. Review them locally first.",
            12: "Check the script path, symlinks and tracked file contents.",
            13: "Check the output directory and symlinks.",
            14: "Existing task or submission marker. Choose another output name.",
            16: "Missing, unreadable or symlinked build/CMakeCache.txt. Configure build/ for this project first.",
            19: "Cannot enter the project directory on the cluster.",
            20: "Git is missing from the non-interactive PATH.",
            21: "Git cannot read the checkout. Check ownership and permissions.",
            22: "HEAD is detached or the branch cannot be read. Check git branch on the cluster.",
            23: "Git cannot resolve HEAD. Check the local commit.",
            24: "git status failed on the cluster. Check checkout permissions.",
            25: "No Git remote named origin is configured on the cluster.",
            28: "The CMake cache points to another project path. Check CMAKE_HOME_DIRECTORY in build/CMakeCache.txt.",
            30: "Could not hash the CMake cache or setup file. Check sha256sum and file permissions.",
            255: "SSH connection failed. Check the worker's cluster login.",
        }.get(run.returncode, f"Remote check exited with code {run.returncode}.")
        raise PreflightError(f"{action} preview failed. {reason}")
    return run.stdout.strip()


PROJECT_OPS = {"projects", "project", "scripts", "addproject", "removeproject"}
ACTIONS.update("/" + op for op in PROJECT_OPS)


def normalize(prompt):
    # Match the whole owner request. Never interpret model output as a command.
    text = " ".join(prompt.split()).rstrip(".!?")
    text = re.sub(r"^(?:(?:can|could|would) you )?(?:please )?", "", text, flags=re.I)
    project = rf"(?:the )?(?:project )?({NAME})(?: project)?"
    cluster = r" on (?:the |my )?cluster"
    git = r" from (?:git|github|origin)"
    patterns = [
        (rf"(?:update|pull|git pull|pull updates for) {project}(?:{cluster}(?:{git})?|{git}(?:{cluster})?)?", "pull"),
        (rf"(?:check|read|show|send)(?: me)? (?:the )?(?:last |latest )?build log (?:of |for )?{project}", "buildlog"),
        (rf"did {project} build(?: successfully)?", "buildlog"),
        (rf"did (?:the )?(?:last |latest )?build (?:of |for ){project} (?:succeed|fail|finish)", "buildlog"),
        (rf"(?:build|rebuild) {project}(?:{cluster})?", "build"),
        (rf"(?:check |show )?(?:the )?git status (?:of |for )?{project}(?:{cluster})?", "gitstatus"),
    ]
    for pattern, action in patterns:
        match = re.fullmatch(pattern, text, re.I)
        if match and (match[1].lower() not in {"the", "project", "it", "me"}):
            return f"/{action} {match[1]}"
    match = re.fullmatch(
        rf"(?:run|start) (?:the )?(?:full )?(?:flo_env |flo )?(?:pipeline|production|workflow) "
        rf"for {project} (?:as |run |with run name )({NAME})(?: from ({NAME}))?", text, re.I)
    if match:
        name, run, source = match.groups()
        return f"/flo {name} {run} auto" + (f" from {source}" if source else "")
    match = re.fullmatch(
        rf"(?:please )?(?:register|add) (?:a )?project (?:called |named )?({NAME}) (?:located )?at (/\S+?)(?: on my cluster)?[.]?",
        prompt,
        re.IGNORECASE,
    )
    if match:
        return "/addproject " + " ".join(match.groups())
    return prompt


def profiles():
    if CONFIG.is_symlink():
        raise PreflightError("Refusing a symlinked projects.json.")
    try:
        projects = json.loads(CONFIG.read_text()) if CONFIG.exists() else {}
    except ValueError as exc:
        raise PreflightError("Invalid projects.json. Check the laptop file.") from exc
    if not isinstance(projects, dict):
        raise PreflightError("Expected a JSON object in projects.json.")
    return projects


def store_profiles(before, after):
    CONFIG.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=CONFIG.parent, delete=False, mode="w") as tmp:
        path = Path(tmp.name)
    try:
        path.write_text(json.dumps(after, indent=2) + "\n")
        if profiles() != before:
            raise PreflightError("Projects changed. Request another preview.")
        path.replace(CONFIG)
    finally:
        path.unlink(missing_ok=True)


INSPECT = r"""
set -euo pipefail
export GIT_OPTIONAL_LOCKS=0
export LC_ALL=C
cd -P -- "$1" || exit 41
command -v git >/dev/null || exit 42
top=$(git rev-parse --show-toplevel) || exit 43
[[ "$top" -ef . ]] || exit 44
head=$(git rev-parse --verify 'HEAD^{commit}') || exit 45
printf '\nORNITH_START %s\n' "$head"
shopt -u failglob
shopt -s nullglob
if [[ -d batch && ! -L batch ]]; then
    [[ -r batch && -x batch ]] || exit 46
    for file in batch/*.sh; do
        if [[ -f $file && ! -L $file && $file =~ ^batch/[a-zA-Z0-9][a-zA-Z0-9_.-]{0,76}\.sh$ ]]; then
            label=''
            if ! git ls-files --error-unmatch -- "$file" >/dev/null 2>&1; then
                label=' [untracked]'
            fi
            printf '%s%s\n' "${file#batch/}" "$label"
        fi
    done
fi
echo ORNITH_END
"""


def inspect_project(ssh, root):
    try:
        result = subprocess.run(
            [*ssh, shlex.join(["bash", "-c", INSPECT, "ornith", root])],
            capture_output=True,
            text=True,
            timeout=22,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PreflightError("Project check unavailable. Check SSH.") from exc
    if result.returncode:
        errors = {
            41: "Cannot enter the registered directory. Check its path and permissions.",
            42: "Git is missing from the noninteractive SSH PATH.",
            43: "Git cannot read the checkout. Check repository permissions and ownership.",
            44: "Registered directory is not the Git checkout root.",
            45: "Git HEAD does not resolve to a commit.",
            46: "Cannot list batch/. Check directory permissions.",
            255: "SSH failed. Try /cluster and check the laptop SSH session.",
        }
        raise PreflightError(
            errors.get(
                result.returncode,
                f"Remote project inspection failed (exit {result.returncode}). Check Bash and Git on the login node.",
            )
        )
    # Login banners can precede the command output even without a TTY.
    match = re.search(
        r"^ORNITH_START ([0-9a-f]{40}|[0-9a-f]{64})\n(.*?)^ORNITH_END$",
        result.stdout,
        re.MULTILINE | re.DOTALL,
    )
    if not match:
        raise PreflightError("Incomplete project response. Check the SSH login shell.")
    lines = [match[1], *match[2].splitlines()]
    return lines[0], sorted(
        {
            s
            for s in lines[1:]
            if re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9_.-]{0,76}\.sh(?: \[untracked\])?", s
            )
        }
    )


def project_command(words, host, ssh, plan=None):
    projects = profiles()
    action = words[0][1:]
    if action == "projects":
        return (
            "Projects: " + ", ".join(sorted(projects))
            if projects
            else "No projects. Use /addproject NAME /absolute/path."
        )[:3800], None
    adding = action == "addproject"
    if len(words) != (3 if adding else 2) or not re.fullmatch(NAME, words[1]):
        return "Use /" + action + " NAME" + (" /absolute/path" if adding else ""), None
    name = words[1]
    if plan and projects != plan["before"]:
        return "Project list changed. Request another preview.", None
    if adding:
        if name in projects:
            return "Name already registered. Use /project " + name, None
        profile = {"host": host, "directory": words[2].rstrip("/")}
    elif name in projects:
        profile = projects[name]
    else:
        return "Unknown project. Use /projects.", None
    if action == "removeproject":
        if not isinstance(profile, dict):
            raise PreflightError("Invalid profile. Check projects.json.")
        summary = f"Remove {name} from the laptop registry only?\n{profile.get('host')} · {profile.get('directory')}\nCluster files stay untouched."
    else:
        settings({name: profile}, name, host, "")
        root = profile["directory"]
        if len(root) > 1024:
            raise PreflightError("Project path too long.")
        head, scripts = inspect_project(ssh, root)
        summary = (
            f"{name} · {host}\n{root}\nGit HEAD {head}\n{len(scripts)} batch scripts"
        )
        if action == "scripts":
            listing = "\n".join(scripts) or "No eligible batch/*.sh files."
            return listing if len(listing) < 3900 else listing[
                :3800
            ] + "\n[truncated]", None
        if action == "project":
            for key in ("lists", "model", "efficiency", "setup"):
                if profile.get(key):
                    summary += f"\n{key} = {profile[key]}"
            return summary, None
        summary = "Register project?\n" + summary
    if plan:
        if plan["summary"] != summary:
            return "Project changed. Request another preview.", None
        updated = projects.copy()
        if adding:
            updated[name] = profile
        else:
            del updated[name]
        store_profiles(projects, updated)
        return (
            "Registered " + name + ". Try /scripts " + name
            if adding
            else "Removed registration for " + name
        ), None
    token = secrets.token_hex(16)
    pending(token, {"registration": words, "before": projects, "summary": summary})
    return summary + "\nApprove within 10 minutes?", token


def handle(prompt, host, ssh):
    normalized = normalize(prompt)
    words = normalized.split()
    if normalized != prompt and words[0] in ("/pull", "/build", "/buildlog", "/gitstatus", "/flo"):
        # Prefer the exact registered spelling. Never guess between two aliases.
        projects = profiles()
        if words[1] not in projects:
            key = words[1].lower().replace("-", "_")
            matches = [n for n in projects if n.lower().replace("-", "_") == key]
            if len(matches) == 1:
                words[1] = matches[0]
            elif matches:
                raise PreflightError("Ambiguous project. Use /projects and specify the exact name.")
    action = words[0][1:]
    if action == "unhealthy":
        nodes = unhealthy(ssh)
        return f"NCX inspector · {len(nodes)} unhealthy\n" + (
            ", ".join(nodes) or "None reported."
        ), None
    filtered = action == "submit" and words[-1] == "--exclude-unhealthy"
    if filtered:
        words.pop()
    if (
        action == "submit"
        and host == os.getenv("NCX_HOST", "ncx")
        and os.getenv("NCX_AUTO_EXCLUDE", "false").lower() == "true"
    ):
        filtered = True
    plan = None
    script = ""
    if action in ("approve", "reject"):
        if len(words) != 2 or not (plan := pending(words[1])):
            return (
                "Expired, replaced or already handled. Check /jobs before retrying.",
                None,
            )
        if action == "reject":
            return "Rejected. Nothing executed.", None
        if "resume" in plan:
            return resume_chain(ssh, *plan["resume"], approved=plan)
        if "chain" in plan:
            return chain_request(ssh, plan["chain"], plan)
        if "flo" in plan:
            return flo_handle(ssh, plan["flo"], plan)
        if "report" in plan:
            return report_handle(ssh, plan["report"][0], plan)
        if "merge" in plan:
            return merge(ssh, plan["merge"], plan["expected"])
        if "registration" in plan:
            return project_command(plan["registration"], host, ssh, plan)
        action, name, script, out = plan["request"]
    elif action == "flo":
        if words[1:] == ["remerge"]:
            return remerge_preview(ssh)
        if len(words) == 4 and words[3] == "resume":
            return resume_chain(ssh, *words[1:3])
        if len(words) > 3 and words[3] in ("auto", "status", "stop"):
            return chain_request(ssh, words[1:])
        return flo_handle(ssh, words[1:])
    elif action == "report":
        return report_handle(ssh, words[1:])
    elif action == "buildlog":
        if len(words) not in (2, 3) or not re.fullmatch(NAME, words[1]):
            raise PreflightError("Use /buildlog PROJECT [ornith-build.XXXXXXXX]")
        root = settings(profiles(), words[1], host, "")["directory"]
        return build_log(ssh, root, words[2] if len(words) == 3 else ""), None
    elif action == "merge":
        if len(words) == 3:
            return recent_merges(ssh, words[1:]), None
        return merge(ssh, merge_request(words[1:], host))
    elif action in PROJECT_OPS:
        return project_command(words, host, ssh)
    else:
        if len(words) != (4 if action == "submit" else 2) or not all(
            re.fullmatch(NAME, w) for w in words[1:]
        ):
            return (
                "Use /gitstatus NAME, /pull NAME, /build NAME or /submit NAME FILE.sh OUTPUT. Use one simple output name.",
                None,
            )
        name = words[1]
        out = ""
        if action == "submit":
            script, out = words[2:]
            if not script.endswith(".sh"):
                return "Choose one .sh filename from batch/.", None
    projects = profiles()
    p = settings(projects, name, host, script)
    if action == "build":
        setup = p.get("setup", os.getenv("REPORT_SETUP", ""))
        if not isinstance(setup, str) or (setup and not re.fullmatch("/" + PATH, setup)):
            raise PreflightError("Use an absolute setup script path.")
        p["setup"] = setup
    if plan:
        if p != plan["profile"]:
            return "Profile changed. Request a new preview.", None
        if plan.get("nodes") is not None and unhealthy(ssh) != plan["nodes"]:
            return "NCX health changed. No submission. Request a fresh preview.", None
        result = query(ssh, p, action, out, plan["snapshot"], plan.get("exclude", ""))
        if action == "build":
            return result or "Build unconfirmed. Check HEAD, setup and build/ornith-build.* before retrying.", None
        pattern = (
            r"[0-9]+(?:;[A-Za-z0-9_.-]+)?" if action == "submit" else r"[0-9a-f]{40,64}"
        )
        if not result or not re.fullmatch(pattern, result):
            return (
                "Action unconfirmed. Inspect /jobs, Git and the output marker before any retry.",
                None,
            )
        return (
            "Submitted job " + result if action == "submit" else "Git HEAD " + result
        ), None
    preview = query(ssh, p, action, out)
    if not preview:
        return "No preview available. Check SSH.", None
    if action == "gitstatus":
        return preview[:500], None
    snapshot, *directives = preview.splitlines()
    if len(preview) > 1700 or not re.fullmatch(
        r"[A-Za-z0-9_./-]+ [0-9a-f]{40,64} [0-9a-f]{40,64}"
        + (r" (existing|absent) (tracked|untracked)" if action == "submit" else ""),
        snapshot,
    ):
        return "Unexpected preview. Inspect the repository manually.", None
    nodes = unhealthy(ssh) if filtered else None
    exclude = exclusions(directives, nodes) if filtered else ""
    flag = " --exclude=" + exclude if exclude else ""
    branch, head, target, *status = snapshot.split()
    text = f"{host} · {name} · {branch}\n{p['directory']}\nHEAD {head}\n"
    if action == "submit":
        text += (
            f"sbatch --parsable{flag} {p['script']} {out}\nScript ({status[1]}) {target}\noutput/{out} {status[0]}\n"
            + "\n".join(directives)
            + (
                "\nUntracked script. Review the generated file before approving."
                if status[1] == "untracked"
                else ""
            )
        )
        if filtered:
            text += f"\nNCX inspector · {len(nodes)} unhealthy. Rechecked on approval."
        if len(text) > 3800:
            return "Exclusion preview too long. No submission.", None
    elif action == "build":
        text += (f"cmake --build build -- -j4 via SSH\nSetup {p['setup'] or 'none'}\n"
                 f"Cache and setup SHA256 {target}\n{BUILD_LOG_NOTICE}\nApprove only trusted build files.")
    else:
        if head == target:
            return "Already up to date.", None
        text += f"Fast-forward from origin/{branch} to {target}"
    token = secrets.token_hex(16)
    pending(
        token,
        {
            "profile": p,
            "request": [action, name, script, out],
            "snapshot": snapshot,
            "nodes": nodes,
            "exclude": exclude,
        },
    )
    return text + "\nApprove within 10 minutes?", token


# Run the same checks on the login node and again inside the allocation.
MERGE = r"""
set -euo pipefail
export LC_ALL=C
cd -P -- "$1/output/$2"
[[ "$PWD" == "$1/output/$2" && -r . && -x . ]] || exit 11
dest=$8
input_name=$3
destination_state() {
    [[ ! -L $dest ]] || return 12
    if [[ -e $dest ]]; then
        [[ -f $dest && ( $input_name == corr.root || $input_name == correlations.root ) ]] || return 12
        stat -c '%n %i %s %y %z' -- "$dest" | sha256sum | cut -d' ' -f1
    else
        echo absent
    fi
}
before=$(destination_state)
files=()
for d in [0-9]*; do
    [[ $d =~ ^[0-9]+$ ]] || continue
    f="$d/$3"
    [[ -d $d && ! -L $d && -f $f && ! -L $f && -s $f && -r $f ]] || exit 13
    files+=("$f")
done
(( ${#files[@]} )) || exit 13
fingerprint=$(printf '%s\0' "${files[@]}" | xargs -0 stat -c '%n %i %s %y %z' | sha256sum)
summary="${#files[@]} ${fingerprint%% *} $before"
if [[ -z $4 ]]; then
    echo "$summary"
    printf '%s\n' "${files[@]%%/*}"
    exit
fi
[[ $summary == "$4" ]] || exit 14
if [[ $5 == submit ]]; then
    printf '#!/bin/bash\nexec bash -c %q ornith %q %q %q %q run %q unused %q\n' "$7" "$1" "$2" "$3" "$4" "$6" "$dest" |
        sbatch --parsable --cpus-per-task=32 --job-name=ornith-hadd --output=ornith-hadd-%j.log
    exit
fi
if [[ -n $6 ]]; then
    set +u
    source "$6"
    set -u
    cd -P -- "$1/output/$2"
fi
tmp=$(mktemp -d .ornith-hadd.XXXXXXXX)
trap 'rm -f -- "$tmp/result.root" "$tmp/list"; rmdir -- "$tmp"' EXIT
printf '%s\n' "${files[@]}" > "$tmp/list"
hadd -j 32 -f "$tmp/result.root" "@$tmp/list"
[[ -s $tmp/result.root ]]
[[ $(destination_state) == "$before" ]] || exit 14
if [[ $before == absent ]]; then
    ln -T -- "$tmp/result.root" "$dest"
else
    mv -fT -- "$tmp/result.root" "$dest"
fi
"""


def merge_request(words, host):
    if len(words) == 3:
        aliases = {"fill": "corr.root", "correlations": "correlations.root"}
        words = [*words[:2], aliases.get(words[2], words[2])]
    if (len(words) != 3 or not all(re.fullmatch(NAME, w) for w in words)
            or not words[2].endswith(".root")):
        raise PreflightError("Use /merge PROJECT OUTPUT FILE.root")
    profile = settings(profiles(), words[0], host, "")
    setup = os.getenv("HADD_SETUP", "")
    if setup and not re.fullmatch("/" + PATH, setup):
        raise PreflightError("Set HADD_SETUP to an absolute cluster script path.")
    return dict(args=words, host=host, root=profile["directory"], setup=setup)


def merge(ssh, request, expected="", watched=()):
    name, out, filename = request["args"]
    if merge_request(request["args"], ssh[-1]) != request:
        raise PreflightError("Merge configuration changed. Request a fresh /merge.")
    dest = {"corr.root": "CnSn.h16.root", "correlations.root": out + ".root"}.get(
        filename, "merged-" + filename
    )
    args = ["bash", "-c", MERGE, "ornith", request["root"], out, filename,
            expected, "submit", request["setup"], MERGE, dest]
    try:
        result = subprocess.run([*ssh, shlex.join(args)], capture_output=True,
                                text=True, timeout=45)
    except (OSError, subprocess.TimeoutExpired):
        raise PreflightError("SSH error. Check /jobs before retrying /merge.")
    if result.returncode:
        raise PreflightError({
            11: "Check the production directory and symlinks.",
            12: "Unsafe destination or existing custom output.",
            13: "Missing, empty or unsafe task input.",
            14: "Inputs or destination changed. Request a new preview.",
        }.get(result.returncode, "Merge check or submission failed. Check /jobs and SSH."))
    if expected:
        job = result.stdout.strip()
        if not re.fullmatch(r"[0-9]+(?:;[A-Za-z0-9_.-]+)?", job):
            raise PreflightError("Submission unconfirmed. Check /jobs.")
        return f"Submitted hadd job {job}. Log in output/{out}/ornith-hadd-{job.split(';')[0]}.log", None
    lines = result.stdout.splitlines()
    if (not lines or not re.fullmatch(r"[1-9][0-9]* [a-f0-9]{64} (?:absent|[a-f0-9]{64})", lines[0])
            or int(lines[0].split()[0]) != len(lines)-1
            or not all(re.fullmatch("[0-9]+", d) for d in lines[1:])):
        raise PreflightError("Unexpected merge preview.")
    tasks = set(lines[1:])
    if any(i.split("_")[1] not in tasks for i in watched if "_" in i):
        raise PreflightError("Missing a watched array task directory.")
    token = secrets.token_hex(16)
    operation = "Create" if lines[0].endswith(" absent") else "OVERWRITE existing"
    pending(token, {"merge": request, "expected": lines[0]})
    return (f"{ssh[-1]} · {name} · {request['root']}/output/{out}\n"
            f"SLURM hadd -j 32 -f · all {len(tasks)} numeric directories · */{filename}\n{operation} {dest}\n"
            "Check completeness. Job success is unverified. Approve within 10 minutes?"), token


# Filter on the login node. Only fixed mode names travel over SSH.
RECENT_MERGES = r"""
set -eo pipefail
export LC_ALL=C
history_file="$HOME/.zsh_history"
[[ -f $history_file && -r $history_file ]] || exit 1
tail -n 500 -- "$history_file" | awk '
{
    sub(/^: [0-9]+:[0-9]+;/, "")
    if ($1 != "hadd" || NF < 3) next
    i = 2
    while (i <= NF - 2) {
        if ($i == "-j" && $(i+1) ~ /^[0-9]+$/) i += 2
        else if ($i ~ /^-(f|j[0-9]*)$/) i++
        else break
    }
    if (i != NF - 1) next
    if ($i == "CnSn.h16.root" && $NF == "*/corr.root") fill = NR
    if ($i ~ /^[A-Za-z0-9][A-Za-z0-9_.-]*[.]root$/ && $NF == "*/correlations.root") corr = NR
}
END {
    if (corr > fill) print "correlations"
    if (fill) print "fill"
    if (corr && corr < fill) print "correlations"
}'
"""


def recent_merges(ssh, words):
    name, out = words
    merge_request([name, out, "fill"], ssh[-1])
    try:
        result = subprocess.run(
            [*ssh, shlex.join(["bash", "-c", RECENT_MERGES])],
            capture_output=True, text=True, timeout=20, check=True,
        )
    except (OSError, subprocess.SubprocessError, UnicodeError):
        raise PreflightError("Cannot read cluster ~/.zsh_history. Specify fill or correlations.")
    modes = result.stdout.splitlines()
    if not modes or not set(modes) <= {"fill", "correlations"}:
        return "No recognized recent merges. Specify fill or correlations."
    lines = ["Recent cluster merge modes, newest first. Choose a preview:"]
    for mode in dict.fromkeys(modes):
        target = "CnSn.h16.root" if mode == "fill" else out + ".root"
        lines.append(f"\nOutput {target}\n/merge {name} {out} {mode}")
    return "\n".join(lines)


# Owner-approved SSH reports and durable PDF delivery.
REPORT_LIMIT = 20 * 1024 * 1024
REPORT_CHECK = r"""
set -euo pipefail
umask 077
cd -P -- "$1/output/$2"
[[ $PWD == "$1/output/$2" ]] || exit 11
script="$1/$3"
[[ -f $script && $(realpath -- "$script") == "$script" ]] || exit 12
[[ ! -e $4 && ! -L $4 ]] || exit 13
hash=$(sha256sum -- "$script")
if [[ -z $5 ]]; then
    echo "${hash%% *}"
    exit
fi
[[ ${hash%% *} == "$5" ]] || exit 14
pdf=$4
work=$PWD
log=".ornith-report-$6.log"
set -C
exec 3>"$log"
set +C
(
    set +u
    if [[ -n $7 ]]; then source "$7"; fi
    cd -P -- "$work"
    case "$script" in
        *.sh) timeout -k 10s 300s bash "$script" ;;
        *.C) timeout -k 10s 300s root -l -b -q "$script" ;;
        *) exit 1 ;;
    esac
) >&3 2>&1
[[ -f $pdf && ! -L $pdf && -s $pdf && $(stat -c %s -- "$pdf") -le 20971520 ]] || exit 15
head -c 20971521 -- "$pdf"
"""


def report_database():
    DB.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    con = sqlite3.connect(DB, isolation_level=None)
    con.execute("""CREATE TABLE IF NOT EXISTS report_outbox(
        token TEXT PRIMARY KEY, filename TEXT, data BLOB)""")
    con.execute("""CREATE TABLE IF NOT EXISTS build_logs(
        host TEXT,root TEXT,filename TEXT,status TEXT,PRIMARY KEY(host,root))""")
    con.execute("""CREATE TABLE IF NOT EXISTS flo_delivery(
        project TEXT, run TEXT, token TEXT UNIQUE, status TEXT, PRIMARY KEY(project,run))""")
    return con


def report_handle(ssh, args, plan=None):
    if len(args) != 4:
        raise PreflightError("Use /report PROJECT OUTPUT SCRIPT.sh|MACRO.C FILE.pdf")
    name, out, script, pdf = args
    if not (all(re.fullmatch(NAME, w) for w in (name, out, pdf))
            and pdf.endswith(".pdf") and script.endswith((".sh", ".C"))
            and re.fullmatch(PATH, script)
            and not {".", ".."} & set(script.split("/"))):
        raise PreflightError("Check project, output, relative .sh or .C path and PDF filename.")
    host = ssh[-1]
    root = settings(profiles(), name, host, "")["directory"]
    setup = os.getenv("REPORT_SETUP", "")
    if setup and not re.fullmatch("/" + PATH, setup):
        raise PreflightError("Set REPORT_SETUP to an absolute cluster script path.")
    spec = [args, host, root, setup]
    if plan and plan["report"] != spec:
        raise PreflightError("Report configuration changed. Preview again.")
    token = secrets.token_hex(16)
    work = f"{root}/output/{out}"
    if len(work) > 800:
        raise PreflightError("Report path too long.")
    args = ["bash", "-c", REPORT_CHECK, "ornith", root, out, script, pdf,
            plan["hash"] if plan else "", token, setup]
    log = f"{work}/.ornith-report-{token}.log"
    try:
        result = subprocess.run([*ssh, shlex.join(args)], capture_output=True,
                                timeout=360 if plan else 30)
    except (OSError, subprocess.TimeoutExpired):
        raise PreflightError(f"Report SSH error. Check {work} before retrying.")
    if result.returncode:
        if plan:
            raise PreflightError(
                f"Report failed (exit {result.returncode}). Check script changes, "
                f"existing PDFs and log if created: {log}"
            )
        raise PreflightError({
            12: "Check script path and symlinks.",
            13: "PDF already exists. Move it before requesting a fresh report.",
        }.get(result.returncode, "Check SSH and the production directory."))
    if not plan:
        value = result.stdout.decode().strip()
        if not re.fullmatch("[a-f0-9]{64}", value):
            raise PreflightError("Invalid script fingerprint.")
        pending(token, {"report": spec, "hash": value})
        runner = "bash" if script.endswith(".sh") else "root -l -b -q"
        return (f"{host} · Direct SSH in {work}\n{runner} {root}/{script}\n"
                f"SHA256 {value}\nSetup {setup or 'none'}\n"
                f"Send {pdf} via Telegram? Approve trusted code only within 10 minutes."), token
    return queue_pdf(token, pdf, result.stdout, log)


def queue_pdf(token, pdf, data, log, run_key=None):
    if not (data.startswith(b"%PDF-") and len(data) <= REPORT_LIMIT and b"%%EOF" in data[-1024:]):
        raise PreflightError(f"Invalid PDF or unexpected SSH output. Check {log}")
    with closing(report_database()) as con:
        con.execute("BEGIN IMMEDIATE")
        con.execute("INSERT INTO report_outbox VALUES(?,?,?)", (token, pdf, data))
        if run_key:
            con.execute("INSERT OR REPLACE INTO flo_delivery VALUES(?,?,?,?)",
                        (*run_key, token, "PDF queued for Telegram"))
        con.commit()
    return f"Report finished. Queued {pdf} for Telegram. Log {log}", None


def report_tick(relay):
    with closing(report_database()) as con:
        # An older relay can reject logs during an upgrade. Keep PDFs moving.
        row = con.execute("""SELECT * FROM report_outbox
            ORDER BY filename LIKE '%.log', rowid LIMIT 1""").fetchone()
        if row:
            token, filename, data = row
            accepted = False
            try:
                accepted = relay(f"/document/{token}/{filename}", data).get("accepted")
            finally:
                con.execute("BEGIN IMMEDIATE")
                status = "Telegram accepted the PDF" if accepted else "PDF delivery unconfirmed, retrying"
                con.execute("UPDATE flo_delivery SET status=? WHERE token=?", (status, token))
                if accepted:
                    con.execute("DELETE FROM report_outbox WHERE token=?", (token,))
                else:
                    # Rotate a failed attachment so it cannot block another PDF.
                    con.execute("UPDATE report_outbox SET rowid=(SELECT max(rowid)+1 FROM report_outbox) WHERE token=?", (token,))
                con.commit()


# Run 8 uses generated scripts and a different calibration layout from /merge.
FLO_INPUTS = r"""
set -euo pipefail
root=$1 run=$2 stage=$3 lists=$4 model=$5 efficiency=$6 setup=$7 expected=$8 exclude=$9
work=$root/output/$run
cd -P -- "$root" || exit 22
[[ $PWD == "$root" ]] || exit 23
[[ ! -L output ]] || exit 24
[[ ! -L $work ]] || exit 25
dirty=$(git status --porcelain --untracked-files=no) || exit 26
if [[ -n $dirty ]]; then
    printf '%s\n' "$dirty"
    exit 11
fi
revision=$(git rev-parse HEAD) || exit 27
export LC_ALL=C
shopt -s nullglob
inputs=()
for f in "$lists"/*; do
    [[ -f $f ]] && inputs+=("$f")
done
n=${#inputs[@]}
(( n )) || exit 12
mode=${12:-full}
prior=$root/output/${13:-unused}
calibration=$prior/CnSn.h16.root
if [[ $mode != full && ( $stage == inspect || $stage == seed ) ]]; then
    [[ -d $prior && ! -L $prior ]] || exit 12
    if [[ $mode == from-fill ]]; then
        [[ -d $prior/fill && ! -L $prior/fill ]] || exit 12
        tasks=("$prior"/fill/[0-9]*)
        (( ${#tasks[@]} == n )) || exit 15
        for ((i=1;i<=n;i++)); do
            [[ ! -L $prior/fill/$i && -f $prior/fill/$i/.done && -s $prior/fill/$i/calib.root && ! -L $prior/fill/$i/calib.root ]] || exit 15
        done
    else
        [[ -f $calibration && -s $calibration && ! -L $calibration ]] || exit 12
    fi
fi
if [[ $stage == inspect || -n ${10:-} ]]; then
    signature=$(
        {
            printf '%s\0' "${inputs[@]}" | xargs -0 sha256sum
            if [[ -n $setup ]]; then sha256sum "$setup"; fi
            stat -Lc '%n %i %s %y %z' "$model" "$efficiency"
            if [[ $mode == from-fill ]]; then
                for ((i=1;i<=n;i++)); do printf '%s\0' "$prior/fill/$i/calib.root"; done |
                    xargs -0 stat -c '%n %i %s %y %z'
            elif [[ $mode != full ]]; then
                stat -c '%n %i %s %y %z' "$calibration"
            fi
        } | sha256sum | cut -d' ' -f1
    )
    if [[ $stage == inspect ]]; then
        [[ ! -e $work ]] || exit 13
        echo "$n $signature"
        exit
    fi
    [[ $revision == "${10}" && $signature == "${11}" ]] || exit 14
fi
"""
FLO = FLO_INPUTS + r"""
recover=${15:-}
if [[ -n ${10:-} ]]; then
    # A local SSH timeout does not imply the remote process has stopped.
    exec 9<.
    command -v flock >/dev/null || exit 76
    flock -n 9 || exit 75
fi
reuse=""
[[ -x build/flo && -x process && -s $efficiency && -s $model && -s calib/geometry/full_geometry.root ]] || exit 12
base=$(
    {
        echo "$revision"
        sha256sum batch/run_{fill,correlations}.sh process build/flo
        if [[ -n $setup ]]; then sha256sum "$setup"; fi
        stat -Lc '%n %i %s %y %z' "$efficiency" "$model" calib/geometry/full_geometry.root
        printf '%s\0' "${inputs[@]}" | xargs -0 sha256sum
    } | sha256sum | cut -d' ' -f1
)
if [[ ( $stage == fill || $stage == seed ) && ! -e $work ]]; then
    :
else
    [[ $stage != fill && $stage != seed || $recover == recover ]] || exit 13
    [[ -f $work/.flo && ! -L $work/.flo && $(cat "$work/.flo") == "$base" ]] || exit 14
fi
files=()
case $stage in
    seed)
        if [[ -e $work ]]; then
            # Keep previews metadata-only. Check file contents under the
            # execution timeout, including copies left by older workers.
            if [[ $mode == from-fill ]]; then
                [[ ! -L $work/fill && ( ! -e $work/fill || -d $work/fill ) ]] || exit 15
                for ((i=1;i<=n;i++)); do
                    d=$work/fill/$i
                    [[ ! -L $d && ( ! -e $d || -d $d ) && ! -L $d/.done && ! -L $d/calib.root ]] || exit 15
                    [[ ! -e $d/.done || ( -f $d/.done && -f $d/calib.root ) ]] || exit 15
                done
            else
                [[ ! -L $work/CnSn.h16.root ]] || exit 15
            fi
            reuse=seed
        fi ;;
    fill|correlations)
        dest=$work/$stage
        script=batch/run_$stage.sh
        [[ ! -L $script && ! -L $dest ]] || exit 13
        if [[ -e $dest ]]; then
            [[ $recover == recover ]] || exit 13
            receipt=$dest/.ornith-job
            [[ -f $receipt && ! -L $receipt ]] || exit 77
            job=$(cat "$receipt")
            [[ $job =~ ^[0-9]+$ ]] || exit 77
            product=$receipt
            reuse=job
        fi
        grep -Fxq "project='$root'" "$script" || exit 12
        if [[ $stage == correlations ]]; then files+=("$work/CnSn.h16.root"); fi ;;
    calibrate|merge)
        src=fill file=calib.root
        if [[ $stage == merge ]]; then src=correlations file=correlations.root; fi
        dest=$work/CnSn.h16.root
        if [[ $stage == merge ]]; then dest=$work/$run.root; fi
        [[ ! -L $dest && ! -L $work/$src ]] || exit 13
        if [[ -e $dest ]]; then
            [[ $recover == recover ]] || exit 13
            product=$dest
            reuse=root
        fi
        for ((i=1;i<=n;i++)); do
            # Only automation supplies task IDs with confirmed terminal failures.
            [[ ,${14:-}, == *",$i,"* ]] && continue
            dir=$work/$src/$i
            [[ ! -L $dir && -f $dir/.done ]] || exit 15
            files+=("$dir/$file")
        done
        (( ${#files[@]} > 0 )) || exit 15 ;;
    resend)
        files+=("$work/report.$run.pdf") ;;
    report)
        published=$work/report.$run.pdf
        [[ ! -L $published && ! -L $work/report ]] || exit 13
        if [[ -e $published ]]; then
            [[ $recover == recover ]] || exit 13
            product=$published
            reuse=pdf
        else
            [[ ! -e $work/report ]] || exit 13
        fi
        files+=("$work/$run.root") ;;
esac
# Bash before 4.4 treats an empty array expansion as unbound under set -u.
# Fill and seed have no previous stage files to validate or fingerprint.
if [[ $stage != seed && $stage != fill ]]; then
    for f in "${files[@]}"; do [[ -f $f && ! -L $f && -s $f ]] || exit 15; done
fi
inputs_hash=$(
    { echo "$base"; if [[ $stage != seed && $stage != fill ]]; then
        printf '%s\0' "${files[@]}" | xargs -0 stat -c '%n %i %s %y %z'
    fi; } | sha256sum | cut -d' ' -f1
)
snapshot=$inputs_hash
if [[ -n $reuse ]]; then
    if [[ $reuse != seed ]]; then
        [[ -f $product && ! -L $product && -s $product ]] || exit 15
        snapshot=$({ echo "$inputs_hash"; stat -c '%n %i %s %y %z' "$product"; } | sha256sum | cut -d' ' -f1)
    fi
fi
if [[ -z $expected ]]; then echo "$n $snapshot $revision${reuse:+ $reuse $inputs_hash}"; exit; fi
[[ $snapshot == "$expected" ]] || exit 14
if [[ $reuse == job ]]; then echo "$job"; exit; fi
if [[ $reuse == pdf ]]; then head -c 20971521 "$published"; exit; fi
if [[ $stage == resend ]]; then
    head -c 20971521 "$work/report.$run.pdf"
    exit
fi
if [[ -n $setup ]]; then
    # Site environment scripts often set generic variables such as root and
    # script. Keep Slurm arguments and validated paths outside their scope.
    load_flo_setup() {
        local root run stage lists model efficiency expected exclude work dest script
        local base n mode prior calibration files published reuse product
        source "$setup" >&2
    }
    trap 'exit 18' EXIT
    shopt -u nullglob
    set +u
    load_flo_setup
    set -eu -o pipefail
    cd "$root"
    trap - EXIT
fi
export FLO_LIST_DIR="$lists" FLO_CALIB_FILE="$work/CnSn.h16.root" FLO_EFFICIENCY_FILE="$efficiency"
export LD_LIBRARY_PATH="$root/build:$root/build/_deps/qntools-build/src/base:$root/build/_deps/qntools-build/src/correction:${LD_LIBRARY_PATH:-}"
if [[ $reuse == root ]]; then
    # A published name alone is insufficient after an interrupted merge.
    rootls "$dest" >/dev/null 2>&1 || exit 78
    echo "$dest"
    exit
fi
opts=(--parsable)
if [[ -n $exclude ]]; then opts+=("--exclude=$exclude"); fi
case $stage in
    seed)
        mkdir -p output
        if [[ $reuse != seed ]]; then
            mkdir "$work"
            echo "$base" > "$work/.flo"
        fi
        # Publish only complete copies. A legacy cp could leave an unmarked
        # prefix at the final path. Preserve that prefix as a numbered backup.
        seed_copy() {
            local src=$1 dst=$2 marker=${3:-} size
            if [[ -e $dst ]]; then
                [[ -f $dst && ! -L $dst ]] || exit 15
                if cmp -s "$src" "$dst"; then return; fi
                [[ -n $marker && ! -e $marker ]] || exit 79
                size=$(stat -c %s "$dst")
                (( size < $(stat -c %s "$src") )) && cmp -s -n "$size" "$src" "$dst" || exit 79
            fi
            tmp=$(mktemp "$dst.tmp.XXXXXXXX")
            trap 'rm -f -- "$tmp"' EXIT
            cp --reflink=auto -- "$src" "$tmp" || exit 80
            mv -T --backup=numbered -- "$tmp" "$dst" || exit 80
            trap - EXIT
        }
        if [[ $mode == from-fill ]]; then
            mkdir -p "$work/fill"
            for ((i=1;i<=n;i++)); do
                d=$work/fill/$i
                mkdir -p "$d"
                seed_copy "$prior/fill/$i/calib.root" "$d/calib.root" "$d/.done"
                if [[ ! -e $d/.done ]]; then touch "$d/.done"; fi
            done
        else
            seed_copy "$calibration" "$work/CnSn.h16.root"
        fi ;;
    fill|correlations)
        command -v sbatch >/dev/null || exit 19
        mkdir -p output batch/log || exit 20
        if [[ $stage == fill ]]; then
            mkdir "$work" && echo "$base" > "$work/.flo" || exit 20
        fi
        mkdir "$dest" || exit 20
        # Retain generated SBATCH headers and mark only successful tasks.
        copy=$(mktemp "$dest/.script.XXXXXXXX") || exit 20
        cat "$script" > "$copy" || exit 20
        printf '\ntouch -- "$out/.done"\n' >> "$copy" || exit 20
        log=$(mktemp "$dest/ornith-submit.XXXXXXXX") || exit 20
        if job=$(sbatch "${opts[@]}" --array=1-"$n" "$copy" "$run/$stage" 2>"$log"); then
            if [[ -n ${10:-} ]]; then
                [[ $job =~ ^[0-9]+(;[A-Za-z0-9_.-]+)?$ ]] || exit 77
                printf '%s\n' "${job%%;*}" > "$dest/.job.tmp"
                mv -T "$dest/.job.tmp" "$dest/.ornith-job"
            fi
            printf '%s\n' "$job"
        else
            rc=$?
            printf '%s %s\n' "${log##*/}" "$rc"
            head -c 1048576 -- "$log"
            exit 21
        fi ;;
    calibrate|merge)
        tmp=$(mktemp -d "$work/.$stage.XXXXXXXX")
        trap 'rm -f -- "$tmp/result.root" "$tmp/list"; rmdir -- "$tmp"' EXIT
        printf '%s\n' "${files[@]}" > "$tmp/list"
        log=$(mktemp "$work/$stage.XXXXXXXX.log")
        hadd -j 32 "$tmp/result.root" "@$tmp/list" > "$log" 2>&1 || exit 17
        [[ -s $tmp/result.root ]] || exit 17
        ln -T "$tmp/result.root" "$dest"
        echo "$dest" ;;
    report)
        ./process "$work/$run.root" "$model" "$work/report" > "$work/process.log" 2>&1 || exit 16
        pdf=$work/report/report.pdf
        [[ -f $pdf && ! -L $pdf ]] || exit 16
        ln -T "$pdf" "$published"
        head -c 20971521 "$published" ;;
esac
"""


def submission_failure(raw, work, stage):
    header, _, output = raw.partition(b"\n")
    match = re.fullmatch(rb"(ornith-submit\.[A-Za-z0-9]{8}) ([0-9]{1,3})", header)
    if not match:
        return f"Could not confirm sbatch. Check /jobs and {work}/{stage}/ornith-submit.* before retrying."
    filename, code = (field.decode() for field in match.groups())
    text = clean_log(output).strip()
    lines = [f"sbatch failed (exit {code}). Check /jobs before retrying.",
             f"Submission log · {work}/{stage}/{filename}"]
    if text:
        error = next((line for line in text.splitlines() if "error" in line.lower()), text.splitlines()[0])
        lines.insert(1, error[:500])
        for pattern, hint in (
            ("invalid job array|array size", "Check the number of input lists against Slurm's maximum array size."),
            ("partition", "Check the Slurm partition and your access to it."),
            ("invalid account|qos|submit limit", "Check Slurm account, QoS and submission limits."),
            ("node name|node list|hostlist", "Check the NCX exclusions in the preview."),
            ("permission denied|disk quota|no space", "Check write permissions, free space and quota."),
            ("unable to contact|socket timed out", "Check the Slurm controller connection from the login node."),
        ):
            if re.search(pattern, text, re.I):
                lines.insert(2, hint)
                break
        lines.append(queue_log(filename, text, "Submission log"))
    return "\n".join(lines)


def check_flo_project(result):
    if result.returncode == 11:
        raw = result.stdout
        changes = clean_log(raw.encode() if isinstance(raw, str) else raw).strip()
        detail = changes[:500] + ("…" if len(changes) > 500 else "")
        raise PreflightError(f"Tracked changes detected. Review git status before retrying.\n{detail}")
    errors = {
        22: "Cannot enter the configured project directory. Check path and permissions.",
        23: "Project path differs from its physical path. Check for symlinks.",
        24: "The output directory is a symlink.",
        25: "The run directory is a symlink.",
        26: "git status failed. Cannot verify tracked changes.",
        27: "Cannot resolve Git HEAD.",
    }
    if result.returncode in errors:
        raise PreflightError(errors[result.returncode])


def flo_handle(ssh, args, plan=None, chain=None, *, inspect_only=False):
    stages = {
        "fill": "sbatch run_fill.sh → fill",
        "calibrate": "SSH hadd -j 32 fill/*/calib.root → CnSn.h16.root",
        "correlations": "sbatch run_correlations.sh with CnSn.h16.root → correlations",
        "merge": "SSH hadd -j 32 correlations/*/correlations.root → {run}.root",
        "resend": "Send existing report.{run}.pdf to Telegram",
        "report": "SSH ./process {run}.root MODEL report → Telegram report.{run}.pdf",
    }
    if chain:
        stages["seed"] = "Reuse previous calibration or fill files"
    if (len(args) != 3 or args[2] not in stages
            or not all(re.fullmatch(NAME, w) for w in args[:2])):
        raise PreflightError("Use /flo PROJECT RUN " + "|".join(stages))
    name, run, stage = args
    if run == "CnSn.h16":
        raise PreflightError("Choose another run name to avoid the calibration filename.")
    merging = stage in ("calibrate", "merge")
    host, root, *config = flo_config(ssh, name, stage)
    paths, setup, exclude = config[:3], config[3], config[4]
    if chain:
        approved = chain["config"]
        if [host, root, *paths, setup] != approved[:-1] or (
                stage in ("fill", "correlations") and exclude != approved[-1]):
            raise PreflightError("Project configuration or NCX exclusions changed.")
    spec = [host, root, *paths, setup, exclude, stages[stage]]
    if plan and plan["spec"] != spec:
        raise PreflightError("Configuration or exclusions changed. Preview again.")
    command = ["bash", "-c", FLO, "ornith", root, run, stage, *paths, setup,
               plan["snapshot"] if plan else "", exclude]
    if chain:
        source_stage = {"calibrate": "fill", "merge": "correlations"}.get(stage)
        skipped = chain.get("skipped", {}).get(source_stage, [])
        command.extend([chain["target"], chain["inputs"], chain["mode"], chain["source"],
                        ",".join(map(str, skipped)), "recover" if chain.get("recover") else ""])
    timeout = 60
    if stage == "seed":
        # Hundreds of remote files may need copying or byte-for-byte validation.
        timeout = 1800 if plan else 300
    elif plan and merging:
        timeout = 1800
    elif plan and stage == "report":
        timeout = 360
    try:
        result = subprocess.run([*ssh, shlex.join(command)], capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        if chain and isinstance(exc, (subprocess.TimeoutExpired, TimeoutError)):
            if plan:
                chain["recover"] = True
            phase = "execution" if plan else "input check"
            raise SSHInterrupted(f"SSH timeout during {phase} ({timeout}s limit)") from exc
        raise PreflightError("SSH error. Check /jobs and the run directory before retrying.")
    work = f"{root}/output/{run}"
    if result.returncode:
        check_flo_project(result)
        if chain and result.returncode in (75, 255):
            if plan:
                chain["recover"] = True
            raise SSHInterrupted("Remote stage still locked" if result.returncode == 75 else "SSH connection lost")
        if result.returncode == 21 and plan and stage in ("fill", "correlations"):
            raise PreflightError(submission_failure(result.stdout, work, stage))
        check = f"{work}/process.log" if stage == "report" else work
        phase = "execution" if plan else "input check"
        if not plan and result.returncode == 1:
            diagnostic = clean_log(result.stderr)
            error = next((line for line in diagnostic.splitlines()
                          if re.match(r"^(?:bash|ornith|stat|sha256sum|git|xargs|grep|fatal):", line)), "")
            raise PreflightError(f"{stage} input check failed before execution. "
                                 + (error[:420] or "Check site tools and input file permissions."))
        raise PreflightError({
            76: "Install flock on the cluster for safe automation retries.",
            77: "Submission uncertain. Missing or invalid saved job ID. Check Slurm before retrying.",
            78: "Cannot validate the existing ROOT file with rootls. Check ROOT setup and the file.",
            79: "Existing seed file differs from its source. Check copied files before resuming.",
            80: "Seed copy failed. Check storage quota and permissions before resuming.",
            12: "Check generated scripts, build, lists, model, geometry and efficiency.",
            13: "Output already exists. Refusing to overwrite.",
            14: "Run inputs or build changed. Check the run and preview again.",
            17: f"Merge failed. Check {work}/{stage}.*.log.",
            15: "Incomplete stage. Check job logs and all task outputs.",
            16: f"Report generation failed. Check {work}/process.log.",
            18: f"Environment setup failed before {stage}. Check {setup} in non-interactive Bash.",
            19: "sbatch is missing from PATH after setup. No jobs submitted.",
            20: f"Could not prepare {work}/{stage} or batch/log. Check permissions and quota. No jobs submitted.",
            255: (f"SSH connection lost during {stage} {phase}. Check /flo {name} {run} status "
                  f"and {work}/{stage}.*.log before retrying." if merging else
                  "SSH connection lost. Check /jobs and the output directory before retrying."),
        }.get(result.returncode, f"{stage} {phase} failed (exit {result.returncode}). Check /jobs and {check}."))
    token = secrets.token_hex(16)
    if plan and stage in ("report", "resend"):
        return queue_pdf(token, f"report.{run}.pdf", result.stdout, work + "/process.log", (name, run))
    value = result.stdout.decode(errors="replace").strip()
    if plan and stage == "seed":
        return "Prepared run", None
    if plan and merging:
        filename = "CnSn.h16.root" if stage == "calibrate" else f"{run}.root"
        if value != f"{work}/{filename}":
            raise PreflightError(f"Merge unconfirmed. Check {work} before retrying.")
        return f"Merge complete. Saved {value}", None
    if plan:
        if not re.fullmatch(r"[0-9]+(?:;[A-Za-z0-9_.-]+)?", value):
            raise PreflightError("Submission unconfirmed. Check /jobs.")
        if chain:
            return value.split(";")[0], None
        return f"Submitted {stage} job {value}. Track with /monitor {value.split(';')[0]}", None
    if not re.fullmatch(r"[1-9]\d* [a-f0-9]{64} [a-f0-9]{40,64}(?: (?:job|seed|root|pdf) [a-f0-9]{64})?", value):
        raise PreflightError("Unexpected flo_env preview.")
    n, snapshot, head, *reuse = value.split()
    if chain:
        if inspect_only:
            return snapshot, reuse[0] if reuse else ""
        inputs_hash = reuse[1] if reuse else snapshot
        if (chain.get("resume_snapshot", snapshot) != snapshot
                or chain.get("retry_inputs", inputs_hash) != inputs_hash):
            raise PreflightError("Stage inputs changed since preview. Check the run before resuming.")
        chain["retry_inputs"] = inputs_hash
        # A previously absent product may appear if SSH drops after publication.
        if not reuse:
            chain.pop("resume_snapshot", None)
        return flo_handle(ssh, args, {"snapshot": snapshot, "spec": spec}, chain)
    notice = SUBMIT_LOG_NOTICE + "\n" if stage in ("fill", "correlations") else ""
    preview = (f"{host} · {work}\nHEAD {head}\n{stages[stage].format(run=run)}\n{notice}"
               f"Tasks 1–{n} · lists {paths[0]}\nModel {paths[1]}\nEfficiency {paths[2]}\n"
               f"Setup {setup or 'none'} · exclude {exclude or 'none'}\n"
               f"Snapshot {snapshot}\nApprove trusted code within 10 minutes?")
    if len(preview) > 3800:
        raise PreflightError("Preview too long.")
    pending(token, {"flo": args, "spec": spec, "snapshot": snapshot})
    return preview, token


def flo_config(ssh, name, stage):
    host = ssh[-1]
    profile = settings(profiles(), name, host, "")
    root = profile["directory"]
    paths = [profile.get("lists"), profile.get("model"),
             profile.get("efficiency", root + "/calib/efficiency/efficiency_pT_y.2026.12.14.root")]
    setup = profile.get("setup", os.getenv("REPORT_SETUP", ""))
    inputs = dict(zip(("lists", "model", "efficiency"), paths))
    if setup != "":
        inputs["setup"] = setup
    invalid = [key for key, p in inputs.items() if not isinstance(p, str)
               or not re.fullmatch("/" + PATH, p) or {".", ".."} & set(p.split("/"))]
    if invalid:
        raise PreflightError(
            f"Missing or invalid for {name}: {', '.join(invalid)}. "
            f"On the worker PC edit ~/.config/ornith/projects.json under \"{name}\". "
            "Use absolute cluster paths without spaces. lists is the input list directory, "
            "model is the truth ROOT file. Optional efficiency is a ROOT file and setup "
            f"is a Bash script. Check /project {name} and retry. No restart needed.")
    exclude = ""
    if (stage in ("fill", "correlations") and host == os.getenv("NCX_HOST", "ncx")
            and os.getenv("NCX_AUTO_EXCLUDE", "false").lower() == "true"):
        exclude = exclusions([], unhealthy(ssh))
    return [host, root, *paths, setup, exclude]


def chain_db():
    con = report_database()
    con.execute("""CREATE TABLE IF NOT EXISTS chains(
        project TEXT, run TEXT, body TEXT, state TEXT, detail TEXT,
        PRIMARY KEY(project,run))""")
    con.execute("""CREATE UNIQUE INDEX IF NOT EXISTS one_active_chain
        ON chains((1)) WHERE state IN ('ready','running','waiting')""")
    con.execute("CREATE TABLE IF NOT EXISTS chain_notices(token TEXT PRIMARY KEY, text TEXT)")
    con.execute("CREATE TABLE IF NOT EXISTS flo_focus(id INTEGER PRIMARY KEY, project TEXT, run TEXT)")
    return con


def delivery_detail(detail, status):
    if not status:
        return detail
    return detail.replace(" queued for Telegram", "") + " · " + status


def focused_run():
    """Prefer the only active chain. Keep its identity after completion and restarts."""
    if not DB.is_file():
        return None
    with closing(chain_db()) as con:
        row = con.execute("""SELECT c.project,c.run,c.state,c.detail,c.body,d.status FROM chains c
            LEFT JOIN flo_delivery d USING(project,run)
            LEFT JOIN flo_focus f USING(project,run)
            ORDER BY c.state IN ('waiting','running','ready') DESC, f.id IS NOT NULL DESC, c.rowid DESC
            LIMIT 1""").fetchone()
        return row


CALIBRATION_CHECK = r"""
work=$1/output/$2
[[ -d $work && -r $work && -x $work && ! -L $work && ! -L $1/output ]] || exit 1
dest=$work/CnSn.h16.root
if [[ -L $dest ]]; then echo unsafe
elif [[ -f $dest && -s $dest ]]; then echo present
elif [[ -e $dest ]]; then echo invalid
elif compgen -G "$work/.calibrate.*" >/dev/null; then echo temporary
else echo absent
fi
"""


def calibration_status(ssh, name, run, body, state, detail):
    """Check publication after a lost SSH session without replaying hadd."""
    if state != "failed" or not detail.startswith(("calibrate ·", "Interrupted during calibrate")):
        return ""
    work = f"output/{run}"
    hint = f"\nCalibration runs over SSH outside Slurm. Check {work}/calibrate.*.log."
    try:
        data = json.loads(body)
        root = settings(profiles(), name, ssh[-1], "")["directory"]
        if (not re.fullmatch(NAME, run) or data.get("config", [])[:2] != [ssh[-1], root]):
            return hint + " Cannot confirm the original host and directory."
        cmd = shlex.join(["bash", "-c", CALIBRATION_CHECK, "ornith", root, run])
        check = subprocess.run([*ssh, cmd], capture_output=True, text=True, timeout=15)
        outcome = check.stdout.strip() if not check.returncode else ""
    except (PreflightError, OSError, subprocess.TimeoutExpired, ValueError, TypeError, AttributeError):
        outcome = ""
    if outcome == "present":
        return hint + " CnSn.h16.root is nonempty. Verify it before correlations. Do not repeat calibration."
    if outcome == "temporary":
        return hint + " CnSn.h16.root is absent. Temporary files remain. Check for a running hadd before retrying."
    if outcome == "absent":
        if data.get("skipped", {}).get("fill"):
            return hint + " CnSn.h16.root is absent. Review excluded fill tasks before any manual merge."
        return (hint + " CnSn.h16.root is absent. After confirming hadd has stopped, preview "
                f"/flo {name} {run} calibrate")
    if outcome in ("invalid", "unsafe"):
        return hint + " Unexpected or empty CnSn.h16.root. Inspect it before continuing."
    return hint + " Could not verify CnSn.h16.root. Check the run directory before retrying."


def chain_status(ssh, name, run):
    with closing(chain_db()) as con:
        row = con.execute("""SELECT state,detail,status,body FROM chains
            LEFT JOIN flo_delivery USING(project,run) WHERE project=? AND run=?""", (name, run)).fetchone()
    if not row:
        return "No automation recorded."
    state, detail, delivery, body = row
    return (f"{name}/{run} · {state} · {delivery_detail(detail, delivery)}"
            + calibration_status(ssh, name, run, body, state, detail))


def remerge_preview(ssh):
    """Use saved FLO focus only to propose a new, explicitly named run."""
    usage = "Send /flo PROJECT NEW_RUN auto from-fill SOURCE_RUN to choose the source and destination."
    row = focused_run()
    if not row or row[2] != "failed":
        raise PreflightError("No failed FLO run in focus. " + usage)
    name, source, _, _, body, _ = row
    data = json.loads(body)
    if (data.get("chain", [])[:2] != [name, source] or not data.get("steps")
            or data["steps"][0] not in ("calibrate", "correlations", "merge", "report")
            or data.get("mode") not in ("full", "from-fill") or data.get("skipped", {}).get("fill")):
        raise PreflightError(f"Cannot confirm a complete fill stage for {name}/{source}. " + usage)
    run = source + "-remerge"
    if not re.fullmatch(NAME, run):
        raise PreflightError("Choose a shorter destination. " + usage)
    try:
        preview, token = chain_request(ssh, [name, run, "auto", "from-fill", source])
    except PreflightError as exc:
        raise PreflightError(f"{name}/{source} → {run} · {exc} {usage}") from exc
    return (f"Rebuild calibration from {name}/{source} in a new run, {run}. "
            "Keep the original outputs and skip fill submission.\n" + preview), token


def resume_chain(ssh, name, run, approved=None):
    """Resume only the exact failed checkpoint reviewed by the owner."""
    if not all(re.fullmatch(NAME, part) for part in (name, run)):
        raise PreflightError("Use /flo PROJECT RUN resume")
    with closing(chain_db()) as con:
        row = con.execute("SELECT body,detail FROM chains WHERE project=? AND run=? AND state='failed'",
                          (name, run)).fetchone()
        if not row:
            raise PreflightError("No failed automation for this project and run. Check status.")
        if con.execute("SELECT 1 FROM chains WHERE state IN ('ready','running','waiting')").fetchone():
            raise PreflightError("Another automation is active.")
    body, detail = row
    data = json.loads(body)
    steps = data.get("steps")
    if not steps or data.get("chain", [])[:2] != [name, run]:
        raise PreflightError("No matching saved stages. Check the run manually.")
    step = steps[0]
    config = flo_config(ssh, name, "fill" if step in ("pull", "build") else step)
    if (config[:-1] != data["config"][:-1]
            or step in ("pull", "build", "fill", "correlations") and config != data["config"]):
        raise PreflightError("Project configuration changed. Check the failed run.")
    data.pop("ssh_retries", None)
    data.pop("resume_snapshot", None)
    data.pop("retry_inputs", None)
    data["recover"] = True
    preview = {"resume": [name, run], "body": body, "detail": detail}
    operation = f"Retry {step} after rechecking the approved inputs."
    if step not in ("pull", "build"):
        snapshot, reuse = flo_handle(ssh, [name, run, step], chain=data, inspect_only=True)
        preview["snapshot"] = data["resume_snapshot"] = snapshot
        if reuse:
            operation = {
                "root": "Validate the published ROOT file with rootls and reuse it. Do not repeat hadd.",
                "job": "Reconnect to the saved Slurm job. Do not submit another array.",
                "pdf": "Validate and queue the published PDF. Do not repeat processing.",
                "seed": "Verify existing copies and finish interrupted copies from the approved source.",
            }[reuse]
    if approved is None:
        token = secrets.token_hex(16)
        pending(token, preview)
        return (f"Resume {name}/{run} on {ssh[-1]}?\nRemaining · {' → '.join(steps)}\n"
                f"{operation}\nApproved revision · {data['target']}\n"
                "Approve these remaining stages within 10 minutes?"), token
    if approved != preview:
        raise PreflightError("Run or inputs changed. Preview resume again.")
    with closing(chain_db()) as con, con:
        try:
            changed = con.execute("""UPDATE chains SET state='ready',body=?,detail=?
                WHERE project=? AND run=? AND state='failed' AND body=? AND detail=?""",
                (json.dumps(data), f"Resuming {step}", name, run, body, detail))
        except sqlite3.IntegrityError as exc:
            raise PreflightError("Another automation is active.") from exc
        if not changed.rowcount:
            raise PreflightError("Run changed. Preview resume again.")
        con.execute("INSERT OR REPLACE INTO flo_focus VALUES(1,?,?)", (name, run))
    return f"Resuming {name}/{run} at {step}. Check /flo {name} {run} status", None


def chain_request(ssh, args, approved=None):
    usage = "Use /flo PROJECT NEW_RUN auto [from|from-fill|only SOURCE_RUN] or /flo PROJECT RUN status"
    if len(args) not in (3, 5) or not all(re.fullmatch(NAME, a) for a in args):
        raise PreflightError(usage)
    name, run, action = args[:3]
    if args[2:] == ["status"]:
        return chain_status(ssh, name, run), None
    with closing(chain_db()) as con:
        if args[2:] == ["stop"]:
            changed = con.execute("""UPDATE chains SET state='stopped'
                WHERE project=? AND run=? AND state IN ('ready','waiting')""",
                (name, run)).rowcount
            if changed:
                return "Stopped future stages. Submitted Slurm jobs will continue.", None
            return "No queued or waiting run. Check status and retry after the current action.", None
        active = con.execute("SELECT project,run FROM chains WHERE state IN ('ready','running','waiting')").fetchone()
        if active:
            raise PreflightError(f"Automation active. Use /flo {active[0]} {active[1]} status")
    mode, source = args[3:] if len(args) == 5 else ("full", "")
    if (action != "auto" or run == "CnSn.h16" or run == source
            or (source and mode not in ("from", "only", "from-fill"))):
        raise PreflightError(usage)
    config = flo_config(ssh, name, "fill")
    host, root, lists, model, efficiency, setup, exclude = config
    profile = settings(profiles(), name, host, "")
    profile["setup"] = setup
    pull = query(ssh, profile, "pull", "")
    build = query(ssh, profile, "build", "")
    if not pull or not build or not re.fullmatch(r"[A-Za-z0-9_./-]+ [0-9a-f]{40,64} [0-9a-f]{40,64}", pull):
        raise PreflightError("Check Git branch and origin access.")
    branch, head, target = pull.split()
    if not re.fullmatch(re.escape(f"{branch} {head} ") + "[0-9a-f]{64}", build):
        raise PreflightError("Check CMake configuration and Git revision.")
    cmd = ["bash", "-c", FLO_INPUTS, "ornith", root, run, "inspect", lists,
           model, efficiency, setup, "", "", "", "", mode, source]
    try:
        result = subprocess.run([*ssh, shlex.join(cmd)], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        raise PreflightError("SSH inspection failed.")
    check_flo_project(result)
    if result.returncode or not re.fullmatch(r"[1-9]\d* [a-f0-9]{64}", result.stdout.strip()):
        raise PreflightError("Check lists, model, efficiency, source files and unused output name.")
    count, inputs = result.stdout.split()
    steps = ["pull", "build", "seed" if source else "fill"]
    if mode in ("full", "from-fill"):
        steps.append("calibrate")
    steps.extend(["correlations", "merge"])
    if mode != "only":
        steps.append("report")
    data = dict(chain=args, config=config, profile=profile, pull=pull, build=build,
                target=target, inputs=inputs, count=int(count), mode=mode, source=source, steps=steps)
    if approved:
        if approved != data:
            raise PreflightError("Automation inputs changed. Preview again.")
        with closing(chain_db()) as con:
            try:
                con.execute("""INSERT INTO chains(project,run,body,state,detail)
                    VALUES(?,?,?,'ready','pull')
                    ON CONFLICT(project,run) DO UPDATE SET
                        body=excluded.body,state='ready',detail='pull'
                    WHERE chains.state='failed'""",
                    (name, run, json.dumps(data)))
                if not con.total_changes:
                    raise PreflightError("Choose a new run name.")
                con.execute("INSERT OR REPLACE INTO flo_focus VALUES(1,?,?)", (name, run))
            except sqlite3.IntegrityError:
                raise PreflightError("Another automation is active.")
        return f"Queued {name}/{run}. Check /flo {name} {run} status", None
    descriptions = {
        "pull": f"Fast-forward origin/{branch} · {head} → {target}",
        "build": f"cmake --build build -- -j4\n{BUILD_LOG_NOTICE}\n{SUBMIT_LOG_NOTICE}",
        "seed": f"Copy output/{source}/" + ("fill tasks" if mode == "from-fill" else "CnSn.h16.root"),
        "fill": f"sbatch fill 1–{count}",
        "calibrate": "SSH hadd -j 32 → CnSn.h16.root",
        "correlations": f"sbatch correlations 1–{count} with CnSn.h16.root",
        "merge": f"SSH hadd -j 32 → {run}.root",
        "report": f"./process → Telegram report.{run}.pdf",
    }
    preview = (f"{host} · {root}/output/{run}\n" + "\n".join(descriptions[k] for k in steps)
               + f"\nLists {lists}\nModel {model}\nEfficiency {efficiency}\nSetup {setup or 'none'}"
               + f"\nExclude {exclude or 'none'}\nSkip up to two failed tasks per array if at least one succeeds.\nApprove all listed actions within 10 minutes?"
               + "\nThis includes code generated by the new revision.")
    if len(preview) > 3800:
        raise PreflightError("Automation preview too long.")
    token = secrets.token_hex(16)
    pending(token, data)
    return preview, token


def array_records(ssh, job):
    cmd = ["sacct", "-X", "--array", "-nP", "-j", job, "-o", "JobID%64,State%40,ExitCode"]
    result = subprocess.run([*ssh, shlex.join(cmd)], capture_output=True, text=True, timeout=30)
    if result.returncode and result.returncode != 255:
        # Some Slurm installations lack --array. Still require individual task IDs.
        cmd.remove("--array")
        result = subprocess.run([*ssh, shlex.join(cmd)], capture_output=True, text=True, timeout=30)
    return result


VERIFY_OUTPUTS = r"""
set -euo pipefail
root=$1 run=$2 stage=$3 job=$4 n=$5
queue=$(squeue -h -r -u "$(id -un)" -t all -o '%F') || exit 11
while read -r id; do
    [[ -z $id || $id =~ ^[0-9]+$ ]] || exit 11
    if [[ $id == "$job" ]]; then echo active; exit; fi
done <<< "$queue"
cd -P -- "$root"
work=output/$run/$stage
[[ $PWD == "$root" && ! -L output && ! -L output/$run && ! -L $work ]] || exit 12
case $stage in
    fill) file=calib.root ;;
    correlations) file=correlations.root ;;
    *) exit 12 ;;
esac
for ((i=1;i<=n;i++)); do
    d=$work/$i
    if [[ -L $d || ! -f $d/.done || -L $d/.done || ! -f $d/$file || -L $d/$file || ! -s $d/$file ]]; then
        echo "missing $i"; exit
    fi
done
echo verified
"""


def verify_outputs(ssh, data):
    command = ["bash", "-c", VERIFY_OUTPUTS, "ornith", data["config"][1], data["chain"][1],
               data["steps"][0], data["job"], str(data["count"])]
    result = subprocess.run([*ssh, shlex.join(command)], capture_output=True, text=True, timeout=60)
    if result.returncode:
        return "queue or output check unavailable"
    return result.stdout.strip()


def array_failures(ssh, job, count, data=None):
    """Fallback only for absent accounting, never ignore reported failed tasks."""
    result = array_records(ssh, job)
    if result.returncode and data is None:
        return None
    failures = {}
    seen = set()
    for line in result.stdout.splitlines():
        fields = line.strip().split("|")
        if len(fields) < 3:
            continue
        task, state, code = (field.strip() for field in fields[:3])
        match = re.fullmatch(job + r"_([1-9]\d*)", task)
        if not match:
            continue
        index = int(match[1])
        if index in seen or not 1 <= index <= count:
            return None
        seen.add(index)
        state = state.partition(" ")[0].rstrip("+")
        if data is not None and state in ("RUNNING", "PENDING", "COMPLETING", "CONFIGURING", "SUSPENDED"):
            data["wait_reason"] = "array still active"
        if state == "COMPLETED" and code == "0:0":
            continue
        if state not in {"FAILED", "CANCELLED", "TIMEOUT", "NODE_FAIL", "OUT_OF_MEMORY",
                         "PREEMPTED", "BOOT_FAIL", "DEADLINE", "REVOKED", "COMPLETED", "SPECIAL_EXIT"}:
            return None
        if state == "COMPLETED" and not re.fullmatch(r"\d+:\d+", code):
            return None
        failures[index] = state
    if result.returncode or len(seen) != count:
        if data is not None and not failures:
            check = verify_outputs(ssh, data)
            if check == "verified":
                data.setdefault("verified_outputs", []).append(data["steps"][0])
                return []
            if check == "active":
                data["wait_reason"] = "array still active"
            elif re.fullmatch(r"missing [0-9]+", check):
                data["wait_reason"] = f"accounting incomplete, missing marker or output for task {check.split()[1]}"
            else:
                data["wait_reason"] = "accounting incomplete, unable to verify queue and outputs"
        return None
    if len(failures) == count or len(failures) > 2:
        sample = ", ".join(f"{i} {state}" for i, state in list(failures.items())[:3])
        raise PreflightError(f"Job {job} stopped automation. {len(failures)}/{count} tasks failed ({sample}).")
    return sorted(failures)


def advance_chain(ssh, data, waiting):
    name, run = data["chain"][:2]
    step = data["steps"][0]
    if ssh[-1] != data["config"][0] or settings(profiles(), name, ssh[-1], "")["directory"] != data["config"][1]:
        raise PreflightError("Cluster or project path changed.")
    if waiting:
        job = data["job"]
        try:
            data.pop("wait_reason", None)
            failed = array_failures(ssh, job, data["count"], data)
        except (OSError, subprocess.TimeoutExpired):
            failed = None
        if failed is None:
            reason = data.get("wait_reason", "waiting for successful accounting")
            return "waiting", f"{step} job {job} · {reason}"
        if failed:
            data.setdefault("skipped", {})[step] = failed
    elif step in ("pull", "build"):
        profile = data["profile"]
        mode = "recover" if data.get("recover") else "execute"
        if flo_config(ssh, name, "fill") != data["config"]:
            raise PreflightError("Project settings or exclusions changed.")
        if step == "pull":
            if query(ssh, profile, "pull", "", data["pull"], automation=mode) != data["target"]:
                raise PreflightError("Git update failed or target changed.")
        else:
            branch, _, digest = data["build"].split()
            result = query(ssh, profile, "build", "", f"{branch} {data['target']} {digest}", automation=mode)
            if not result or not result.startswith("Build succeeded"):
                raise PreflightError(result or "Build unconfirmed. Check build/ornith-build.*")
            data["build_log"] = result.rsplit("/", 1)[-1]
    else:
        result, _ = flo_handle(ssh, [name, run, step], chain=data)
        if step in ("fill", "correlations"):
            data["job"] = result
            return "waiting", f"{step} job {result}"
    data["steps"].pop(0)
    if data["steps"]:
        return "ready", data["steps"][0]
    return "complete", f"{run}.root ready" if step == "merge" else f"report.{run}.pdf queued for Telegram"


def save_chain(con, name, run, data, state, detail):
    if state == "failed":
        detail += f"\nReview recovery with /flo {name} {run} resume"
    if state == "failed" and data.get("build_log"):
        detail += f"\nBuild succeeded. Log · /buildlog {name} {data['build_log']}"
    if data.get("verified_outputs"):
        detail += " · Verified queue and task outputs for " + ", ".join(data["verified_outputs"])
    skipped = data.get("skipped", {})
    if skipped:
        detail += " · Partial results. Excluded " + ", ".join(
            f"{stage} tasks {ids}" for stage, ids in skipped.items())
    con.execute("BEGIN IMMEDIATE")
    con.execute("UPDATE chains SET body=?,state=?,detail=? WHERE project=? AND run=? AND state != 'stopped'",
                (json.dumps(data), state, detail, name, run))
    if con.execute("SELECT changes()").fetchone()[0] and (
            state in ("failed", "waiting", "complete") or (state == "ready" and (skipped or data.get("ssh_retries")))):
        con.execute("INSERT INTO chain_notices VALUES(?,?)",
                    (secrets.token_hex(16), f"{name}/{run} · {state} · {detail}"[:3900]))
    con.commit()


def chain_tick(ssh):
    with closing(chain_db()) as con:
        row = con.execute("SELECT project,run,body,state FROM chains WHERE state IN ('ready','waiting','running')").fetchone()
        if not row:
            return 5
        name, run, body, state = row
        con.execute("INSERT OR REPLACE INTO flo_focus VALUES(1,?,?)", (name, run))
        data = json.loads(body)
        # Never replay a write if the worker died before recording the outcome.
        if state == "running":
            save_chain(con, name, run, data, "failed", f"Interrupted during {data['steps'][0]}. Inspect /jobs and outputs.")
            return 5
        if state == "ready":
            claimed = con.execute("""UPDATE chains SET state='running'
                WHERE project=? AND run=? AND state='ready'""", (name, run))
            if not claimed.rowcount:
                return 1
        try:
            next_state, detail = advance_chain(ssh, data, state == "waiting")
            for key in ("ssh_retries", "recover", "resume_snapshot", "retry_inputs"):
                data.pop(key, None)
        except (SSHInterrupted, subprocess.TimeoutExpired, TimeoutError) as exc:
            step = data["steps"][0]
            if step in ("pull", "build"):
                data["recover"] = True
            attempt = data.get("ssh_retries", 0)
            reason = str(exc) if isinstance(exc, SSHInterrupted) else "SSH timeout"
            if attempt < len(SSH_BACKOFF):
                delay = SSH_BACKOFF[attempt]
                data["ssh_retries"] = attempt + 1
                save_chain(con, name, run, data, "ready",
                           f"{step} · {reason}. Retry {attempt+1}/{len(SSH_BACKOFF)} in {delay}s.")
                return delay
            next_state, detail = "failed", f"{step} · {reason}. SSH retries exhausted."
        except Exception as exc:
            message = str(exc) if isinstance(exc, PreflightError) else type(exc).__name__
            next_state, detail = "failed", f"{data['steps'][0]} · {message}"
        if state == next_state == "waiting":
            # Record progress without sending a notification every poll.
            reason = data.get("wait_reason", "")
            stalled = reason != "array still active"
            data["wait_checks"] = data.get("wait_checks", 0) + 1 if stalled else 0
            if data["wait_checks"] == 5:
                save_chain(con, name, run, data, state, detail + " · Check /job " + data["job"])
            else:
                con.execute("UPDATE chains SET body=?,detail=? WHERE project=? AND run=? AND state='waiting'",
                            (json.dumps(data), detail, name, run))
            return 60
        data.pop("wait_checks", None)
        save_chain(con, name, run, data, next_state, detail)
        return 60 if next_state == "waiting" else 1


def chain_loop(ssh):
    while True:
        try:
            delay = chain_tick(ssh)
        except Exception as exc:
            print("Automation error", type(exc).__name__, flush=True)
            delay = 30
        time.sleep(delay)


def chain_notify(relay):
    with closing(chain_db()) as con:
        row = con.execute("SELECT token,text FROM chain_notices ORDER BY rowid LIMIT 1").fetchone()
        if row and relay("/notify", {"token": row[0], "text": row[1]}).get("accepted"):
            con.execute("DELETE FROM chain_notices WHERE token=?", (row[0],))


def array_progress(body, host, auth, ssh_args):
    """Count distinct task records. Missing accounting rows are never assumed successful."""
    try:
        data = json.loads(body)
        job, total = str(data["job"]), int(data["count"])
        if (not host or auth not in ("key", "password") or data["config"][0] != host
                or not re.fullmatch(r"[0-9]{1,18}", job) or total < 1):
            return ""
        result = array_records([*ssh_args(), host], job)
        if result.returncode:
            return "Slurm accounting unavailable."
        states = {}
        for line in result.stdout.splitlines():
            fields = line.split("|")
            match = re.fullmatch(job + r"_([0-9]+)", fields[0].strip())
            if not match or len(fields) < 3 or not 1 <= int(match[1]) <= total:
                continue
            state = fields[1].strip().partition(" ")[0].rstrip("+")
            if state == "COMPLETED" and fields[2].strip() != "0:0":
                state = "FAILED"
            states[int(match[1])] = state
        totals = Counter(states.values())
        done = totals.pop("COMPLETED", 0)
        counts = [f"{done}/{total} succeeded"]
        for state in sorted(totals):
            counts.append(f"{totals[state]} {state.lower()}")
        if total > len(states):
            counts.append(f"{total-len(states)} not yet reported")
        return "Slurm · " + " · ".join(counts)
    except (ValueError, KeyError, IndexError, TypeError, OSError, subprocess.TimeoutExpired):
        return "Slurm accounting unavailable."


def austin_context():
    """Only include bounded run metadata, never SSH config, scripts or log contents."""
    try:
        row = focused_run()
        if not row:
            return {}
        project, run, state, detail, body, delivery = row
        data = json.loads(body)
        steps = data.get("steps", [])
        context = dict(project=project, run=run, state=state, remaining_stages=steps,
                       report=delivery or ("not requested" if data.get("mode") == "only" else "unconfirmed"))
        if data.get("job"):
            context.update(last_array=data["job"], tasks=data.get("count"))
        if state == "waiting":
            context["waiting_for"] = data.get("wait_reason", "Slurm accounting")
        if data.get("skipped"):
            context["skipped"] = data["skipped"]
        return context
    except (OSError, sqlite3.Error, ValueError, TypeError, AttributeError):
        return {}


def flo_status(text, reference, host, auth, ssh_args):
    """Resolve an explicit target uniquely. Only an unqualified read may use focus."""
    row = focused_run()
    if not row:
        return "No automation recorded on this worker. For a standalone job use /jobs ID."
    request = text if isinstance(text, routing.FloRead) else routing.flo_reference(routing.phrase(text))
    if request.ambiguous:
        return "Which project and run? Use /flo PROJECT RUN status."
    targets = request.targets
    if request.candidates:
        # A bare name must occur in the owner's message and identify a saved
        # run. Unrecognized prose or multiple matches cannot select focus.
        words = tuple(dict.fromkeys(request.candidates))
        if len(words) > 64:
            return "Which project and run? Use /flo PROJECT RUN status."
        with closing(chain_db()) as con:
            placeholders = ",".join("?" for _ in words)
            matches = con.execute(f"SELECT DISTINCT lower(run) FROM chains WHERE lower(run) IN ({placeholders}) LIMIT 2",
                                  words).fetchall()
        if len(matches) != 1:
            return "Which project and run? Use /flo PROJECT RUN status."
        targets = (matches[0][0],)
    if targets:
        if len(targets) > 2:
            return "Which project and run? Use /flo PROJECT RUN status."
        with closing(chain_db()) as con:
            matches = con.execute("""SELECT project,run,state,detail,body,status FROM chains
                LEFT JOIN flo_delivery USING(project,run)
                WHERE lower(run)=? AND (? IS NULL OR lower(project)=?) LIMIT 2""",
                (targets[-1], targets[0] if len(targets) == 2 else None, targets[0])).fetchall()
        if not matches:
            return f"No recorded FLO run matching {'/'.join(targets)}. Check /flo PROJECT RUN status."
        if len(matches) > 1:
            return "More than one FLO run matches. Specify /flo PROJECT RUN status."
        row = matches[0]
    if reference is not None:
        reference["flo"] = row[:2]
    project, run, state, detail, body, delivery = row
    lines = [f"{project}/{run} · {state} · {delivery_detail(detail, delivery)}"]
    if state == "failed" and host and auth in ("key", "password"):
        lines[0] += calibration_status([*ssh_args(), host], project, run, body, state, detail)
    if state == "waiting":
        lines.append(array_progress(body, host, auth, ssh_args))
    steps = json.loads(body).get("steps", [])
    if steps and state in ("ready", "waiting", "running"):
        lines.append("Remaining · " + " → ".join(steps))
    if delivery:
        lines.append(f"Request another copy with /flo {project} {run} resend")
    return "\n".join(filter(None, lines))[:3400]


def execute_action(prompt, reference, host, auth, ssh_args):
    if auth not in {"key", "password"}:
        return "Check CLUSTER_AUTH.", None
    reply, token = handle(prompt, host, [*ssh_args(), host])
    words = prompt.split()
    if (len(words) == 4 and words[0] == "/flo" and words[-1] == "status"
            and reply.startswith(f"{words[1]}/{words[2]} ·")):
        reference["flo"] = words[1:3]
    return reply, token
