"""The roles a company is hiring for right now, for the writer.

Profiling records each open role it finds as a HIRING_ROLE observation: from
the Greenhouse, Lever, Ashby or Workable board the company's own site links
to (title, department, location and posting date, matched against
``icp.hiring_signals``), or else from lines of its careers page's HTML. The
writer's prompt never carried them, so an email to a company with two open
office manager postings mentioned neither.

This turns the ones that are current and trustworthy into fact lines:

- Only the latest sighting counts, and only while it is current. A board that
  now lists no matching role, a later profile pass that didn't see the roles
  again, or a sighting older than MAX_SIGHTING_DAYS means they aren't (or are
  no longer known to be) open. Roles from older sightings are history.
- Board roles come first, newest posting first. A careers-page line counts
  only when it names a role in ``icp.hiring_signals`` (else ``icp.titles``)
  and reads like a job title: never a button ("Apply Now"), a person's name
  and title, or a sentence from a job description.
- At most MAX_ROLES, one line each, with the location and posting date when
  the board gives them and how Sellbird found the role, so the writer cites a
  posting it saw and doesn't call an old one new.
"""

import html
import re
from dataclasses import dataclass
from datetime import date, datetime, timezone
from urllib.parse import urlparse

from sellbird.collectors.ats import Posting, matching_roles

# The email names one role; the rest are for choosing it.
MAX_ROLES = 3
# Profiling reads a company again every 90 days. A sighting older than this
# wasn't refreshed (the site didn't answer), so it's no longer known to be open.
MAX_SIGHTING_DAYS = 120
# A posting older than this may be filled or always open (signal_playbook.md).
FRESH_DAYS = 60
# Rows of one profile pass are written together, and passes are days apart.
SAME_PASS_SECONDS = 600

# The boards profiling reads, by the host their pages are on.
_BOARD_HOSTS = (("greenhouse.io", "Greenhouse"), ("lever.co", "Lever"),
                ("ashbyhq.com", "Ashby"), ("workable.com", "Workable"))
# The last part of a board role's text, as Posting.summary writes it.
_POSTED = re.compile(r"^posted (\d{4}-\d{2}-\d{2})$")

# ── careers-page lines: a job title, or something else on the page ──

# A credit ("- Pat, Office Manager"), a quote or a bullet point.
_LEADING_MARK = re.compile(r"^[-–—•*·>»\"“”'‘’]")
# "Now Hiring: Dispatcher", "Join our team as a Scheduler": the role after it.
_HIRING_PREFIX = re.compile(
    r"^(?:(?:we['’]?re|we\s+are|now)\s+hiring|hiring(?:\s+now)?|"
    r"join\s+(?:our|the)\s+team(?:\s+as)?|(?:job\s+)?openings?|open\s+positions?|"
    r"positions?|vacanc(?:y|ies)|career\s+opportunit(?:y|ies))"
    r"(?:\s*[:!|,\-–—]+\s*|\s+|$)(?:(?:for|an?)\s+)*", re.I)
# Where the title ends and the place, the hours or a button begins.
_TITLE_END = re.compile(r"\s+[-–—|·]\s+|\s*[:(]\s*|,\s+")
_TRAILING = re.compile(
    r"(?:\s+(?:wanted|needed|position|positions|opening|openings|job|jobs|role|"
    r"vacancy|opportunity|careers?))+$", re.I)
# A line that starts like this is a button, a link or a heading, not a role.
_NOT_A_TITLE_START = frozenset("""
apply applying view see read learn click contact call email text talk chat submit
send request schedule book get find browse explore visit download sign log login
meet check start search watch follow share refer upload return go more discover
how why what when where who which step my our your their his her the a an this
that these those about join become welcome thank thanks please current
""".split())
# Words a job title doesn't have: these make it a sentence from the page.
_SENTENCE_WORDS = frozenset("""
is are was were be will must should would could can may you your we our us me my
they their experience required preferred plus including responsible duties skills
years apply click here
""".split())
MAX_TITLE_WORDS = 8
# "Dispatchers" names the same role as "Dispatcher" on a careers page heading.
_PLURAL = re.compile(r"(?<=[a-z]{3})s\b", re.I)


