"""Shared, side-effect-free parsing for the Telegram relay and worker."""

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


def flo_request(text):
    # An explicit FLO read can bypass both model decisions. Never infer a write.
    if NEGATIVE.search(text) or re.match(r"(?:update|pull|build|rebuild|launch|start|run|register|add) ", text):
        return False
    return bool(re.search(r"(?<![\w-])flo(?:_env)?(?![\w-])", text)
                and re.search(r"\b(?:status|state|progress|updates?|finish(?:ed)?|running|failed|happened|going|"
                              r"done|completed?|how far|what stage|ready|how(?:'s| is)|report)\b", text))


def flo_snapshot(text):
    """Only a plain status request can finish without an interpretation step.

    Consume the target separately. Extra words outside the status vocabulary
    must reach the specialist, even when a project/run pair is present.
    """
    q = phrase(text)
    if not flo_request(q) or len(parts(q)) != 1:
        return False
    rest = re.sub(r"\b[\w.-]+/[\w.-]+\b", " ", q)
    words = re.findall(r"[\w'-][\w'.-]*", rest)
    unknown = [w for w in words if w not in FLO_WORDS]
    # A named run may itself be an arbitrary word. Limit this to a target
    # position in a direct question. Never interpret extra prose as a run.
    if unknown:
        if len(unknown) != 1:
            return False
        i = words.index(unknown[0])
        if not i or words[i-1] not in {"flo", "flo_env", "run", "called", "named", "project"}:
            return False
    return True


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
    if flo_snapshot(cleaned):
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
    text = phrase(text)
    pair = re.search(r"\b([\w.-]+)/([\w.-]+)\b", text)
    if pair:
        return list(pair.groups())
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


def mail_sender(text):
    """One literal sender-search contract for permission checks and Gmail filters."""
    match = re.fullmatch(
        r"(?:any|show(?: me)?|check|find|search(?: for)?|do i have(?: any)?|look up|pull up) "
        r"(?:(?:my|unread) )*(?:e-?mails?|mail|messages? in gmail) from ([\w@.+-]+(?: [\w.-]+){0,2})",
        phrase(text, preserve_case=True), re.I)
    if match and not re.search(r"\b(?:today|yesterday|last|this|about|on|since|regarding|and|or|please)\b",
                               match[1], re.I):
        return match[1]


def mail_lookup(q):
    """An explicit search, comparison or question about received correspondence."""
    if mail_sender(q):
        return True
    if re.search(r"\b(?:whether|if|how) (?:my )?(?:gmail|e-?mail) (?:is|works|supports|can)\b", q):
        return False
    return bool(re.search(
        r"^(?:check|cross-check|search|look (?:in|through|for|at)|review|inspect|read|show|find|scan|"
        r"compare|summari[sz]e|investigate|list|any|was there|were there|are there|is there|what emails?|"
        r"do i have|did i (?:get|receive|miss)|have i (?:got|received)|what(?:'s| is) in|how many|"
        r"проверь(?:те)?|найди(?:те)?|посмотри(?:те)?|покажи(?:те)?|прочитай(?:те)?|"
        r"поищи(?:те)?|сравни(?:те)?|есть ли|какие|что в|пропустил[аи]?)\b", q)
        or re.search(r"^(?:who|when|what|where|did|has|have)\b.*\b(?:in|from|through) my "
                     r"(?:e-?mails?|gmail|inbox|mail|mailbox)\b", q))


def jane_sources(text):
    """Return explicit source grants, or None for a follow-up without named sources."""
    q = read_phrase(address(text)[1])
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
    named = {name for name, pattern in JANE_SOURCES.items() if pattern.search(positive)}
    if not named:
        return set() if excluded else None
    if "mail" in named and not mail_lookup(positive):
        return set()
    if GENERAL_HELP.search(positive):
        return set()
    return named - excluded


def russian_mail_request(text):
    return bool(re.search(rf"\b(?:{RU_MAIL})\b", phrase(text)) and mail_allowed(text))


def mail_allowed(text):
    return "mail" in (jane_sources(text) or set())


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
