"""Opt-in local specialist services. The VPS retains the durable job queue."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import fcntl
import http.client
from http.server import BaseHTTPRequestHandler
import json
import math
import os
from pathlib import Path
import signal
import socket
import socketserver
import sqlite3
import tempfile
import threading
import time

from monitor import diagnostics
import activity
import delegation
import personal
import supervisor
import production
import reasoning
import teamwork
import routing
import secretary
import worker

ROOT = Path.home() / ".local/share/ornith"
RUN = Path(os.getenv("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")) / "ornith"
JANE = {"tasks", "reminders", "mail_seen", "mail_threads", "mail_retry"}
LORRY = {"entries", "imports", "import_entries", "account_key", "account_numbers", "ledger_cleanup",
         "ledger_resets", "budgets", "spending_plans", "needs", "merchant_rules", "provider_cache", "entry_sources",
         "transfer_pairs", "finance_chat", "statement_layouts", "plan_receipts"}


def migrate(root):
    """Run offline. Publish both verified files by a single directory rename."""
    root.mkdir(parents=True, mode=0o700, exist_ok=True)
    target = root / "agents"
    if target.exists():
        if not all((target / name).is_file() for name in ("jane.db", "lorry.db", "ready")):
            raise RuntimeError("Incomplete agent databases. Stop and inspect agents/ before continuing.")
        return
    source = root / "personal.db"
    with tempfile.TemporaryDirectory(dir=root) as scratch:
        staged = Path(scratch) / "agents"
        staged.mkdir(mode=0o700)
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro" if source.exists() else ":memory:",
                                     uri=True)) as src:
            src.execute("BEGIN")
            tables = {t for t, in src.execute("SELECT name FROM sqlite_master WHERE type='table'")
                      if not t.startswith("sqlite_")}
            unknown = tables - JANE - LORRY
            if unknown:
                names = ", ".join(ascii(name) for name in sorted(unknown))
                raise RuntimeError(f"Unrecognized personal database tables: {names}. Original preserved.")
            for role, keep in (("jane", JANE), ("lorry", LORRY)):
                path = staged / (role + ".db")
                with closing(sqlite3.connect(path)) as db:
                    src.backup(db)
                    db.execute("PRAGMA journal_mode=DELETE")
                    for table in tables - keep:
                        db.execute(f'DROP TABLE "{table}"')
                    db.commit()
                    db.execute("VACUUM")
                    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                        raise RuntimeError("Database integrity check failed")
                    for table in tables & keep:
                        query = f'SELECT count(*) FROM "{table}"'
                        if src.execute(query).fetchone() != db.execute(query).fetchone():
                            raise RuntimeError("Migration row count mismatch")
                path.chmod(0o600)
        (staged / "ready").touch(mode=0o600)
        staged.rename(target)


class LocalConnection(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(self.timeout)
        self.sock.connect(str(RUN / (self.host + ".sock")))


def request(role, payload=None, *, detailed=False):
    if role not in routing.ROLES:
        raise ValueError("Unknown specialist")
    timeout = 1 if payload is None else 30 if "briefing" in payload else 900
    if payload and "consultation" in payload:
        timeout = min(timeout, reasoning.seconds_left())
    with closing(LocalConnection(role.lower(), timeout=timeout)) as conn:
        if payload is None:
            conn.request("GET", "/diagnostics" if detailed else "/health")
        else:
            conn.request("POST", "/v1/job", json.dumps(payload).encode(), {"Content-Type": "application/json"})
        response = conn.getresponse()
        if response.status != 200:
            raise RuntimeError("Agent rejected request")
        return json.load(response)


def brief(role):
    if role == "Austin":
        return worker.cluster_read("n_jobs")
    with closing(personal.database()) as con:
        if role == "Jane":
            return secretary.tasks(con)
        return personal.accountant(con, ["/forecast"], lambda: {})


def briefing():
    def section(role):
        try:
            result = request(role, {"briefing": True})["text"]
        except (OSError, ValueError, RuntimeError, http.client.HTTPException):
            result = "Unavailable"
        return f"{role} · {result[:1200]}"

    with ThreadPoolExecutor(max_workers=3) as pool:
        return "\n\n".join(pool.map(section, routing.ROLES))


def storage_status(role):
    """Check the live file without initializing a missing DB or acquiring a write lock."""
    path = production.DB if role == "Austin" else personal.DB
    if not path.is_file():
        return "missing"
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=.15)) as db:
            table = {"Jane": "tasks", "Lorry": "entries", "Austin": "report_outbox"}[role]
            db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone()
    except sqlite3.Error:
        return "unreadable or busy"
    return "readable"


def detail(role, errors_only):
    try:
        if role in ("Ornith", "Luv"):
            state = diagnostics.snapshot()
            state["busy"] = bool(state["active"])
        else:
            state = request(role, detailed=True)
        if errors_only:
            lines = [role]
            for item in state["errors"]:
                stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(item["time"]))
                lines.append(f"{stamp} UTC · #{item['id']} · {item['issue']}")
            return "\n".join(lines) if len(lines) > 1 else role + " · No recorded request issues since startup."
        status_text = "busy" if state.get("busy") else "ready"
        lines = [f"{role} · {status_text} · uptime {state['uptime']}s · {state['count']} requests"]
        if role not in ("Ornith", "Luv"):
            lines.append("Database · " + state["storage"])
        for item in state.get("active", []):
            line = f"Current #{item['id']} · elapsed {item['elapsed_s']}s"
            if item["stage"]:
                line += f" · {item['stage']} {item['stage_s']}s"
            lines.append(line)
        last = state["last"]
        if last:
            lines.append(f"Last #{last['id']} · queue {last['queue_s']}s · elapsed {last['ms']}ms"
                         f" · model {last['model_ms']}ms")
            counts = last.get("context_counts", {})
            rejected = [f"{stage} ×{counts['rejected_' + stage]}" for stage in
                        ("json", "choice", "arguments", "checks", "scope", "response", "read")
                        if counts.get("rejected_" + stage)]
            if rejected:
                lines.append("Rejected decisions · " + " · ".join(rejected))
            for key, count in counts.items():
                if key.startswith("argument_error "):
                    lines.append(f"Argument check · {key.removeprefix('argument_error ')} ×{count}")
                if key.startswith("scope_error "):
                    lines.append(f"Plan check · {key.removeprefix('scope_error ')} ×{count}")
            if counts.get("reduced_output_budgets"):
                lines.append(f"Output limits reduced to fit evidence · {counts['reduced_output_budgets']}")
            if counts.get("assistant_reports"):
                lines.append(f"Assistant reports · {counts['assistant_reports']}")
            if counts.get("assistant_reads"):
                lines.append(f"Assistant follow-up reads · {counts['assistant_reads']}")
            if counts.get("live_refreshes"):
                lines.append(f"Live refreshes · {counts['live_refreshes']}")
            rulings = [f"{name} ×{counts['final_' + name]}" for name in
                       ("approve", "revise", "investigate", "insufficient") if counts.get("final_" + name)]
            if rulings:
                lines.append("Final review · " + " · ".join(rulings))
            if counts.get("table_approve"):
                lines.append(f"Exact tables verified by Python · {counts['table_approve']}")
            if last.get("verdicts"):
                lines.append("Reviews · " + " → ".join(last["verdicts"]))
            if last.get("stages"):
                lines.append("Calls · " + " · ".join(f"{stage} {ms}ms" for stage, ms in last["stages"]))
            for stage, prompt, generated, window in last.get("generations", []):
                lines.append(f"{stage} · prompt {prompt}/{window} · generated {generated}")
            timings = last.get("inference_ns", [])
            if timings:
                load, prompt, decode = (sum(t[i] for t in timings) / 1e6 for i in (3, 4, 5))
                speed = sum(t[2] for t in timings if t[5]) * 1000 / decode if decode else 0
                lines.append(f"Ollama · load {load:.0f}ms · prompt {prompt:.0f}ms · generate {decode:.0f}ms"
                             + (f" · {speed:.1f} tokens/s" if decode else ""))
        if avg := state.get("averages"):
            lines.append(f"Mean of {state['samples']} · queue {avg['queue_s']}s · elapsed {avg['ms']}ms"
                         f" · model {avg['model_ms']}ms in {avg['calls']} calls"
                         + (f" · specialist wait {avg['specialist_ms']}ms" if role in ("Ornith", "Luv") else ""))
        if state["errors"]:
            lines.append("Latest issue · " + state["errors"][0]["issue"])
        return "\n".join(lines)
    except (OSError, KeyError, ValueError, RuntimeError, http.client.HTTPException):
        return f"{role} · unavailable"


def report(command, role):
    roles = [role] if role else ["Luv", *routing.ROLES]
    with ThreadPoolExecutor(max_workers=len(roles)) as pool:
        return "\n\n".join(pool.map(lambda name: detail(name, command == "/errors"), roles))


def request_review(data, think):
    """Send just the final evidence packet. Keep the caller's deadline and call budget."""
    try:
        timeout = min(worker.AGENT_TURN_SECONDS, reasoning.seconds_left())
        payload = {"data": data, "think": think, "deadline": time.monotonic() + timeout}
        with closing(LocalConnection("luv", timeout=timeout)) as conn:
            conn.request("POST", "/v1/review", json.dumps(payload, ensure_ascii=False).encode())
            response = conn.getresponse()
            if response.status == 200:
                result = json.load(response)
                if result.get("limit"):
                    raise worker.ThinkingLimit
                return result["decision"]
    except (OSError, http.client.HTTPException, KeyError, ValueError):
        pass
    diagnostics.issue("review_unavailable")
    return ""  # A missing coordinator cannot authorize publication of the draft.