@dataclass
class _Role:
    title: str          # as posted
    details: str = ""   # department and location, as the board lists them
    posted: str = ""    # YYYY-MM-DD, when the board gives it
    board: str = ""     # "Greenhouse", ..., "" for an unnamed board
    on_board: bool = True


def _today() -> date:
    """Today in UTC, the clock observations are stamped with."""
    return datetime.now(timezone.utc).date()


def _when(row: dict) -> datetime | None:
    try:
        return datetime.fromisoformat(str(row.get("observed_at") or "").strip())
    except ValueError:
        return None


def _same_pass(a: dict, b: dict) -> bool:
    """Were these two rows written by the same profile pass?"""
    if a.get("run_id") and b.get("run_id"):
        return a["run_id"] == b["run_id"]
    ta, tb = _when(a), _when(b)
    if ta is None or tb is None:
        return False
    return abs((ta.replace(tzinfo=None) - tb.replace(tzinfo=None)).total_seconds()) <= SAME_PASS_SECONDS


def _board_label(url: str) -> str:
    host = (urlparse(url or "").hostname or "").lower()
    return next((label for suffix, label in _BOARD_HOSTS
                 if host == suffix or host.endswith("." + suffix)), "")


def _from_board(row: dict) -> bool:
    url = str(row.get("evidence_url") or "")
    text = str(row.get("value_text") or "")
    return bool(_board_label(url) or "gh_jid=" in url
                or _POSTED.match(text.rsplit(" · ", 1)[-1].strip()))


def _keywords(keywords) -> list[str]:
    return [k for k in (keywords or ()) if isinstance(k, str) and k.strip()]


def _matches(title: str, keywords: list[str]) -> bool:
    """Profiling's own test (sellbird.collectors.ats.matching_roles)."""
    return bool(matching_roles([Posting(title=title)], keywords))


def careers_role(text: str, keywords) -> str:
    """The job title a careers-page line names, or "" when it names none of
    ``keywords``' roles or isn't a title at all."""
    keywords = _keywords(keywords)
    line = " ".join(html.unescape(text or "").split())
    if not line or not keywords or _LEADING_MARK.match(line):
        return ""
    line = _HIRING_PREFIX.sub("", line, count=1)
    title = _TITLE_END.split(line, maxsplit=1)[0].strip(" !.;*")
    title = _TRAILING.sub("", title).strip(" !.;*")
    words = re.findall(r"[a-z0-9]+", title.lower())
    # "Call Center Representative" is a role even though "Call us" isn't.
    role_starts = {w[0] for w in (re.findall(r"[a-z0-9]+", k.lower()) for k in keywords) if w}
    if (not words or (words[0] in _NOT_A_TITLE_START and words[0] not in role_starts)
            or len(words) > MAX_TITLE_WORDS or "?" in title
            or _SENTENCE_WORDS.intersection(words)):
        return ""
    singular = [_PLURAL.sub("", k) for k in keywords]
    return title[:100] if _matches(_PLURAL.sub("", title), singular) else ""


def _board_role(row: dict, label: str, keywords) -> _Role | None:
    parts = [p.strip() for p in str(row.get("value_text") or "").split(" · ") if p.strip()]
    if not parts:
        return None
    posted = ""
    found = _POSTED.match(parts[-1])
    if found and len(parts) > 1:
        posted, parts = found.group(1), parts[:-1]
    title = parts[0]
    if keywords and not _matches(title, keywords):
        return None   # the roles that count changed since it was read
    # A branch named like the town ("Office Manager (Springfield, IL) ·
    # Springfield · Springfield, Illinois"): each place once.
    details: list[str] = []
    for part in parts[1:]:
        low = part.lower()
        if (low in title.lower() or low in (d.lower() for d in details)
                or any(low in other.lower() and low != other.lower() for other in parts[1:])):
            continue
        details.append(part)
    return _Role(title=title[:100], details=" · ".join(details)[:100], posted=posted,
                 board=_board_label(str(row.get("evidence_url") or "")) or label)


