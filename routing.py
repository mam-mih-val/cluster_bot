"""Shared, side-effect-free parsing for the Telegram relay and worker."""

from dataclasses import dataclass
import re


ROLES = {
    "Austin": "cluster jobs, projects and FLO runs",
    "Jane": "Gmail, calendar and tasks",
    "Lorry": "statements, spending and budgets",
}
TEAM = ("Ornith assistants · Luv coordinates the team and reviews answers · "
        + " · ".join(f"{k} handles {v}" for k, v in ROLES.items()))


# The coordinator is never a specialist or an alias for an executable command.
LUV_ADDRESS = re.compile(
    r"^(?:/luv|(?:(?:hi|hello|hey|oi)[,!:.\s]+)?luv)(?=$|[\s,:!?.—])[,!:?.—\s]*", re.I)
RATINGS = {"👍": 80, "❤": 100, "👎": 20, "🤡": 0}


def owner_reply(text, limit=4000):
    """One public speaker. Never truncate an exact approval preview to fit a label."""
    prefix = "Luv · "
    return text if text.startswith(prefix) or len(text) + len(prefix) > limit else prefix + text


def luv_text(text):
    text = text.strip()
    match = LUV_ADDRESS.match(text)
    if match:
        return text[match.end():].strip()


# Resolve only owner text. The model never selects executable commands.
ADDRESS = re.compile(
    r"^(?:(?:so|hey|hi|hello|aye|oi|yo|ok(?:ay)?|good (?:morning|afternoon|evening))[,!:.\s]+)?"
    r"(?:(?:(?:could|can|would) you )?(?:please )?(?:ask|tell|get) )?"
    r"(?P<name>austin|lorry|jane)(?=$|[\s,:!?.—])[,!:?.—\s]*(?:to\s+)?", re.I)
TRAILING_ADDRESS = re.compile(r",\s*(austin|lorry|jane)[.!?]*$", re.I)

# Scheduling hints for relay leases only. These never authorize a worker lookup.
READ_OBJECTS = {
    "Austin": {"/quota": ("quota", "cluster quota", "disk quota"), "/nodes": ("nodes", "cluster nodes"),
               "/jobs": ("jobs", "slurm jobs", "cluster jobs"), "/failed": ("failed jobs",),
               "/projects": ("projects", "cluster projects")},
    "Jane": {"/tasks": ("tasks", "to-do list"), "/agenda": ("calendar", "agenda", "schedule", "meetings"),
             "/mail": ("email", "emails", "e-mail", "e-mails", "mail", "inbox", "gmail")},
    "Lorry": {"/accounts": ("accounts", "bank accounts"), "/forecast": ("forecast",),
              "/recurring": ("recurring charges", "recurring payments"),
              "/classify": ("spending ids", "transaction ids")},
}
OBJECTS = {obj: (role, cmd) for role, commands in READ_OBJECTS.items()
           for cmd, objects in commands.items() for obj in objects}
# Common shortcuts used while another request is still running.
QUICK_QUESTIONS = {
    "how are my jobs": ("Austin", "/jobs"),
    "how are my jobs doing": ("Austin", "/jobs"),
    "what jobs are running": ("Austin", "/jobs"),
    "how many jobs are running": ("Austin", "/n_jobs"),
    "what jobs failed": ("Austin", "/failed"),
    "what do i need to classify": ("Lorry", "/classify"),
}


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


QUOTED = re.compile(r'"[^"]*"|“[^”]*”|«[^»]*»')
CONJUNCTION = re.compile(r"\s+(?:and(?: then)?|then|also|plus|и|(?P<with>with))\s+|;\s*", re.I)


def unquoted(text):
    """Keep offsets for literal values, without interpreting words inside quotes."""
    return QUOTED.sub(lambda m: " " * len(m[0]), text)


