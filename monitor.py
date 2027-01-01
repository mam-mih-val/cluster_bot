"""Local request diagnostics and durable Slurm watches."""

import json
import os
import re
import secrets
import shlex
import sqlite3
import subprocess
import time
from collections import deque
from contextlib import closing, contextmanager
from contextvars import ContextVar
import threading
from http.client import HTTPException
from pathlib import Path

import production

DB = Path.home() / ".local/share/ornith/monitors.db"
INTERVAL = max(60, int(os.getenv("MONITOR_SECONDS", "300")))
ID = r"[0-9]{1,18}(?:_[0-9]{1,10})?"
COMMANDS = {"/monitor", "/monitors", "/unmonitor"}
TERMINAL = {
    "COMPLETED",
    "CANCELLED",
    "FAILED",
    "TIMEOUT",
    "NODE_FAIL",
    "OUT_OF_MEMORY",
    "BOOT_FAIL",
    "DEADLINE",
    "REVOKED",
}


def database():
    DB.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    con = sqlite3.connect(DB, isolation_level=None)
    con.execute("""CREATE TABLE IF NOT EXISTS watches(
        host TEXT, target TEXT, token TEXT UNIQUE, ids TEXT, remaining INTEGER,
        misses INTEGER DEFAULT 0, notice TEXT, checked INTEGER, PRIMARY KEY(host,target))""")
    with con:
        con.execute("BEGIN IMMEDIATE")
        columns = {r[1] for r in con.execute("PRAGMA table_info(watches)")}
        for column in ("merge_request", "approval"):
            if column not in columns:
                con.execute(f"ALTER TABLE watches ADD COLUMN {column} TEXT")
    return con


def snapshot(ssh):
    # Require a successful, complete response even when the queue is empty.
    cmd = """set -e
user=$(id -un)
echo ORNITH_QUEUE
squeue -h -r -u "$user" -t all -o '%i|%T'
echo ORNITH_END"""
    result = subprocess.run(
        [*ssh, shlex.join(["bash", "-c", cmd])],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    match = re.search(
        r"^ORNITH_QUEUE\n(.*?)^ORNITH_END$", result.stdout, re.MULTILINE | re.DOTALL
    )
    if not match:
        raise ValueError("Incomplete queue")
    rows = {}
    for line in match[1].splitlines():
        job, state = line.strip().split("|")
        if not re.fullmatch(ID, job) or not re.fullmatch(r"[A-Z_]+", state):
            raise ValueError("Unexpected queue format")
        rows[job] = state
    return rows


def command(prompt, ssh):
    words = prompt.split()
    host = ssh[-1]
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,100}", host):
        return "Configure CLUSTER_HOST first."
    target = words[1] if len(words) > 1 else "all"
    request = None
    if words[0] == "/monitor" and len(words) == 5 and re.fullmatch(ID, target):
        request = production.merge_request(words[2:], host)
        words = words[:2]
    if len(words) > 2 or (target != "all" and not re.fullmatch(ID, target)):
        return "Use /monitor, /monitor JOB_ID [PROJECT OUTPUT FILE.root] or /unmonitor JOB_ID."
    with closing(database()) as con:
        if words[0] == "/monitors":
            rows = con.execute(
                "SELECT target,remaining,checked,notice FROM watches WHERE host=?",
                (host,),
            )
            return (
                "\n".join(
                    f"{host} · {key} · {left} active · last check {int(time.time() - checked)}s ago"
                    + (" · alert queued" if notice else "")
                    for key, left, checked, notice in rows
                )
                or "No active monitors."
            )[:3900]
        if words[0] == "/unmonitor":
            if len(words) != 2:
                return "Use /unmonitor JOB_ID or /unmonitor all to stop all watches."
            count = con.execute(
                "DELETE FROM watches WHERE host=? AND (target=? OR ?='all')",
                (host, target, target),
            ).rowcount
            return f"Stopped {count} monitor(s). Jobs unchanged."
        if con.execute(
            "SELECT 1 FROM watches WHERE host=? AND target=?", (host, target)
        ).fetchone():
            return "Already monitoring. See /monitors."
        try:
            rows = snapshot(ssh)
        except (OSError, ValueError, subprocess.SubprocessError):
            return "Could not read the full queue. Check SSH and squeue. No monitor started."
        ids = [
            i
            for i, state in rows.items()
            if state not in TERMINAL
            and (target == "all" or target == i or i.startswith(target + "_"))
        ]
        if not ids:
            return "No matching active jobs. No monitor started."
        con.execute(
            "INSERT INTO watches(host,target,token,ids,remaining,checked,merge_request) VALUES(?,?,?,?,?,?,?)",
            (
                host,
                target,
                secrets.token_hex(16),
                json.dumps(ids),
                len(ids),
                int(time.time()),
                json.dumps(request) if request else None,
            ),
        )
        message = f"Monitoring {len(ids)} active job(s) on {host} · {target}. Checking every {INTERVAL}s."
        if request:
            message += " Will offer /merge " + " ".join(request["args"]) + " if inputs pass checks."
        return message


