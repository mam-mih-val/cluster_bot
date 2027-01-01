"""Shared, side-effect-free parsing for the Telegram relay and worker."""

from dataclasses import dataclass
import re


ROLES = {
    "Austin": "cluster jobs, projects and FLO runs",
    "Jane": "Gmail, calendar and tasks",
    "Lorry": "statements, spending and budgets",
}
TEAM = "Ornith assistants · " + " · ".join(f"{k} handles {v}" for k, v in ROLES.items())


# Resolve only owner text. The model never selects executable commands.
ADDRESS = re.compile(
    r"^(?:(?:so|hey|hi|hello|aye|oi|yo|ok(?:ay)?|good (?:morning|afternoon|evening))[,!:.\s]+)?"
    r"(?:(?:(?:could|can|would) you )?(?:please )?(?:ask|tell|get) )?"
    r"(?P<name>austin|lorry|jane)(?=$|[\s,:!?.—])[,!:?.—\s]*(?:to\s+)?", re.I)
TRAILING_ADDRESS = re.compile(r",\s*(austin|lorry|jane)[.!?]*$", re.I)

# Only complete, unambiguous requests can select an agent without a name.
READ_REQUESTS = (
    ("Austin", "/quota", r"(?:check|show|show me) (?:my |the )?(?:cluster |disk )?quota"),
    ("Austin", "/nodes", r"(?:list|check|show) (?:the )?(?:cluster )?nodes"),
    ("Lorry", "/forecast", r"(?:show|check|show me) (?:my |the )?forecast"),
    ("Lorry", "/recurring", r"(?:show|check|review) (?:my )?recurring (?:charges|payments)"),
    ("Austin", "/jobs", r"(?:(?:show|list|check)(?: me)? (?:my |the )?(?:slurm |cluster )?jobs|"
                         r"what jobs (?:are running|do i have)|how are my jobs(?: doing)?)"),
    ("Austin", "/n_jobs", r"how many (?:slurm )?jobs (?:are running|am i running|do i have running)"),
    ("Austin", "/failed", r"(?:show (?:my )?failed jobs|(?:which|what) jobs failed|did any jobs fail)"),
    ("Austin", "/projects", r"(?:show|list)(?: me)? my (?:cluster )?projects"),
    ("Jane", "/tasks", r"(?:(?:show|list|check)(?: me)? my (?:tasks|to-do list)|what (?:are my tasks|tasks do i have))"),
    ("Jane", "/agenda", r"(?:(?:show|check)(?: me)? my (?:agenda|calendar|schedule|meetings)|"
                        r"what(?:'s| is) on my (?:calendar|agenda|schedule)|what meetings do i have)(?: today| tomorrow| this week)?"),
    ("Jane", "/mail", r"check (?:my |the )?(?:e-?mails?|mail|inbox|gmail)"),
    ("Lorry", "/accounts", r"(?:show|list)(?: me)? my (?:bank )?accounts"),
    ("Lorry", "/classify", r"(?:show (?:spending|transaction) ids|what do i need to classify)"),
)


SLASH = re.compile(r"^/(austin|lorry|jane)\b[,!:?\s]*", re.I)
NEGATIVE = re.compile(r"\b(?:don't|do not|never|avoid|stop|without|cancel|reset|delete|approve|reject)\b")


def address(text):
    text = text.strip()
    if text.startswith("/"):
        match = SLASH.match(text)
    else:
        match = ADDRESS.match(text)
        if not match and (end := TRAILING_ADDRESS.search(text)):
            return end[1].title(), text[:end.start()].strip()
    if match:
        return match[1].title(), text[match.end():].strip()
    return None, text


def phrase(text, *, preserve_case=False):
    text = " ".join(text.replace("’", "'").split()).rstrip("?.!")
    if not preserve_case:
        text = text.casefold()
    text = re.sub(r"^(?:(?:can|could|would) you )?(?:please )?", "", text, flags=re.I)
    return re.sub(r",? please$", "", text, flags=re.I)