def parts(text, *, by_source=False):
    """Preserve quoted values and keep a source's filters in its own clause."""
    masked = unquoted(text)
    boundaries = list(CONJUNCTION.finditer(masked))
    start = 0
    for i, boundary in enumerate(boundaries):
        if by_source:
            end = boundaries[i+1].start() if i+1 < len(boundaries) else len(text)
            following = masked[boundary.end():end].casefold()
            if not any(pattern.search(following) for pattern in JANE_SOURCES.values()):
                continue
        elif boundary.group("with"):
            continue
        yield text[start:boundary.start()].strip(" ,")
        start = boundary.end()
    yield text[start:].strip(" ,")


def read(voice, text):
    result = QUICK_QUESTIONS.get(text)
    if not result:
        verb, _, obj = text.partition(" ")
        if verb in {"show", "list", "check", "review"}:
            obj = obj.removeprefix("me ").removeprefix("my ").removeprefix("the ")
        elif text.startswith(("what's on my ", "what is on my ")):
            obj = text.partition(" on my ")[2]
        else:
            return None
        day = next((d for d in ("today", "tomorrow", "this week") if obj.endswith(" " + d)), "")
        result = OBJECTS.get(obj.removesuffix(" " + day))
        if day:
            if result != ("Jane", "/agenda"):
                return None
            result = ("Jane", "/agenda " + day.split()[-1])
    if result and voice in (None, result[0]):
        return result


FLO_PAIR = re.compile(r"\b([\w.-]+)/([\w.-]+)\b")
RUN_ID = re.compile(r"run[-_]?\d+\b")
FLO_STATE = frozenset("""
status state progress update updates finish finished running failed happened going done complete
completed stage ready report
""".split())


@dataclass(frozen=True)
class FloRead:
    # Only explicit identifiers may select a run directly. Other words can
    # identify a run only by exact match against recorded names.
    targets: tuple[str, ...] = ()
    investigate: bool = False
    candidates: tuple[str, ...] = ()
    ambiguous: bool = False


def flo_reference(q, investigate=False):
    pairs = FLO_PAIR.findall(q)
    if pairs:
        return FloRead(pairs[0], investigate, ambiguous=len(set(pairs)) > 1)
    words = re.findall(r"[\w'-][\w'.-]*", q)
    names = []
    project = ""
    for i, word in enumerate(words):
        previous = words[i-1] if i else ""
        if previous == "project" and word not in FLO_STATE | {"run", "called", "named"}:
            project = word
        elif (RUN_ID.fullmatch(word) or previous in {"called", "named"}
              or previous == "run" and word not in FLO_STATE | {"called", "named", "is", "on", "for"}):
            names.append(word)
    if names:
        # Two independent run names must never be interpreted as project/run.
        if len(set(names)) > 1:
            return FloRead(investigate=investigate, ambiguous=True)
        return FloRead((project, names[0]) if project else (names[0],), investigate)
    # A plain status question is the only shortcut allowed to use focus.
    syntax = {"flo", "flo_env", "task", "jobs", "job", "run", "pipeline", "current", "latest",
              "what", "what's", "how", "how's", "is", "the", "my", "of", "on", "for", "any",
              "show", "check", "it", "did", "has", "yet", "where's", "where", "are", "we", "at"}
    candidates = tuple(w for w in words if w not in syntax and w not in FLO_STATE)
    return FloRead((), investigate, candidates)


def parse_flo(q, *, addressed=False):
    """Recognize status reads. Parse explicit identifiers anywhere in the request."""
    words = q.split()
    if not words or words[0] in {"update", "pull", "build", "rebuild", "launch", "start", "run", "resume", "register", "add"}:
        return None
    if not ({"flo", "flo_env"} & set(words) or addressed and any(RUN_ID.fullmatch(w) for w in words)):
        return None
    diagnosis = q.startswith(("why ", "diagnose ", "investigate ", "what went wrong ", "how come ", "what caused "))
    if NEGATIVE.search(q) and not (diagnosis and q.endswith(" stop") and not NEGATIVE.search(q[:-5])):
        return None
    if not diagnosis and not FLO_STATE.intersection(words) and not q.startswith(("how ", "how's ")):
        return None
    return flo_reference(q, diagnosis)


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
    if flo and not flo.investigate and not flo.candidates and not flo.ambiguous and not CONJUNCTION.search(cleaned):
        return "/flo status"