def tick(ssh, relay):
    with closing(database()) as con:
        watches = con.execute(
            "SELECT target,token,ids,misses,merge_request FROM watches WHERE host=? AND notice IS NULL",
            (ssh[-1],),
        ).fetchall()
        if watches:
            try:
                rows = snapshot(ssh)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                print("Monitor query failed", type(exc).__name__, flush=True)
            else:
                for target, token, raw, misses, request in watches:
                    ids = json.loads(raw)
                    active = sum(i in rows and rows[i] not in TERMINAL for i in ids)
                    misses = 0 if active else misses + 1
                    notice = approval = None
                    if misses >= 2:
                        notice = f"{ssh[-1]} · {target} · All {len(ids)} watched jobs have left the active queue. Success is unverified. Slurm’s gone quiet. Let’s check the bloody receipts with /failed and /history."
                        if request:
                            spec = json.loads(request)
                            try:
                                text, approval = production.merge(ssh, spec, watched=ids)
                                notice += "\n" + text
                            except production.PreflightError as exc:
                                notice += f"\nNo merge proposed. {exc}"
                            notice += "\nFresh preview: /merge " + " ".join(spec["args"])
                    con.execute(
                        "UPDATE watches SET remaining=?,misses=?,notice=?,checked=?,approval=? WHERE token=?",
                        (active, misses, notice, int(time.time()), approval, token),
                    )
        for token, text, approval in con.execute(
            "SELECT token,notice,approval FROM watches WHERE notice IS NOT NULL"
        ).fetchall():
            payload = {"token": token, "text": text}
            if approval:
                payload["approval"] = approval
            if relay("/notify", payload).get("accepted"):
                con.execute("DELETE FROM watches WHERE token=?", (token,))


def loop(ssh, relay):
    while True:
        try:
            tick(ssh, relay)
        except (sqlite3.Error, OSError, HTTPException, ValueError) as exc:
            print("Monitor retry", type(exc).__name__, flush=True)
        time.sleep(INTERVAL)