def parts(text):
    return re.split(r"\s+(?:and(?: then)?|then|also)\s+|;\s*", text, flags=re.I)


def read(voice, text):
    for agent, cmd, pattern in READ_REQUESTS:
        if voice in (None, agent) and re.fullmatch(pattern, text):
            if cmd == "/agenda" and text.endswith((" today", " tomorrow", " this week")):
                cmd += " " + text.split()[-1]
            return agent, cmd


def flo_diagnosis(text):
    """Separate a failure question from its literal FLO target, if present."""
    text = phrase(text)
    match = re.fullmatch(
        r"why (?:did|does|has|is|was) (.+?) (?:fail(?:ed|ing)?|stop(?:ped)?|stuck|time[sd]? out|hang(?:ing)?)"
        r"|(?:what went wrong with|diagnose|investigate) (.+?)(?: failure)?", text)
    if match:
        subject = match[1] or match[2]
        subject = re.sub(r"^(?:(?:my|the|our|this|latest|last|failed) )*", "", subject)
        if not NEGATIVE.search(subject) and re.match(r"flo(?:_env)?(?: |$)", subject):
            return subject


FLO_PAIR = re.compile(r"\b([\w.-]+)/([\w.-]+)\b")


@dataclass(frozen=True)
class FloRead:
    targets: tuple
    investigate: bool


def parse_flo(q):
    """Separate the question from the identifier once, before selecting a status shortcut."""
    if not (marker := re.search(r"(?<![\w-])flo(?:_env)?(?![\w-])", q)):
        return None
    diagnosis = flo_diagnosis(q)
    if not diagnosis:
        if NEGATIVE.search(q) or q.split()[0] in {"update", "pull", "build", "rebuild", "launch", "start", "run", "register", "add"}:
            return None
        if not re.search(r"\b(?:status|state|progress|updates?|finish(?:ed)?|running|failed|happened|going|"
                         r"done|completed?|how far|what stage|ready|how(?:'s| is)|report)\b", q):
            return None
    # Interpret the question separately from the literal run or project/run pair.
    if pair := FLO_PAIR.search(q):
        targets = pair.groups()
        framing = q[:pair.start()] + " " + q[pair.end():]
    else:
        targets = _flo_names(diagnosis or q[marker.start():])
        framing = q
    words = set(re.findall(r"[\w'-][\w'.-]*", framing))
    investigate = bool(diagnosis or words - FLO_WORDS - set(targets) - {"jobs"})
    return FloRead(tuple(targets), investigate)


def fast_read(text):
    """Exact, independent reads allowed while the foreground request is busy."""
    if text in {"/jobs", "/n_jobs", "/history", "/nodes", "/quota", "/failed",
                "/cluster", "/time", "/resources", "/battery", "/disk", "/flo status"}:
        return text
    if re.fullmatch(r"/job [0-9]{1,18}(?:_[0-9]{1,10})?", text):
        return text
    voice, request = address(text)
    if voice not in (None, "Austin") or request.startswith("/"):
        return None
    cleaned = phrase(request)
    match = read(voice, cleaned)
    if match and match[1] in {"/jobs", "/n_jobs", "/nodes", "/quota", "/failed"}:
        return match[1]
    flo = parse_flo(cleaned)
    if flo and not flo.investigate and len(parts(cleaned)) == 1 and len(flo.targets) <= 2:
        return "/flo status"


def team_answer(text):
    """Public identity questions do not require any access to personal data."""
    _, request = address(text)
    q = phrase(request)
    if re.fullmatch(r"(?:who (?:are|is) (?:your |the )?(?:team|agents|assistants|everyone|on (?:your|the) team)|"
                    r"(?:list|show|name)(?: me)? (?:all )?(?:your |the )?(?:agents|assistants|team)|"
                    r"who (?:can i (?:ask|talk to)|do you work with)|what (?:agents|assistants) do you have)", q):
        return TEAM
    match = re.fullmatch(r"(?:who(?:'s| is)|tell me about|do you know|is there (?:an? )?|"
                         r"what (?:does|can)|where(?:'s| is)|can i (?:talk|speak) to|is|does) ?(austin|jane|lorry)"
                         r"(?: do| help with| exist| (?:here|available|there|real)| (?:an? |your )?assistant)?", q)
    if match:
        name = match[1].title()
        return f"{name} is an Ornith assistant for {ROLES[name]}. Try /help {name.lower()}."