def team_answer(text):
    """Public identity questions do not require any access to personal data."""
    _, request = address(text)
    q = phrase(request)
    if re.fullmatch(r"(?:who (?:are|is) (?:your |the )?(?:team|agents|assistants|everyone|on (?:your|the) team)|"
                    r"(?:list|show|name)(?: me)? (?:all )?(?:your |the )?(?:agents|assistants|team)|"
                    r"who (?:can i (?:ask|talk to)|do you work with)|what (?:agents|assistants) do you have)", q):
        return TEAM
    if q in ("who is luv", "who's luv", "what does luv do"):
        return TEAM + ". Try /help luv."
    match = re.fullmatch(r"(?:who(?:'s| is)|tell me about|do you know|is there (?:an? )?|"
                         r"what (?:does|can)|where(?:'s| is)|can i (?:talk|speak) to|is|does) ?(austin|jane|lorry)"
                         r"(?: do| help with| exist| (?:here|available|there|real)| (?:an? |your )?assistant)?", q)
    if match:
        name = match[1].title()
        return f"{name} is an Ornith assistant for {ROLES[name]}. Try /help {name.lower()}."


def diagnostics_request(text):
    alias = re.fullmatch(r"/(austin|jane|lorry)\s+(health|errors)", text.strip(), re.I)
    if alias:
        return "/" + alias[2].lower(), alias[1].title()
    parts = text.split()
    if not parts or parts[0] not in ("/health", "/errors"):
        return None
    if len(parts) == 1:
        return parts[0], None
    if len(parts) == 2 and parts[1].title() in (*ROLES, "Luv", "Ornith"):
        return parts[0], parts[1].title()
    return None


def read_phrase(text, *, preserve_case=False):
    # A no-change constraint preserves read access. A restriction on a source does not.
    return re.sub(r"\b(?:without (?:changing|modifying|editing|saving|writing) anything|"
                  r"ничего не меняя|не меняя ничего|без изменений)\b", "", phrase(text, preserve_case=preserve_case), flags=re.I)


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
    mail_if_clear: bool = False


def mail_filters(text):
    """Bind literal fields within one authorized mail clause, in either word order."""
    words = phrase(text, preserve_case=True).split()
    # Normalize a field delimiter only. Never discard an unknown filter and
    # silently fall back to the entire inbox.
    for i in range(len(words)-1):
        if " ".join(words[i:i+2]).casefold() == "sent by":
            words[i:i+2] = ["from"]
            break
    keys = [word.casefold().strip(",;") for word in words]
    sender, topic, period = [], [], ""
    fields = {"from": sender, "от": sender, "about": topic, "regarding": topic, "concerning": topic}
    field = None
    mailbox = next((i for i, word in enumerate(keys) if MAIL.fullmatch(word)), len(keys))
    for i, key in enumerate(keys):
        if MAIL.fullmatch(key) and i and keys[i-1].endswith("'s"):
            if sender:
                return MailSearch(ambiguous=True)
            sender.append(words[i-1][:-2])
        if key == "на" and i and RU_MAIL_PATTERN.fullmatch(keys[i-1]):
            fields[key] = topic
        if key == "for" and i and MAIL.fullmatch(keys[i-1]):
            fields[key] = topic
        if key in fields:
            if fields[key] or field == []:
                return MailSearch(ambiguous=True)
            field = fields[key]
        elif key in {"today", "yesterday"}:
            if period and period != key:
                return MailSearch(ambiguous=True)
            period = key
        elif key in {"since", "until", "before", "after", "last", "this", "on"}:
            return MailSearch(ambiguous=True)
        elif field is None and i > mailbox and key not in {"unread", "please"}:
            return MailSearch(ambiguous=True)
        elif field is not None:
            # A trailing location ends the filter, e.g. "from Sam in my inbox".
            if key == "in" and any(MAIL.fullmatch(k) for k in keys[i+1:i+3]):
                if not field:
                    return MailSearch(ambiguous=True)
                field = None
            elif key in {"and", "or", "with", "и", "или"}:
                return MailSearch(ambiguous=True)
            else:
                field.append(words[i])
    name, subject = " ".join(sender), " ".join(topic)
    if field == [] or sender and not name:
        return MailSearch(ambiguous=True)
    if name and not re.fullmatch(r"[\w@.+-]+(?: [\w.-]+){0,2}", name):
        return MailSearch(ambiguous=True)
    if subject and not re.fullmatch(r"[\w '.+-]{1,100}", subject):
        return MailSearch(ambiguous=True)
    return MailSearch(name, subject, period, "unread" in keys)