# Only the coordinator holds this registry. A specialist must return its
# report while the corresponding dispatch is active, under the same lease.
delegated = {}


def request_publication(result):
    with closing(LocalConnection("luv", timeout=20)) as conn:
        conn.request("POST", "/v1/result", json.dumps(result).encode())
        response = conn.getresponse()
        if response.status == 200:
            return json.load(response)
        if response.status == 403:
            return {"accepted": False}
        raise RuntimeError("Coordinator delivery failed")


class LocalHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def respond(self, data):
        body = json.dumps(data).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class CoordinatorHandler(LocalHandler):
    """Only Luv serves this socket. Callers cannot supply prompts, schemas or tools."""
    def do_POST(self):
        try:
            limit = {"/v1/review": 1048576, "/v1/result": 65536}.get(self.path, 0)
            if not 0 < int(self.headers["Content-Length"]) <= limit:
                return self.send_error(400)
            packet = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path == "/v1/result":
                active = delegated.get(packet["id"])
                if (not active or active["lease"] != packet["lease"]
                        or active.get("read_only") and packet.get("approval")
                        or set(packet) - {"id", "lease", "reply", "rateable", "approval", "follow", "charge_id"}
                        or not isinstance(packet["reply"], str) or not 0 < len(packet["reply"]) <= 4000):
                    return self.send_error(403)
                try:
                    return self.respond(worker.publish_result(packet))
                except (OSError, ValueError, http.client.HTTPException):
                    return self.send_error(502)
            data, end, think = packet["data"], packet["deadline"], packet["think"]
            role, required = data["specialist"], data["required"]
            if (role not in routing.ROLES or type(think) is not bool or type(end) not in (int, float)
                    or not time.monotonic() < end < math.inf or not isinstance(required, list)
                    or not all(isinstance(ref, str) and ref in data["sources"] for ref in required)
                    or not isinstance(data["draft"], str)):
                return self.send_error(400)
        except (TypeError, ValueError, KeyError):
            return self.send_error(400)
        token = reasoning.deadline.set(min(end, time.monotonic() + worker.AGENT_TURN_SECONDS))
        try:
            system = delegation.review_prompt(data) + " " + supervisor.ROLE_RULES.get(role, "")
            raw = worker.personal_model(system, data, delegation.audit_schema(required), think=think, stage="final")
            result = {"decision": raw}
        except worker.ThinkingLimit:
            result = {"limit": True}
        except reasoning.BudgetExpired:
            return self.send_error(408)
        finally:
            reasoning.deadline.reset(token)
        self.respond(result)