# Only discard common framing words. Unrecognized words are constraints,
# never a reason to silently substitute the worker's current run.
FLO_WORDS = set("""
what what's is the status state progress of for on my current active latest recent last
flo flo_env task run pipeline production job automation show check get me give tell
any an a updates update how how's far along going finished running failed done
complete completed happened ready stage are we at it yet has did finish doing
project called named please now right this that about in with can you where where's
report pdf new up to today currently hows whats
""".split())


def flo_targets(text):
    if isinstance(text, FloRead):
        return text.targets
    text = phrase(text)
    pair = FLO_PAIR.search(text)
    return list(pair.groups()) if pair else _flo_names(text)


def _flo_names(text):
    # Keep a literal target even when its name is a common word. Never
    # discard a separate project constraint when a run label is present.
    targets = []
    words = re.findall(r"[\w'-][\w'.-]*", text)
    for i, word in enumerate(words):
        if word == "jobs" and i and words[i - 1] in {"flo", "flo_env"}:
            continue
        labelled = i and words[i - 1] in {"called", "named"}
        if word not in FLO_WORDS or labelled or (i and words[i-1] == "run" and word == "new"):
            targets.append(word)
    return targets


def diagnostics_request(text):
    alias = re.fullmatch(r"/(austin|jane|lorry)\s+(health|errors)", text.strip(), re.I)
    if alias:
        return "/" + alias[2].lower(), alias[1].title()
    parts = text.split()
    if not parts or parts[0] not in ("/health", "/errors"):
        return None
    if len(parts) == 1:
        return parts[0], None
    if len(parts) == 2 and parts[1].title() in (*ROLES, "Ornith"):
        return parts[0], parts[1].title()
    return None


def read_phrase(text):
    # A no-change constraint preserves read access. A restriction on a source does not.
    return re.sub(r"\b(?:without (?:changing|modifying|editing|saving|writing) anything|"
                  r"ничего не меняя|не меняя ничего|без изменений)\b", "", phrase(text))


def denied(text, *, private=False):
    q = read_phrase(text)
    # Ambiguous negations must never widen a Gmail or cross-role request. Elsewhere
    # they can be diagnostic questions such as "почему не прошла сборка?".
    if private and EXCLUSION.search(q):
        return True
    return NEGATIVE.search(q)


RU_CALENDAR = r"календар(?:ь|я|е|ю|ём)|встреч(?:а|и|у|е|ам|ах)?|расписани[еяюи]"
RU_TASKS = r"задач(?:а|и|у|е|ам|ах)?|спис(?:ок|ке|ка) дел"
RU_MAIL = r"почт(?:а|у|е|ы|ой)|писем|письм(?:о|а|е|у|ах|ам|ами|ом)|входящ(?:ие|их)"
RU_OWNER = r"мо(?:й|я|ё|е|и|ю|их|ём|ем|ей|его|ему)"


RU_MAIL_PATTERN = re.compile(rf"\b(?:{RU_MAIL})\b")
MAIL = re.compile(rf"\b(?:e-?mails?|gmail|inbox|mail|mailbox|correspondence|{RU_MAIL})\b")
CALENDAR = re.compile(rf"\b(?:calendar|agenda|my schedule|meetings?|appointments?|free slot|{RU_CALENDAR})\b")
TASKS = re.compile(rf"\b(?:tasks|my deadlines|to-do list|{RU_TASKS})\b")
JANE_SOURCES = {"mail": MAIL, "calendar": CALENDAR, "tasks": TASKS}
EXCLUSION = re.compile(
    r"\b(?:not|no|except|exclud(?:e|ing)|skip|dont|don't|do not|without|never|avoid|ignore|leave out|"
    r"не|без|кроме|никогда|исключ\w*)\b")