# These authorize a read of the literal object only. They are not a vocabulary
# for routing, choosing a tool, or deciding what the answer should say.
MAIL_VERBS = frozenset("""
check cross-check search review inspect read show find scan compare summarize summarise investigate list
проверь проверьте найди найдите посмотри посмотрите покажи покажите прочитай прочитайте поищи поищите
сравни сравните
""".split())
MAIL_LEAD = re.compile(
    r"(?:look (?:up|in|through|for|at)|pull up|any|(?:was|were|are|is) there|what|do i have|"
    r"did i (?:get|receive|miss)|have i (?:got|received)|what(?:'s| is) in|how many|"
    r"есть ли|какие|что в|пропустил[аи]?)\b")
MAIL_MODIFIERS = {"me", "my", "the", "an", "a", "any", "unread", "new", "recent", "in", "for", "myself"}


def _mail_object(clause, match, coordinated):
    """A verb in a different clause cannot authorize a mention in this one."""
    prefix = clause[:match.start()].strip()
    verb, _, qualifiers = prefix.partition(" ")
    lead = MAIL_LEAD.match(clause)
    if verb in MAIL_VERBS or lead:
        if lead:
            qualifiers = prefix[lead.end():].strip()
        if qualifiers.endswith((" in my", " in", " through my")):
            # A location alone cannot turn arbitrary preceding instructions
            # into permission to scan a mailbox. Require a bound filter or
            # an explicit request for the collection.
            before = qualifiers.split()
            if "from" in before or "sent by" in qualifiers:
                return bool(mail_filters(clause).sender)
            return all(word in MAIL_MODIFIERS | {"messages", "anything", "through"} for word in before)
    elif coordinated:
        qualifiers = prefix
        if match.group() in {"email", "mail", "e-mail"} and not qualifiers:
            return False  # "and email me ..."
    else:
        return False
    if RU_MAIL_PATTERN.fullmatch(match.group()):
        return not qualifiers or bool(re.fullmatch(RU_OWNER, qualifiers.strip()))
    return all(word in MAIL_MODIFIERS or word.endswith("'s") for word in qualifiers.split())


def _positive_request(text):
    """Keep restrictions global, then assign each positive request its own fields."""
    text = read_phrase(text, preserve_case=True).strip(" ,")
    text = re.sub(r"^(?:пожалуйста,? |можешь |(?:and )?(?:austin|lorry|jane), )", "", text, flags=re.I)
    q = text.casefold()
    match = EXCLUSION.search(q)
    if not match:
        return ("" if NEGATIVE.search(q) else text), set()
    positive = text[:match.start()].rstrip(", ")
    restriction = text[match.end():]
    if not positive:
        clauses = re.split(r"[,;]|\b(?:but|instead|а|но)\b", restriction, maxsplit=1, flags=re.I)
        if len(clauses) != 2:
            return "", set()
        restriction, positive = clauses
        positive = re.sub(r"^(?:just |only |только )", "", positive.strip(), flags=re.I)
        if positive.partition(" ")[0].casefold() not in MAIL_VERBS:
            return "", set()
    excluded = {name for name, pattern in JANE_SOURCES.items() if pattern.search(restriction.casefold())}
    if not excluded or denied(positive, private=True):
        return "", set()
    return positive, excluded


