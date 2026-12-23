"""Explicit owner commands only. Never register these as model tools."""

import json
import re
import secrets
import shlex
import sqlite3
import subprocess
import tempfile
import time
from contextlib import closing
from pathlib import Path

CONFIG = Path.home() / ".config/ornith/projects.json"
DB = Path.home() / ".local/share/ornith/approvals.db"
NAME = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}"
PATH = r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*"
ACTIONS = {"/projects", "/gitstatus", "/pull", "/submit", "/approve", "/reject"}


class PreflightError(ValueError):
    """Safe diagnostic for the owner."""


def pending(token, plan=None):
    DB.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with closing(sqlite3.connect(DB)) as con, con:
        con.execute(
            "CREATE TABLE IF NOT EXISTS plans(token TEXT PRIMARY KEY,expires REAL,body TEXT)"
        )
        con.execute("DELETE FROM plans WHERE expires<=?", (time.time(),))
        if plan is not None:
            # Only the most recent proposal can be confirmed.
            con.execute("DELETE FROM plans")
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


# All remote commands are fixed. Data is passed as quoted positional arguments.
CHECK = r"""
set -euo pipefail
export GIT_TERMINAL_PROMPT=0 GIT_OPTIONAL_LOCKS=0
cd -- "$1"
[[ $(git rev-parse --show-toplevel) == "$PWD" ]] || exit 10
branch=$(git symbolic-ref --short HEAD)
head=$(git rev-parse HEAD)
if [[ $3 == submit ]]; then
    dirty=$(git status --porcelain --untracked-files=no)
else
    dirty=$(git status --porcelain)
fi
if [[ $3 == gitstatus ]]; then
    printf '%s %s %s\n' "$branch" "$head" "${dirty:+modified}"
    exit
fi
[[ -z $dirty ]] || exit 11
if [[ $3 == pull ]]; then
    target=$(git ls-remote --exit-code origin "refs/heads/$branch" | cut -f1)
    snapshot="$branch $head $target"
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
    git fetch --quiet origin "refs/heads/$branch"
    [[ $(git rev-parse FETCH_HEAD) == "$target" ]] || exit 15
    git merge --ff-only --quiet "$target" >&2
    git rev-parse HEAD
else
    mkdir -p -- "$out"
    mkdir -- "$out/.ornith-submitted" || exit 14
    sbatch --parsable "$copy" "$4"
fi
"""


def query(ssh, p, action, out, snapshot=""):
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
    ]
    try:
        run = subprocess.run(
            [*ssh, shlex.join(args)],
            capture_output=True,
            text=True,
            timeout=45,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if run.returncode:
        if snapshot:
            return None
        raise PreflightError(
            {
                11: "Working tree is dirty. Review it locally first.",
                12: "Check the script path, symlinks and tracked file contents.",
                13: "Check the output directory and symlinks.",
                14: "Existing task or submission marker. Choose another output name.",
            }.get(run.returncode, "Check SSH, repository, branch and origin access.")
        )
    return run.stdout.strip()


PROJECT_OPS = {"projects", "project", "scripts", "addproject", "removeproject"}
ACTIONS.update("/" + op for op in PROJECT_OPS)


def normalize(prompt):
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
cd -P -- "$1"
[[ $(git rev-parse --show-toplevel) == "$PWD" ]]
git rev-parse --verify HEAD
if [[ -d batch && ! -L batch ]]; then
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
    lines = result.stdout.splitlines()
    if result.returncode or not lines or not re.fullmatch("[0-9a-f]{40,64}", lines[0]):
        raise PreflightError(
            "Cannot verify a Git checkout root with a commit. Check the path and SSH."
        )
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
    words = normalize(prompt).split()
    action = words[0][1:]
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
        if "registration" in plan:
            return project_command(plan["registration"], host, ssh, plan)
        action, name, script, out = plan["request"]
    elif action in PROJECT_OPS:
        return project_command(words, host, ssh)
    else:
        if len(words) != (4 if action == "submit" else 2) or not all(
            re.fullmatch(NAME, w) for w in words[1:]
        ):
            return (
                "Use /gitstatus NAME, /pull NAME or /submit NAME FILE.sh OUTPUT. Use one simple output name.",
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
    if plan:
        if p != plan["profile"]:
            return "Profile changed. Request a new preview.", None
        result = query(ssh, p, action, out, plan["snapshot"])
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
    branch, head, target, *status = snapshot.split()
    text = f"{host} · {name} · {branch}\n{p['directory']}\nHEAD {head}\n"
    if action == "submit":
        text += (
            f"sbatch --parsable {p['script']} {out}\nScript ({status[1]}) {target}\noutput/{out} {status[0]}\n"
            + "\n".join(directives)
            + (
                "\nUntracked script. Review the generated file before approving."
                if status[1] == "untracked"
                else ""
            )
        )
    else:
        if head == target:
            return "Already up to date.", None
        text += f"Fast-forward from origin/{branch} to {target}"
    token = secrets.token_hex(16)
    pending(
        token,
        {"profile": p, "request": [action, name, script, out], "snapshot": snapshot},
    )
    return text + "\nApprove within 10 minutes?", token