GENERAL_HELP = re.compile(
    r"\b(?:writ\w*|rewrit\w*|compos\w*|draft\w*|send|proofread|translate|grammar|settings|"
    r"how (?:does|do i|to|can i)|tutorial|format|template|address|(?:на)?писать|состав\w*|отправ\w*|переведи|настрой\w*|"
    r"как (?:мне|работает)|что такое)\b")


@dataclass(frozen=True)
class MailSearch:
    sender: str = ""
    topic: str = ""
    period: str = ""
    unread: bool = False
    ambiguous: bool = False


@dataclass(frozen=True)
class JaneRequest:
    sources: frozenset | None
    search: MailSearch | None = None
    day: str = ""


def mail_filters(text):
    """Parse literal Gmail filters once. Unsupported sender clauses must never widen a search."""
    words = phrase(text, preserve_case=True).split()
    keys = [word.casefold().strip(",;") for word in words]
    unread = "unread" in keys
    sender, topic, period = [], [], ""
    fields = {"from": sender, "от": sender, "about": topic, "regarding": topic}
    field = None
    mailbox = False
    for i, key in enumerate(keys):
        if field is None and MAIL.fullmatch(key):
            mailbox = True
        elif mailbox and key in fields:
            if fields[key] or field == []:
                return MailSearch(ambiguous=True)
            field = fields[key]
        elif key in {"yesterday", "today"}:
            if period and period != key:
                return MailSearch(ambiguous=True)
            period = key
        elif mailbox and key in {"since", "until", "before", "after", "last", "this", "on"}:
            return MailSearch(ambiguous=True)
        elif field is not None:
            if key == "with" and (CALENDAR.search(" ".join(keys[i+1:])) or TASKS.search(" ".join(keys[i+1:]))):
                break
            if key in {"and", "or", "with"}:
                return MailSearch(ambiguous=True)
            field.append(words[i])
    name, subject = " ".join(sender), " ".join(topic)
    if field == []:
        return MailSearch(ambiguous=True)
    if name and not re.fullmatch(r"[\w@.+-]+(?: [\w.-]+){0,2}", name):
        return MailSearch(ambiguous=True)
    if subject and not re.fullmatch(r"[\w '.+-]{1,100}", subject):
        return MailSearch(ambiguous=True)
    return MailSearch(name, subject, period, unread)


MAIL_VERBS = frozenset("""
check cross-check search review inspect read show find scan compare summarize summarise investigate list
проверь проверьте найди найдите посмотри посмотрите покажи покажите прочитай прочитайте поищи поищите
сравни сравните
""".split())
MAIL_QUESTIONS = ("any ", "was there ", "were there ", "are there ", "is there ", "what email",
                  "do i have ", "did i get ", "did i receive ", "did i miss ", "have i got ",
                  "have i received ", "what's in ", "what is in ", "how many ", "есть ли ",
                  "какие ", "что в ", "пропустил ", "пропустила ")
MAIL_NOUN_PREFIX = MAIL_VERBS | {"my", "the", "an", "a", "any", "unread", "new", "recent", "in", "for", "up"}


def _source_mentions(text):
    """Recognize a mailbox as the object of a read. Delivery never grants a read."""
    sources = {name for name, pattern in JANE_SOURCES.items() if name != "mail" and pattern.search(text)}
    words = text.split()
    for i, word in enumerate(words):
        word = word.strip(",;:.")
        if not MAIL.fullmatch(word):
            continue
        if word in {"email", "e-mail", "mail"}:
            previous = words[i-1] if i else ""
            if previous not in MAIL_NOUN_PREFIX and not previous.endswith("'s"):
                continue
        sources.add("mail")
        break
    return sources