def current_roles(rows: list[dict], keywords=(), today: date | None = None) -> tuple[list[_Role], date | None]:
    """(roles, the day they were read) from one company's observations,
    newest first as ``state.get_observations`` gives them."""
    keywords = _keywords(keywords)
    rows = [r for r in rows if isinstance(r, dict)]
    hiring = [r for r in rows if r.get("signal_code") == "HIRING_ROLE"]
    if not hiring:
        return [], None
    head = hiring[0]
    seen = _when(head)
    if seen is None or ((today or _today()) - seen.date()).days > MAX_SIGHTING_DAYS:
        return [], None
    # A later profile pass read the site and didn't see them: no longer listed.
    latest_pass = next((r for r in rows if r.get("collector") == "profile"), None)
    if (head.get("collector") == "profile" and latest_pass is not None
            and not _same_pass(latest_pass, head)):
        later = _when(latest_pass)
        if later is None or later.replace(tzinfo=None) > seen.replace(tzinfo=None):
            return [], None
    sighting = [r for r in hiring if _same_pass(r, head)]
    if any(r.get("value_num") == 0 and not str(r.get("value_text") or "").strip()
           for r in sighting):
        return [], None   # the board lists no matching role
    # The board read in this pass, when profiling recorded its count too.
    counts = [r for r in rows if r.get("signal_code") == "OPEN_ROLES" and _same_pass(r, head)]
    label = next((str(r.get("value_text") or "").strip() for r in counts
                  if str(r.get("value_text") or "").strip()), "")
    on_board = bool(counts) or any(_from_board(r) for r in sighting)

    roles: list[_Role] = []
    keys: set = set()
    for row in sighting:
        if row.get("value_num") == 0 or not str(row.get("value_text") or "").strip():
            continue
        if on_board:
            role = _board_role(row, label, keywords)
        else:
            title = careers_role(str(row.get("value_text") or ""), keywords)
            role = _Role(title=title, on_board=False) if title else None
        key = role and (role.title.lower(), role.details.lower(), role.posted)
        if role and key not in keys:
            keys.add(key)
            roles.append(role)
    # Board roles first, newest posting first; undated ones keep their order.
    roles.sort(key=lambda r: (r.on_board, r.posted), reverse=True)
    return roles[:MAX_ROLES], seen.date()


def _day(text: str) -> date | None:
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _ago(days: int) -> str:
    if days <= 0:
        return "today"
    if days == 1:
        return "yesterday"
    return f"{days} days ago" if days < 14 else f"about {days // 7} weeks ago"


def _line(role: _Role, today: date) -> str:
    name = role.title + (f" · {role.details}" if role.details else "")
    if not role.on_board:
        where = "named on their careers page"
    elif role.board:
        where = f"on the {role.board} job board their website links to"
    else:
        where = "on the job board their website links to"
    day = _day(role.posted)
    if day is None:
        when = "no posting date, so don't call it new"
    else:
        age = (today - day).days
        if age > FRESH_DAYS:
            when = (f"posted {role.posted}, about {age // 30} months ago: it may be filled "
                    "or always open, so talk about the work, not a new opening")
        elif age < 0:
            when = f"posted {role.posted}"
        else:
            when = f"posted {role.posted} ({_ago(age)})"
    return f"  - {name}: {where}, {when}"


def header(seen: date) -> str:
    return (f"- Hiring: open roles on their own job pages, as read on {seen.isoformat()} "
            "(a posting can be filled since). Use at most ONE, by the title they posted, "
            "as a posting you saw. Never guess pay, headcount or why the seat is open:")


async def hiring_facts(state, company_id: str, keywords=(), today: date | None = None) -> list[str]:
    """Fact lines for the writer's prompt, or [] when no open role is known.

    ``keywords`` are the roles that count (``role_keywords(config.icp)``).
    A failed read is just "nothing known", never a reason not to write.
    """
    if not company_id or state is None:
        return []
    lookup = getattr(state, "get_observations", None)
    if lookup is None:
        return []
    try:
        rows = await lookup(company_id=company_id, limit=1000)
    except Exception:
        return []
    today = today or _today()
    roles, seen = current_roles(rows or [], keywords, today)
    if not roles or seen is None:
        return []
    return [header(seen)] + [_line(r, today) for r in roles]
