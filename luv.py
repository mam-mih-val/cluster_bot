"""Luv's read-only management tools and local, content-free performance history."""
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
import json
import sqlite3
import time

import conversation
import routing


ROLES = ("Luv", *routing.ROLES)
TOOLS = ("scores", "trace", "memory", "health")
INTRO = ("I coordinate Austin, Jane and Lorry. Ask me a question, or use /scores, /trace "
         "or /health luv to see how we're doing.")
PERSONA = ("You are Luv, the coordinator of Ornith. Be polite, concise and candid with the owner. "
           "Demand evidence from specialists and welcome honest uncertainty. ")
GUIDANCE = ("Use scores for performance and owner ratings, trace for the last investigation's "
            "checks and review decisions, memory for counts of saved memories, health for service "
            "diagnostics. Only use target for those four tools. Omit target for everyone. "
            "For personal records delegate to the relevant specialist. ")


@dataclass(frozen=True)
class Inspection:
    tool: str
    role: str | None = None
    job: int | None = None


def command(text):
    parts = text.split()
    if not parts:
        return None
    if parts[0] == "/scores":
        if len(parts) == 1:
            return Inspection("scores")
        if len(parts) == 2 and parts[1].title() in ROLES:
            return Inspection("scores", parts[1].title())
        if text == "/scores clear":
            return Inspection("clear")
        return Inspection("help")
    if parts[0] == "/trace":
        if len(parts) == 1:
            return Inspection("trace")
        if len(parts) == 2 and parts[1].isascii() and parts[1].isdigit() and len(parts[1]) <= 18:
            return Inspection("trace", job=int(parts[1]))
        return Inspection("help")


@dataclass
class Review:
    # Only trusted tool names, counts and validated decisions cross into storage.
    tools: list = field(default_factory=list)
    decisions: list = field(default_factory=list)
    approved: bool | None = None
    score: int | None = None

    @classmethod
    def specialist(cls, turn, status):
        dept = turn.department
        passed = status == "finish" and bool(turn.checked_answer) and turn.checked_answer == dept.approved
        return cls(list(dept.checks), list(dept.decisions), passed, dept.score)

    def summary(self):
        return dict(tools=self.tools, decisions=self.decisions, score=self.score)