CONDITION = re.compile(r"\b(?:if|unless|provided|when|если)\b")


def parse_jane(text):
    positive, excluded = _positive_request(text)
    grants = {}
    coordinated = False
    conditional = False
    for clause in parts(positive, by_source=True):
        q = unquoted(phrase(clause))
        # The only supported conditional permission is an empty local day.
        # Unknown conditions never authorize an unconditional mail lookup.
        if MAIL.search(q) and CONDITION.search(q):
            head, sep, condition = q.partition(" only if ")
            if not sep or CONDITION.search(head) or condition not in {"my calendar is clear tomorrow", "my calendar is empty tomorrow"}:
                return JaneRequest(frozenset(), MailSearch(ambiguous=True))
            conditional = True
            grants.setdefault("calendar", []).append(condition)
            clause, q = clause[:len(head)], head
        # A direct question about received mail grants a sender-scoped
        # search. Delivery instructions ("email me") never grant a read.
        if len(clause) < 250:
            received = re.fullmatch(r"(?:did ([\w@.+-]+(?: [\w.-]+){0,2}) e-?mail|"
                                    r"has ([\w@.+-]+(?: [\w.-]+){0,2}) e-?mailed) me(?: (today|yesterday))?",
                                    phrase(clause, preserve_case=True), re.I)
            if received and not GENERAL_HELP.search(q):
                sender = received[1] or received[2]
                grants.setdefault("mail", []).append("email from " + sender + " " + (received[3] or ""))
                continue
        if not q or GENERAL_HELP.search(q):
            continue
        mentions = [(m.start(), name, m) for name, pattern in JANE_SOURCES.items() if (m := pattern.search(q))]
        if not mentions:
            continue
        # A search topic or a task title is not an additional source.
        _, source, match = min(mentions)
        if source == "mail" and not _mail_object(q, match, coordinated):
            continue
        grants.setdefault(source, []).append(clause)
        coordinated = q.partition(" ")[0] in MAIL_VERBS
    sources = frozenset(grants) - excluded
    if not sources:
        restricted = not positive or excluded or MAIL.search(text.casefold()) or GENERAL_HELP.search(text.casefold())
        return JaneRequest(frozenset() if restricted else None)
    search = None
    if "mail" in sources:
        clauses = grants["mail"]
        search = mail_filters(clauses[0]) if len(clauses) == 1 else MailSearch(ambiguous=True)
        if not conditional and CONDITION.search(unquoted(positive.casefold())):
            search = MailSearch(ambiguous=True)
        if search.ambiguous:
            sources = sources - {"mail"}
    day = ""
    if "calendar" in sources:
        calendar = " ".join(grants["calendar"]).casefold()
        dates = re.findall(r"\b[0-9]{4}-[0-9]{2}-[0-9]{2}\b", calendar)
        if len(dates) == 1 and not set(calendar.split()).intersection({"from", "since", "until", "after", "before", "through"}):
            day = dates[0]
    return JaneRequest(sources, search, day, conditional)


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
    # A possessive can cover adjacent coordinated nouns. Never carry it
    # across verbs or quotes into an unrelated clause.
    text = unquoted(text)
    text = re.sub(r"\bmy (\w+) and (?!my\b)", r"my \1 and my ", text, flags=re.I)
    roles = tuple(role for role, scope in sources.items()
                  if re.search(rf"\b(?:{scope}|{role})\b", text, re.I))
    return roles if len(roles) >= 2 else ()
