"""One editable status per job. Only fixed labels can reach Telegram."""
from contextlib import contextmanager
from contextvars import ContextVar
from http.client import HTTPException
import threading

import delegation
import routing


FIRST_UPDATE = 3
INTERVAL = 2.5
current = ContextVar("activity", default=None)

# The same capability groups drive analyst assignments and visible status.
SOURCES = {
    "transactions": "the ledger", "budget": "the budget", "forecast": "the forecast",
    "reconciliation": "payment records", "anomalies": "recurring transactions",
    "correspondence": "email", "calendar": "the calendar", "deadlines": "the task list",
    "queue": "the cluster queue", "resources": "resource usage", "pipeline": "the production run",
    "project": "project records", "build diagnostics": "the build log",
}
STAGES = {
    "route": "Luv is reviewing your request.",
    "chat": "Luv is preparing your reply.",
    "delegate": "Luv is waiting for {role}’s report.",
    "work": "{role} is working on your request.",
    "access": "{role} is checking the requested scope.",
    "progress": "{role} is checking what remains.",
    "intent": "{role} is choosing how to answer.",
    "goal": "{role} is planning the checks.",
    "select": "{role} is deciding what to check next.",
    "bind": "{role} is preparing to check {source}.",
    "read": "{role} is checking {source}.",
    "assistant": "{role}’s assistant is reviewing the results from {source}.",
    "verify": "{role} is checking whether the findings cover your question.",
    "answer": "{role} is drafting an answer.",
    "revise": "{role} is revising the answer after review.",
    "final": "Luv is checking {role}’s answer against the evidence.",
    "recheck": "Luv asked {role} to double-check a finding.",
    "returned": "{role} has reported back.",
    "incomplete": "{role} couldn’t complete the check.",
    "team": "Luv is comparing the specialists’ findings.",
    "joint": "Luv is checking the combined answer.",
}


def mark(role, stage, tool=None):
    record = current.get()
    if record and role in ("Luv", *routing.ROLES) and stage in STAGES:
        area = delegation.desk(role, tool) if tool and role in routing.ROLES else ""
        if role == "Lorry" and tool in ("category", "category_summary", "spending_overview"):
            area = "transactions"  # These budget tools read posted spending.
        record(role, stage, area)


@contextmanager
def capture(record):
    token = current.set(record)
    try:
        yield
    finally:
        current.reset(token)


class Status:
    def __init__(self, uid, remote=None):
        self.uid = uid
        self.remote = remote
        self.phases = {}
        self.lock = threading.Lock()

    def record(self, role, stage, area):
        with self.lock:
            if role == "Luv":
                self.phases.clear()
            else:
                self.phases.pop("Luv", None)
            self.phases[role] = stage, area

    def text(self):
        with self.lock:
            phases = self.phases.copy()
        lines = []
        names = [name for name in routing.ROLES if name in phases]
        if names:
            team = " and ".join(filter(None, (", ".join(names[:-1]), names[-1])))
            lines.append(f"Luv asked {team} to investigate.")
        for role in names or phases:
            stage, area = phases[role]
            if self.remote and stage in ("delegate", "recheck"):
                # Consultations have no relay lease. Luv samples their local health sockets.
                try:
                    live = self.remote(role).get("activity")
                    if (isinstance(live, list) and len(live) == 3 and live[0] == self.uid
                            and isinstance(live[1], str) and live[1] in STAGES and isinstance(live[2], str)):
                        _, stage, area = live
                except (OSError, HTTPException, ValueError, RuntimeError, AttributeError):
                    pass
            source = SOURCES.get(area, "the requested records")
            if stage == "read" and area == "transactions":
                lines.append("Lorry is searching the ledger.")
            else:
                lines.append(STAGES[stage].format(role=role, source=source))
        return "\n".join(lines)

    def publish(self, stop, send, lease):
        previous = ""
        delay = FIRST_UPDATE
        while not stop.wait(delay):
            delay = INTERVAL
            text = self.text()
            if not text or text == previous or stop.is_set():
                continue
            try:
                result = send("/progress", dict(id=self.uid, lease=lease, reply=text, activity=True))
                if not result["accepted"]:
                    return
                previous = text
            except (OSError, HTTPException, ValueError, RuntimeError, KeyError, TypeError):
                # Status delivery never blocks the foreground request or spends its model budget.
                continue


@contextmanager
def reporting(job, relay, remote=None):
    status = Status(job["id"], remote)
    stop = threading.Event()
    thread = threading.Thread(target=status.publish, args=(stop, relay, job["lease"]), daemon=True)
    thread.start()
    try:
        with capture(status.record):
            yield
    finally:
        stop.set()