class Handler(LocalHandler):
    @contextmanager
    def trace(self, uid, queue=0):
        def record(role, stage, area):
            self.server.activity = (uid, stage, area)

        with diagnostics.trace(self.server.role, uid, queue), activity.capture(record):
            try:
                yield
            finally:
                self.server.activity = None

    def do_GET(self):
        if self.path == "/diagnostics":
            return self.respond(dict(diagnostics.snapshot(), busy=self.server.lock.locked(),
                                     storage=storage_status(self.server.role)))
        if self.path != "/health":
            return self.send_error(404)
        self.respond({"agent": self.server.role, "busy": self.server.lock.locked(),
                      "activity": self.server.activity})

    def do_POST(self):
        try:
            size = int(self.headers["Content-Length"])
            if self.path != "/v1/job" or not 0 < size <= 262144:
                return self.send_error(400)
            payload = json.loads(self.rfile.read(size))
            if "consultation" in payload:
                text, uid = payload["consultation"], payload["id"]
                focus = payload.get("focus", "")
                scope = tuple(payload.get("scope", ()))
                end = payload.get("deadline", time.monotonic() + worker.AGENT_TURN_SECONDS)
                if (not isinstance(text, str) or type(uid) is not int
                        or set(payload) - {"consultation", "id", "focus", "scope", "deadline", "assignment"}
                        or type(end) not in (int, float) or not 0 < end < math.inf
                        or focus not in ("", *teamwork.PURPOSES[self.server.role])
                        or not worker.luv.valid_scope(scope) or self.server.role not in scope
                        or not teamwork.valid_assignment(self.server.role, scope, payload.get("assignment"))):
                    return self.send_error(400)
                if not self.server.lock.acquire(blocking=False):
                    return self.respond({"answer": "Busy. Try again shortly.", "verified": False})
                token = reasoning.deadline.set(min(end, time.monotonic() + worker.AGENT_TURN_SECONDS))
                try:
                    with self.trace(uid):
                        return self.respond(worker.consult(self.server.role, text, uid, focus=focus, scope=scope,
                                                           assignment=payload.get("assignment")))
                except reasoning.BudgetExpired:
                    return self.send_error(408)
                finally:
                    reasoning.deadline.reset(token)
                    self.server.lock.release()
            if payload == {"briefing": True}:
                if not self.server.lock.acquire(blocking=False):
                    return self.respond({"text": "Busy"})
                try:
                    return self.respond({"text": brief(self.server.role)})
                finally:
                    self.server.lock.release()
            job, original = payload["job"], payload["original"]
            if (job["voice"] != self.server.role or job["prompt"] != original or type(job["id"]) is not int
                    or not all(isinstance(x, str) for x in (original, job["lease"], job["prompt"]))):
                return self.send_error(400)
        except (TypeError, ValueError, KeyError):
            return self.send_error(400)
        with self.server.lock, self.trace(job["id"], job.get("queue_seconds", 0)):
            ref = worker.process(job, original_prompt=original)
        if ref is not None:
            # The specialist already persisted the accepted checkpoint locally.
            ref.pop("investigation", None)
        self.respond({"reference": ref})


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    def __init__(self, role):
        self.role = role
        self.activity = None
        self.lock = threading.Lock()
        path = RUN / (role.lower() + ".sock")
        path.unlink(missing_ok=True)
        super().__init__(str(path), CoordinatorHandler if role == "Luv" else Handler)
        path.chmod(0o600)