class RequestMetrics:
    """Bounded process-local diagnostics. Never retain prompts, replies or exceptions."""

    def __init__(self):
        self.active = ContextVar("request_metrics", default=None)
        self.lock = threading.Lock()
        self.started = time.monotonic()
        self.count = 0
        self.last = None
        self.inflight = {}
        self.errors = deque(maxlen=5)
        self.recent = deque(maxlen=50)

    def tool(self, name, start, outcome):
        # Only static capability names and timings. Never arguments or results.
        record = self.active.get()
        if record is not None:
            record.setdefault("checks", []).append((name, round((time.monotonic()-start)*1000), outcome))

    def review(self, verdict):
        record = self.active.get()
        if record is not None:
            record.setdefault("verdicts", []).append(verdict)

    def context_count(self, metric, amount=1):
        record = self.active.get()
        if record is not None and amount:
            counts = record.setdefault("context_counts", {})
            counts[metric] = counts.get(metric, 0) + amount

    def generation(self, stage, event, window):
        record = self.active.get()
        if record is not None:
            # Never copy arbitrary fields, text, or thinking from the model.
            counts = [event.get(k, 0) for k in ("prompt_eval_count", "eval_count")]
            if all(type(n) is int for n in counts):
                record.setdefault("generations", []).append((stage, *counts, window))
                # Ollama reports nanoseconds. Keep durations paired with their own counts.
                times = [event.get(k, 0) for k in ("load_duration", "prompt_eval_duration", "eval_duration")]
                if any(times) and all(type(n) is int and n >= 0 for n in times + counts):
                    record.setdefault("inference_ns", []).append((stage, *counts, *times))

    def issue(self, code):
        record = self.active.get()
        if record is not None and not record["issue"]:
            record["issue"] = code

    @contextmanager
    def trace(self, role, job_id, queue_seconds=0):
        start = time.monotonic()
        record = dict(agent=role, id=job_id, queue_s=int(queue_seconds), model_ms=0, calls=0, specialist_ms=0, issue="")
        token = self.active.set(record)
        with self.lock:
            self.inflight[id(record)] = (job_id, start, None, start)
        try:
            yield
        except Exception:
            self.issue("handler_exception")
            raise
        finally:
            self.active.reset(token)
            record.update(ms=round((time.monotonic()-start)*1000), time=int(time.time()))
            with self.lock:
                self.inflight.pop(id(record), None)
                self.count += 1
                self.last = record
                self.recent.append(record)
                if record["issue"]:
                    self.errors.append(record)
            print("Request", " ".join(f"{k}={v}" for k, v in record.items() if v != ""), flush=True)

    @contextmanager
    def parallel_branch(self):
        """Keep concurrent inference stages distinct and merge safe counters on completion."""
        parent = self.active.get()
        if parent is None:
            yield
            return
        child = dict(calls=0, model_ms=0, specialist_ms=0, issue="")
        token = self.active.set(child)
        with self.lock:
            self.inflight[id(child)] = self.inflight[id(parent)]
        try:
            yield
        finally:
            self.active.reset(token)
            with self.lock:
                self.inflight.pop(id(child))
                for key in ("calls", "model_ms", "specialist_ms"):
                    parent[key] += child[key]
                for key in ("checks", "stages", "generations", "verdicts", "inference_ns"):
                    if key in child:
                        parent.setdefault(key, []).extend(child[key])
                for key, count in child.get("context_counts", {}).items():
                    self.context_count(key, count)
                if child["issue"]:
                    self.issue(child["issue"])

    @contextmanager
    def specialist(self):
        start = time.monotonic()
        try:
            yield
        finally:
            record = self.active.get()
            if record is not None:
                record["specialist_ms"] += round((time.monotonic()-start)*1000)

    @contextmanager
    def inference(self, stage=None):
        start = time.monotonic()
        record = self.active.get()
        if record is not None:
            with self.lock:
                prior = self.inflight[id(record)]
                self.inflight[id(record)] = (*prior[:2], stage or "model", start)
        try:
            yield
        finally:
            if record is not None:
                with self.lock:
                    self.inflight[id(record)] = prior
                record["calls"] += 1
                elapsed = round((time.monotonic()-start)*1000)
                record["model_ms"] += elapsed
                if stage:
                    record.setdefault("stages", []).append((stage, elapsed))

    def snapshot(self):
        with self.lock:
            n = len(self.recent)
            averages = {key: round(sum(r[key] for r in self.recent)/n, 1)
                        for key in ("queue_s", "ms", "model_ms", "calls", "specialist_ms")} if n else {}
            now = time.monotonic()
            active = [dict(id=uid, elapsed_s=int(now-start), stage=stage, stage_s=int(now-since))
                      for uid, start, stage, since in self.inflight.values()]
            return dict(samples=n, averages=averages, uptime=int(now-self.started), count=self.count,
                        last=self.last, active=active,
                        errors=list(reversed(self.errors)))


diagnostics = RequestMetrics()
