"""Shared protocol types and the literal slash-command grammar. Prose has no destination here."""

from dataclasses import dataclass
import re


ROLES = {
    "Austin": "cluster jobs, projects and FLO runs",
    "Jane": "Gmail, calendar and tasks",
    "Lorry": "statements, spending and budgets",
}
TEAM = ("Ornith assistants · Luv coordinates the team and reviews answers · "
        + " · ".join(f"{k} handles {v}" for k, v in ROLES.items()))


RATINGS = {"👍": 80, "❤": 100, "👎": 20, "🤡": 0}


def owner_reply(text, limit=4000):
    """One public speaker. Never truncate an exact approval preview to fit a label."""
    prefix = "Luv · "
    return text if text.startswith(prefix) or len(text) + len(prefix) > limit else prefix + text


@dataclass(frozen=True)
class FloRead:
    targets: tuple[str, ...] = ()


@dataclass(frozen=True)
class MailSearch:
    sender: str = ""
    topic: str = ""
    period: str = ""
    unread: bool = False


@dataclass(frozen=True)
class JaneRequest:
    sources: frozenset[str]
    search: MailSearch | None = None
    day: str = ""
    mail_if_clear: bool = False


# A command must consume the entire message. Never scan prose for an embedded command.
NAME = r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}"
ID = r"[0-9]{1,18}"
JOB = ID + r"(?:_[0-9]{1,10})?"
MONTH = r"[0-9]{4}-(?:0[1-9]|1[0-2])"
WHEN = r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}"
ACCOUNT = r"[A-Z]{3} [a-zA-Z0-9_-]{1,32}"
CATEGORY = r"(?:[a-z_-]+|public transport)"
MONEY = r"[0-9]{1,12}(?:\.[0-9]{1,2})?"
ROLE = r"(?i:Austin|Jane|Lorry|Luv|Ornith)"
FAST = {"/jobs", "/n_jobs", "/history", "/nodes", "/quota", "/failed",
        "/cluster", "/time", "/resources", "/battery", "/disk", "/flo status"}
SIMPLE = set("""
/agents /briefing /cluster /jobs /n_jobs /failed /history /quota /nodes /model /time
/resources /battery /disk /ollama /stats /fast /think /clear /unhealthy /monitors
/accounts /ledger /transfers /accountant /secretary /recheckmail /cancel /status
/projects /forget
""".split())
# Additional semantic checks (valid calendar dates, registered paths, tokens)
# are performed by the existing command handlers before execution.
ARGS = {
    "/job": rf"(?: {JOB})?",
    "/tasks": r"(?: [1-9][0-9]{0,4})?",
    "/task": rf" {WHEN} [^\r\n]+",
    "/done": rf" {ID}", "/dismiss": rf" {ID}",
    "/agenda": r"(?: (?:today|earlier|tomorrow|week))?",
    "/mail": r"(?: [^\r\n]+)?",
    "/schedule": rf"(?: {ID}(?: {WHEN}| preview(?: (?:{WHEN}|(?:today|tomorrow) [0-9]{{2}}:[0-9]{{2}}))?)?)?",
    "/scores": rf"(?: (?:{ROLE}|clear))?", "/trace": rf"(?: {ID})?",
    "/memory": rf"(?: {ROLE}(?: (?:on|off|clear|list(?: [1-9][0-9]*)?|search [^\r\n]+|correct #?[0-9]+ [^\r\n]+|forget #?[0-9]+|prefer [^\r\n]+))?)?",
    "/help": r"(?: [A-Za-z]+)?", "/updatebot": r"(?: (?:pc|vps|both|status))?",
    "/rate": r" (?:👍|👎|❤|🤡|clear)\ufe0f?",
    "/recurring": r"(?: [A-Za-z]{3})?",
    "/forecast": r"(?: [A-Za-z]{3})?", "/month": rf" {MONTH} [A-Za-z]{{3}}",
    "/entries": rf" {MONTH} [A-Za-z]{{3}}(?: [1-9][0-9]{{0,5}})?",
    "/export": rf" {MONTH}", "/budget": rf"(?: [A-Za-z]{{3}}| {MONTH} [A-Za-z]{{3}} {MONEY})?",
    "/plan": rf" (?:remove|{MONEY}) [A-Z]{{3}} {CATEGORY} (?:monthly|{MONTH})",
    "/needs": rf" {CATEGORY} (?:essential|flexible)",
    "/chart": r"(?: [A-Z]{3}(?: [1-9][0-9]?)?)?",
    "/vendors": rf"(?: {ACCOUNT})?", "/clearaccount": rf" {ACCOUNT}",
    "/confirmcleanup": r" [a-f0-9]{16}", "/undostatement": rf" {ACCOUNT}",
    "/statement": rf"(?: {ACCOUNT}(?: (?:new|existing))?)?",
    "/account": rf" (?:new )?{ACCOUNT}",
    "/transfer": rf" #?{ID}(?: #?{ID})?",
    "/category": rf" #?{ID} {CATEGORY}",
    "/classify": rf"(?: #?{ID}(?: {CATEGORY}(?: (?:bill|essential|flexible))?)?)?",
    "/approve": r" [a-f0-9]{32}", "/reject": r" [a-f0-9]{32}",
    "/project": rf" {NAME}", "/addproject": rf" {NAME} /\S+", "/removeproject": rf" {NAME}",
    "/buildlog": rf"(?: {NAME}(?: ornith-build\.[a-zA-Z0-9]+)?)?",
    "/submit": rf" {NAME} {NAME}\.sh {NAME}(?: --exclude-unhealthy)?",
    "/merge": rf" {NAME} {NAME}(?: (?:fill|correlations|{NAME}\.root))?",
    "/report": rf" {NAME} {NAME} (?:{NAME}/)*{NAME}\.(?:sh|C) {NAME}\.pdf",
    "/monitor": rf"(?: {JOB}(?: {NAME} {NAME} (?:fill|correlations|{NAME}\.root))?)?",
    "/unmonitor": rf" (?:all|{JOB})",
    "/flo": rf"(?: status| auto| remerge| {NAME} {NAME}(?: (?:status|resume|stop|fill|calibrate|correlations|merge|report|resend|auto(?: (?:from|from-fill|only) {NAME})?))?)?",
    **{key: rf"(?: {NAME})?" for key in ("/scripts", "/gitstatus", "/pull", "/build")},
}


def diagnostics_request(text):
    if not text.startswith("/"):
        return None
    alias = re.fullmatch(r"/(?i:(austin|jane|lorry)) (health|errors)", text)
    if alias:
        return "/" + alias[2], alias[1].title()
    if match := re.fullmatch(rf"(/health|/errors)(?: ({ROLE}))?", text):
        return match[1], match[2].title() if match[2] else None


def valid_command(text):
    if not text.startswith("/"):
        return False
    if text in SIMPLE or text == "/lorry reset" or diagnostics_request(text):
        return True
    key = text.partition(" ")[0]
    return key in ARGS and re.fullmatch(key + ARGS[key], text) is not None


def assistant_message(text):
    """A slash address wraps a question, never an executable nested command."""
    if not text.startswith("/"):
        return text
    match = re.fullmatch(r"/(?i:luv|austin|jane|lorry)(?: ([^/\\\s][^\r\n]*))?", text)
    if match and (match[1] or "").partition(" ")[0].casefold() not in {"reset", "health", "errors"}:
        return text


def fast_read(text):
    if text.startswith("/") and (text in FAST or re.fullmatch(rf"/job {JOB}", text)):
        return text