def mail_lookup(q):
    """Grant an explicit read independently of tool selection or filters."""
    if re.search(r"\b(?:whether|if|how) (?:my )?(?:gmail|e-?mail) (?:is|works|supports|can)\b", q):
        return False
    command = q.partition(" ")[0]
    if command in MAIL_VERBS or q.startswith(MAIL_QUESTIONS):
        return True
    if q.startswith(("look up ", "look in ", "look through ", "look for ", "look at ", "pull up ")):
        return True
    return command in {"who", "when", "what", "where", "did", "has", "have"} and any(
        link in q for link in (" in my ", " from my ", " through my "))


def _grants(q):
    """Restrict each source to the positive part of the owner's request."""
    q = re.sub(r"^(?:пожалуйста,? |можешь |(?:and )?(?:austin|lorry|jane), )", "", q)
    # Keep a clearly requested check before a restriction. Never restore a
    # restricted source from an earlier command, a prior turn or a tool result.
    positive, excluded = q, set()
    if denied(q, private=True):
        match = EXCLUSION.search(q)
        if not match:
            return set()
        positive = q[:match.start()].rstrip(", ")
        restriction = q[match.end():]
        if not positive:
            clauses = re.split(r"[,;]|\b(?:but|instead|а|но)\b", restriction, maxsplit=1)
            if len(clauses) == 2:
                restriction, positive = clauses
                positive = re.sub(r"^(?:just |only |только )", "", positive.strip())
                if not re.match(r"(?:check|read|list|show|search|проверь|покажи|найди)\b", positive):
                    return set()
        excluded = {name for name, pattern in JANE_SOURCES.items() if pattern.search(restriction)}
        if not excluded or not positive or denied(positive, private=True):
            return set()
    # A search topic does not grant an extra source ("email about my calendar").
    topic = re.search(r"\b(?:about|for|regarding|на тему|на наличие|про)\b", positive)
    if topic and any(p.search(positive[:topic.start()]) for p in JANE_SOURCES.values()):
        extra = re.search(r"\b(?:and|plus|with|и) (?:my|check|search|проверь|мой|мои)\b", positive[topic.end():])
        positive = positive[:topic.start()] + (positive[topic.end()+extra.start():] if extra else "")
    named = _source_mentions(positive)
    if not named:
        return set() if excluded or MAIL.search(positive) else None
    if "mail" in named and not mail_lookup(positive):
        return set()
    if GENERAL_HELP.search(positive):
        return set()
    return named - excluded


def parse_jane(text):
    q = read_phrase(text)
    sources = _grants(q)
    search = mail_filters(text) if sources and "mail" in sources else None
    day = ""
    if sources and "calendar" in sources:
        dates = re.findall(r"\b[0-9]{4}-[0-9]{2}-[0-9]{2}\b", q)
        if len(dates) == 1 and not set(q.split()).intersection({"from", "since", "until", "after", "before", "through"}):
            day = dates[0]
    return JaneRequest(frozenset(sources) if sources is not None else None, search, day)


def jane_sources(text):
    return parse_jane(address(text)[1]).sources


def mail_allowed(text):
    return "mail" in (jane_sources(text) or ())


def consultation_scope(text):
    """Bound joint reads to sources the owner named in this message."""
    if text.startswith("/") or len(text) > 2000 or denied(text, private=True):
        return ()
    sources = {
        "Austin": rf"slurm|my (?:cluster|jobs|queue|production run|flo run)|{RU_OWNER} (?:кластер\w*|очеред\w*|задани[еяй])",
        "Jane": rf"my (?:calendar|agenda|meetings?|presentation|tasks|inbox|gmail|mail|e-?mails?)|"
                rf"{RU_OWNER} (?:{RU_CALENDAR}|{RU_TASKS}|{RU_MAIL})",
        "Lorry": rf"my (?:spending|budget|expenses|ledger|transactions|rent)|"
                 rf"{RU_OWNER} (?:бюджет\w*|расход\w*|трат\w*|транзакци\w*|аренд\w*)",
    }
    roles = tuple(role for role, scope in sources.items()
                  if re.search(rf"\b(?:{scope}|{role})\b", text, re.I))
    return roles if len(roles) >= 2 else ()