def serve(role):
    worker.REVIEWER = request_review
    worker.PUBLISHER = request_publication
    if role in ("Jane", "Lorry"):
        personal.DATABASE_ROLE = role
        personal.DB = ROOT / "agents" / (role.lower() + ".db")
        if not personal.DB.is_file():
            raise RuntimeError("Missing specialist database")
        with closing(personal.database()):
            pass
        threading.Thread(target=worker.backup_loop, daemon=True).start()
    if role == "Lorry":
        production.DB = ROOT / "agents" / "charts.db"
        threading.Thread(target=worker.deliver_reports, args=(True,), daemon=True).start()
    if role == "Jane":
        threading.Thread(target=secretary.loop, args=(worker.relay,), daemon=True).start()
    if role == "Austin":
        worker.start_cluster()
        threading.Thread(target=worker.deliver_reports, daemon=True).start()
    with Server(role) as server:
        def shutdown(*_):
            threading.Thread(target=server.shutdown, daemon=True).start()
        signal.signal(signal.SIGTERM, shutdown)
        server.serve_forever()


def status():
    lines = ["online"]
    for role in routing.ROLES:
        try:
            state = "busy" if request(role)["busy"] else "ready"
        except (OSError, ValueError, RuntimeError, http.client.HTTPException):
            state = "unavailable"
        lines.append(f"{role} · {state}")
    return "\n".join(lines)