class Performance:
    """One owner per worker. Owner judgement and automatic approvals are separate signals."""
    def __init__(self, history, enabled):
        self.path = history.with_suffix(".performance.db")
        self.enabled = enabled

    @contextmanager
    def database(self):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=2)) as db, db:
            self.path.chmod(0o600)
            db.execute("""CREATE TABLE IF NOT EXISTS reviews(
                job INTEGER, role TEXT, created INTEGER, approved INTEGER, trace TEXT,
                attributable INTEGER, event INTEGER DEFAULT -1, rating TEXT,
                PRIMARY KEY(job,role))""")
            db.execute("DELETE FROM reviews WHERE created<=?", (time.time() - 30 * 86400,))
            yield db

    def save(self, job, reviews):
        if not self.enabled or not reviews:
            return
        reviews = dict(reviews)
        if "Luv" not in reviews:
            # A single delegation has one answer. Its review belongs to both parties.
            only, = reviews.values()
            reviews["Luv"] = Review(approved=only.approved, score=only.score)
        with self.database() as db:
            for role, item in reviews.items():
                db.execute("""INSERT OR IGNORE INTO reviews(job,role,created,approved,trace,attributable)
                              VALUES(?,?,?,?,?,?)""",
                           (job, role, int(time.time()), item.approved, json.dumps(item.summary()),
                            role == "Luv" or len(reviews) == 2))
            db.execute("""DELETE FROM reviews WHERE job IN
                       (SELECT DISTINCT job FROM reviews ORDER BY job DESC LIMIT -1 OFFSET 500)""")

    def sync(self, updates):
        if not self.enabled or not updates or not self.path.exists():
            return
        with self.database() as db:
            for entry in updates[:500]:
                if not isinstance(entry, (tuple, list)) or len(entry) != 3:
                    continue
                job, event, emoji = entry
                if (type(job) is int and type(event) is int and 0 < job < event < 2**63
                        and isinstance(emoji, str) and emoji in ("", *routing.RATINGS)):
                    db.execute("""UPDATE reviews SET event=?,rating=? WHERE job=?
                                  AND attributable AND event<?""", (event, emoji or None, job, event))

    def clear(self, job):
        if self.path.exists():
            with self.database() as db:
                db.execute("DELETE FROM reviews WHERE job<=?", (job,))

    def scores(self, role=None):
        lines = []
        with self.database() as db:
            for name in [role] if role else ROLES:
                rows = db.execute("SELECT approved,rating,trace FROM reviews WHERE role=?", (name,)).fetchall()
                votes = [routing.RATINGS[v] for _, v, _ in rows if v]
                results = [a for a, _, _ in rows if a is not None]
                grades = [n for _, _, t in rows if (n := json.loads(t).get("score")) is not None]
                score = f"{sum(votes)/len(votes):.0f}/100 ({len(votes)} rated)" if votes else "unrated"
                check = f" · approved {sum(results)}/{len(results)}" if results else ""
                grade = f" · model {sum(grades)/len(grades):.0f}/100" if grades else ""
                lines.append(f"{name} · owner {score}{grade}{check}")
        return "\n".join(lines)

    def trace(self, role=None, job=None):
        with self.database() as db:
            if job is None:
                job, = db.execute("SELECT max(job) FROM reviews WHERE ? IS NULL OR role=?", (role, role)).fetchone()
            rows = db.execute("SELECT role,approved,trace,rating FROM reviews WHERE job=? ORDER BY role",
                              (job,)).fetchall()
        lines = []
        for name, approved, raw, vote in rows:
            if role and name != role:
                continue
            item = json.loads(raw)
            status = {1: "approved", 0: "incomplete", None: "direct"}[approved]
            steps = " → ".join(item["tools"] + item["decisions"])
            if item.get("score") is not None:
                status += f" · model {item['score']}/100"
            lines.append(" · ".join(filter(None, (name, steps, status, vote))))
        return f"Request #{job}\n" + "\n".join(lines) if lines else "No matching review on file."

    def coaching(self, role):
        """Only fixed advice reaches planning. Ratings grant no authority or new evidence."""
        if not self.enabled or not self.path.exists():
            return None
        with self.database() as db:
            rows = db.execute("""SELECT rating,trace FROM reviews WHERE role=?
                                 ORDER BY job DESC LIMIT 8""", (role,)).fetchall()
        if not rows:
            return None
        votes = [routing.RATINGS[v] for v, _ in rows if v]
        decisions = {d for _, raw in rows for d in json.loads(raw)["decisions"]}
        advice = []
        if any(v in ("🤡", "👎") for v, _ in rows):
            advice.append("Recheck the owner's exact intent and constraints. Clarify material ambiguity.")
        if "investigate" in decisions or "insufficient" in decisions:
            advice.append("Identify missing evidence for each goal before drafting.")
        if "revise" in decisions:
            advice.append("Check every assertion, date and unit against its source.")
        if votes or advice:
            return dict(rated=len(votes), owner_score=round(sum(votes)/len(votes)) if votes else None,
                        guidance=advice)


def memory_summary(path, role, enabled):
    if not enabled or role == "Luv":
        return "No long-term specialist memory enabled for this selection."
    lines = []
    with closing(conversation.connect(path)) as db:
        for name in [role] if role else routing.ROLES:
            state = db.execute("SELECT enabled FROM memory_settings WHERE role=?", (name,)).fetchone()
            count, = db.execute("""SELECT count(*) FROM memories WHERE role=?
                                   AND (expires IS NULL OR expires>?)""", (name, time.time())).fetchone()
            lines.append(f"{name} · memory {'on' if state and state[0] else 'off'} · {count} saved")
    return "\n".join(lines)