def run(job, busy):
    def dispatch(prepared, original):
        role = prepared["voice"]
        busy[job["id"]] = role
        delegated[job["id"]] = prepared
        try:
            with diagnostics.specialist():
                return request(role, {"job": prepared, "original": original})["reference"]
        except (OSError, http.client.HTTPException, RuntimeError, ValueError) as exc:
            diagnostics.issue("specialist_unavailable")
            raise personal.InputError(f"{role} unavailable or interrupted. Check the result before retrying.") from exc
        finally:
            delegated.pop(job["id"], None)

    def read_specialist(role, text, uid, *, focus="", scope=(), assignment=None):
        with diagnostics.specialist():
            return request(role, {"consultation": text, "id": uid, "focus": focus, "scope": scope,
                                  "deadline": reasoning.deadline.get(), "assignment": assignment})

    prompt = job["prompt"]
    if query := routing.diagnostics_request(job["prompt"]):
        text = report(*query)
        worker.publish_result(dict(id=job["id"], lease=job["lease"], reply=text))
    elif prompt in ("/agents", "/briefing"):
        reply = status() if prompt == "/agents" else briefing()
        worker.publish_result(dict(id=job["id"], lease=job["lease"], reply=reply))
    else:
        with diagnostics.trace("Luv", job["id"], job.get("queue_seconds", 0)):
            worker.process(job, dispatch=dispatch, read_specialist=read_specialist,
                           health=report, remote_status=request)


def coordinate():
    # systemd Type=simple starts the interpreter before its socket is listening.
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and "unavailable" in status():
        time.sleep(.1)
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    workers, busy = {}, {}
    while not stop.is_set():
        for key in list(workers):
            if not workers[key][0].is_alive():
                del workers[key], busy[key]
        try:
            if not workers:
                job = worker.relay("/poll", {})
            elif len(workers) <= 3 and all(busy.values()):
                job = worker.relay("/poll-next", {"busy": list(busy.values()),
                                   "leases": {k: v[1] for k, v in workers.items()}})
            else:
                worker.relay("/heartbeat", {})
                job = None
            if job:
                key = job["id"]
                busy[key] = None
                thread = threading.Thread(target=run, args=(job, busy))
                workers[key] = thread, job["lease"]
                thread.start()
        except (OSError, ValueError, http.client.HTTPException) as exc:
            print("Coordinator retry", type(exc).__name__, flush=True)
            stop.wait(4)
        stop.wait(1)
    # Keep the review socket alive while existing requests finish on shutdown.
    for thread, _ in workers.values():
        thread.join()


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument("role", choices=["migrate", "Ornith", "Luv", *routing.ROLES])
    role = parser.parse_args().role
    if role == "Ornith":  # The previous split unit shares the coordinator lock.
        role = "Luv"
    RUN.mkdir(mode=0o700, parents=True, exist_ok=True)
    worker.INFERENCE_GATE = RUN / "foreground.lock"
    lock_name = "Ornith" if role == "Luv" else role
    with (RUN / (lock_name + ".lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if role == "migrate":
            migrate(ROOT)
        elif role == "Luv":
            with Server(role) as server:
                threading.Thread(target=server.serve_forever, daemon=True).start()
                try:
                    coordinate()
                finally:
                    server.shutdown()
        else:
            serve(role)
