"""hiring_facts: the roles a company is hiring for reach the writer.

Profiling recorded open roles (HIRING_ROLE) from the job board a company's
site links to, or from its careers page, but the writer's prompt never
carried them, so a first email to a company with two open office manager
postings mentioned neither. Companies and people here are invented.
"""

from datetime import date, timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio

from sellbird.agents.writer import Writer
from sellbird.collectors.ats import Posting
from sellbird.config import ComplianceConfig
from sellbird.hiring_facts import (
    MAX_ROLES, MAX_SIGHTING_DAYS, careers_role, header, hiring_facts,
)
from sellbird.models.company import Company
from sellbird.models.prospect import Prospect
from sellbird.signals import seed_signal_catalog
from sellbird.state import StateManager

TODAY = date(2026, 12, 3)
SEEN = "2026-12-01 09:00:00"
KEYWORDS = ["office manager", "dispatcher", "customer service representative",
            "call center representative"]
LEVER = "https://jobs.lever.co/exampleroofing"
CAREERS = "https://roofing.example/careers"


@pytest_asyncio.fixture
async def state(tmp_path):
    s = StateManager(str(tmp_path / "h.db"))
    await s.init_db()
    await seed_signal_catalog(s)
    return s


async def company(state, name="Example Roofing"):
    return await state.add_company(Company(name=name, domain="roofing.example"))


def posting(title, department="", location="", posted=""):
    """A board role's text, exactly as profiling stores it."""
    return Posting(title=title, department=department, location=location, posted=posted).summary()


async def sighting(state, cid, texts, *, url=LEVER, run="r1", at=SEEN, closed=False):
    """One profile pass's HIRING_ROLE rows for the company."""
    if closed:
        await state.add_observation("HIRING_ROLE", company_id=cid, collector="profile",
                                    value_num=0, evidence_url=url, run_id=run, observed_at=at)
    for text in texts:
        await state.add_observation("HIRING_ROLE", company_id=cid, collector="profile",
                                    value_text=text, evidence_url=url, run_id=run, observed_at=at)


async def facts_for(state, cid, keywords=KEYWORDS):
    return await hiring_facts(state, cid, keywords, today=TODAY)


# ── roles from the job board their site links to ──


@pytest.mark.asyncio
async def test_a_board_role_is_a_fact_with_place_date_and_board(state):
    cid = await company(state)
    await sighting(state, cid, [posting("Office Manager", "Operations", "Exampleville, TS",
                                        "2026-11-12")])
    assert await facts_for(state, cid) == [
        header(date(2026, 12, 1)),
        "  - Office Manager · Operations · Exampleville, TS: on the Lever job board their "
        "website links to, posted 2026-11-12 (about 3 weeks ago)",
    ]


def test_the_header_says_it_is_hiring_and_how_to_use_it():
    text = header(TODAY)
    assert text.startswith("- Hiring:") and "2026-12-03" in text
    assert "at most ONE" in text and "can be filled" in text
    assert "Never guess pay, headcount" in text


@pytest.mark.asyncio
async def test_a_board_that_lists_no_matching_role_means_not_hiring(state):
    cid = await company(state)
    await sighting(state, cid, [], closed=True)
    assert await facts_for(state, cid) == []


@pytest.mark.asyncio
async def test_only_the_latest_sighting_counts(state):
    # Read twice: the dispatcher posting is gone the second time, so it was
    # filled or taken down, and the older row is history.
    cid = await company(state)
    await sighting(state, cid, [posting("Office Manager", posted="2026-11-02"),
                                posting("Dispatcher", posted="2026-11-05")],
                   run="r1", at="2026-11-10 09:00:00")
    await sighting(state, cid, [posting("Office Manager", posted="2026-11-02")],
                   run="r2", at=SEEN)
    text = "\n".join(await facts_for(state, cid))
    assert "Office Manager" in text and "Dispatcher" not in text


@pytest.mark.asyncio
async def test_a_board_that_closed_every_role_since_says_nothing(state):
    cid = await company(state)
    await sighting(state, cid, [posting("Dispatcher", posted="2026-10-01")],
                   run="r1", at="2026-10-05 09:00:00")
    await sighting(state, cid, [], run="r2", at=SEEN, closed=True)
    assert await facts_for(state, cid) == []


@pytest.mark.asyncio
async def test_a_later_profile_pass_that_did_not_see_the_roles_closes_them(state):
    cid = await company(state)
    await sighting(state, cid, ["Dispatcher"], url=CAREERS, run="r1", at="2026-09-01 09:00:00")
    # A search ranking it later is not a read of the site...
    await state.add_observation("SERP_RANK", company_id=cid, collector="discover",
                                value_num=4, value_text="roofer", observed_at="2026-11-20 09:00:00")
    assert await facts_for(state, cid)
    # ...but a profile pass that read it and found no role is.
    await state.add_observation("TECH_STACK", company_id=cid, collector="profile",
                                value_text="WordPress", run_id="r2",
                                observed_at="2026-11-30 09:00:00")
    assert await facts_for(state, cid) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("days, shown", [(MAX_SIGHTING_DAYS, True), (MAX_SIGHTING_DAYS + 1, False)])
async def test_a_sighting_not_refreshed_for_months_is_not_used(state, days, shown):
    cid = await company(state)
    at = f"{(TODAY - timedelta(days=days)).isoformat()} 12:00:00"
    await sighting(state, cid, [posting("Dispatcher", posted="2026-07-01")], at=at)
    assert bool(await facts_for(state, cid)) is shown


@pytest.mark.asyncio
async def test_rows_without_a_run_are_grouped_by_when_they_were_read(state):
    cid = await company(state)
    await sighting(state, cid, [posting("Dispatcher")], run="", at="2026-11-01 09:00:00")
    await sighting(state, cid, [posting("Office Manager")], run="", at="2026-12-01 09:00:00")
    await sighting(state, cid, [posting("Call Center Representative")], run="",
                   at="2026-12-01 09:00:01")
    text = "\n".join(await facts_for(state, cid))
    assert "Office Manager" in text and "Call Center Representative" in text
    assert "Dispatcher" not in text


@pytest.mark.asyncio
async def test_board_roles_come_newest_first_and_at_most_a_few(state):
    cid = await company(state)
    await sighting(state, cid, [
        posting("Office Manager", location="Exampleville, TS", posted="2026-10-01"),
        posting("Dispatcher", posted="2026-11-20"),
        posting("Customer Service Representative"),
        posting("Call Center Representative", posted="2026-11-01"),
        posting("Office Manager", location="Testtown, TS", posted="2026-11-25"),
    ])
    facts = await facts_for(state, cid)
    assert len(facts) == 1 + MAX_ROLES == 4
    assert [line.split(":")[0].strip(" -") for line in facts[1:]] == [
        "Office Manager · Testtown, TS", "Dispatcher", "Call Center Representative"]


@pytest.mark.asyncio
async def test_a_board_role_outside_the_roles_that_count_is_left_out(state):
    # The keywords changed since the board was read: a growth role no longer
    # means anything to this seller.
    cid = await company(state)
    await sighting(state, cid, [posting("Head of Growth", posted="2026-11-20"),
                                posting("Dispatcher", posted="2026-11-21")])
    text = "\n".join(await facts_for(state, cid))
    assert "Dispatcher" in text and "Head of Growth" not in text
    assert "Head of Growth" in "\n".join(await facts_for(state, cid, keywords=[]))


@pytest.mark.asyncio
async def test_the_same_role_twice_is_one_line(state):
    cid = await company(state)
    role = posting("Dispatcher", location="Exampleville, TS", posted="2026-11-20")
    await sighting(state, cid, [role, role])
    assert len(await facts_for(state, cid)) == 2


@pytest.mark.asyncio
async def test_a_branch_named_like_its_town_is_said_once(state):
    cid = await company(state)
    await sighting(state, cid, [posting("Office Manager (Exampleville, TS)", "Exampleville",
                                        "Exampleville, Testland", "2026-11-30")])
    line = (await facts_for(state, cid))[1]
    assert line.startswith("  - Office Manager (Exampleville, TS) · Exampleville, Testland: ")


@pytest.mark.asyncio
async def test_an_old_posting_is_flagged_and_an_undated_one_is_never_new(state):
    cid = await company(state)
    old = (TODAY - timedelta(days=100)).isoformat()
    await sighting(state, cid, [posting("Dispatcher", posted=old), posting("Office Manager")])
    old_line, undated = (await facts_for(state, cid))[1:]
    assert f"posted {old}, about 3 months ago: it may be filled or always open" in old_line
    assert "not a new opening" in old_line
    assert undated.endswith("no posting date, so don't call it new")


@pytest.mark.asyncio
async def test_a_greenhouse_posting_on_their_own_site_is_still_a_board_role(state):
    cid = await company(state)
    own = "https://roofing.example/careers?gh_jid=1234"
    await sighting(state, cid, [posting("Dispatcher", posted="2026-11-30")], url=own)
    assert "on the job board their website links to" in (await facts_for(state, cid))[1]
    # The count profiling recorded in the same pass names the board.
    await state.add_observation("OPEN_ROLES", company_id=cid, collector="profile", value_num=6,
                                value_text="Greenhouse", evidence_url=own, run_id="r1",
                                observed_at=SEEN)
    assert "on the Greenhouse job board" in (await facts_for(state, cid))[1]


# ── lines read off the careers page ──


@pytest.mark.parametrize("text, title", [
    ("Customer Service Representative", "Customer Service Representative"),
    ("Now Hiring: Dispatcher", "Dispatcher"),
    ("We're hiring Dispatchers!", "Dispatchers"),
    ("Office Manager - Exampleville, TS", "Office Manager"),
    ("Office Manager Wanted", "Office Manager"),
    ("Join our team as a Dispatcher", "Dispatcher"),
    ("Call Center Representative (Part Time)", "Call Center Representative"),
    ("Customer Service &amp; Dispatch Representative", "Customer Service & Dispatch Representative"),
    ("Bilingual Customer Service Representative II", "Bilingual Customer Service Representative II"),
])
def test_a_careers_page_line_that_names_a_role_gives_its_title(text, title):
    assert careers_role(text, KEYWORDS) == title


@pytest.mark.parametrize("text", [
    "Apply Now", "APPLY HERE", "Contact Our Hiring Team", "Now Hiring!", "Hiring Process",
    "- Pat, Office Manager", "- Office Manager", "Pat Doe, Office Manager", "My Office Manager",
    "Meet Our Office Manager", "Read Office Manager 2.0", "Are you our next Dispatcher?",
    "Sales or customer service experience is a plus (not required)",
    "Contact a Customer Service Representative", "HVAC Service Technician",
])
def test_buttons_credits_sentences_and_other_roles_are_not_titles(text):
    assert careers_role(text, KEYWORDS) == ""


def test_without_roles_to_match_no_careers_line_counts():
    assert careers_role("Office Manager", []) == ""
    assert careers_role("Office Manager", ["office manager"]) == "Office Manager"


@pytest.mark.asyncio
async def test_a_careers_page_role_is_a_fact_that_says_where_it_came_from(state):
    cid = await company(state)
    await sighting(state, cid, ["Apply Now", "Now Hiring: Dispatcher"], url=CAREERS)
    assert (await facts_for(state, cid))[1:] == [
        "  - Dispatcher: named on their careers page, no posting date, so don't call it new"]


@pytest.mark.asyncio
async def test_a_careers_page_of_buttons_and_credits_gives_nothing(state):
    cid = await company(state)
    await sighting(state, cid, ["Apply Now", "Contact Our Hiring Team", "- Pat, Office Manager"],
                   url=CAREERS)
    assert await facts_for(state, cid) == []
    assert await facts_for(state, cid, keywords=[]) == []


# ── nothing known, or a failed read, is never a reason not to write ──


@pytest.mark.asyncio
async def test_unknown_company_or_no_state_gives_nothing(state):
    assert await hiring_facts(state, "", KEYWORDS) == []
    assert await hiring_facts(None, "abc", KEYWORDS) == []
    assert await hiring_facts(state, "no-such-company", KEYWORDS) == []


@pytest.mark.asyncio
async def test_a_failed_read_gives_nothing():
    class Broken:
        async def get_observations(self, **kw):
            raise RuntimeError("db locked")

    assert await hiring_facts(Broken(), "abc", KEYWORDS) == []


# ── it reaches the writer ──


PLAYBOOK = """# Playbook

## The core rule
One signal.

### Hiring signal (they're hiring for a relevant role)
Talk about the workload behind the hire.

### Tech-stack signal (a tool detected on their site)
Tools.
"""


class RecordingBrain:
    def __init__(self, reply=None):
        self.prompts = []
        self.reply = reply if reply is not None else {"subject": "hi", "body": "Hi"}

    def load_skills_for_agent(self, name):
        return ""

    def load_prompt(self, name, **kw):
        return "prompt"

    def load_skill(self, name):
        return PLAYBOOK if name == "signal_playbook" else ""

    async def think_json(self, prompt, **kw):
        self.prompts.append(prompt)
        return self.reply


def writer(brain, state, site_facts=True):
    config = SimpleNamespace(
        channels=SimpleNamespace(email=SimpleNamespace(provider="gmail", require_approval=True)),
        product=SimpleNamespace(name="P", description="D", key_benefits=[], pricing=""),
        persona=SimpleNamespace(name="S", company="C", role="R", tone="t"),
        writer=SimpleNamespace(humanizer=False, email_rules="", site_facts=site_facts),
        compliance=ComplianceConfig(),
        icp=SimpleNamespace(hiring_signals=["Office Manager", "Dispatcher"], titles=["Owner"]),
    )
    w = Writer(brain, state, config)
    w.skills = ""
    w.email_rules = ""
    return w


async def person(state, cid, n=1):
    pid = await state.add_prospect(Prospect(
        first_name=f"Pat{n}", last_name="Doe", title="Owner", company=f"Example Roofing {n}",
        industry="Roofing", email=f"pat{n}@roofing{n}.example", email_status="verified",
        company_id=cid))
    return await state.get_prospect(pid)


async def fresh_board_role(state, cid, title="Office Manager"):
    """A role read just now, posted ten days ago."""
    posted = (date.today() - timedelta(days=10)).isoformat()
    await state.add_observation("HIRING_ROLE", company_id=cid, collector="profile",
                                value_text=posting(title, "Operations", "Exampleville, TS", posted),
                                evidence_url=LEVER + "/abc", run_id="r9")


@pytest.mark.asyncio
async def test_the_roles_are_in_the_first_email_facts_even_with_site_facts_off(state):
    cid = await company(state)
    await fresh_board_role(state, cid)
    await state.add_observation("NO_SCHEMA_MARKUP", company_id=cid, collector="profile",
                                value_num=1, run_id="r9")
    brain = RecordingBrain()
    await writer(brain, state, site_facts=False)._write_personal_email(await person(state, cid))
    prompt = brain.prompts[0]
    facts = prompt.split("FACTS:", 1)[1].split("Requirements:", 1)[0]
    assert "- Hiring: open roles on their own job pages, as read on " in facts
    assert "  - Office Manager · Operations · Exampleville, TS: on the Lever job board" in facts
    assert "Site checks" not in prompt          # writer.site_facts: false still holds
    # The playbook's hiring section comes with it.
    assert "### Hiring signal" in prompt and "### Tech-stack signal" not in prompt


@pytest.mark.asyncio
async def test_a_careers_page_of_noise_adds_nothing_to_the_prompt(state):
    cid = await company(state)
    for text in ("Apply Now", "Contact Our Hiring Team"):
        await state.add_observation("HIRING_ROLE", company_id=cid, collector="profile",
                                    value_text=text, evidence_url=CAREERS, run_id="r9")
    brain = RecordingBrain()
    await writer(brain, state)._write_personal_email(await person(state, cid))
    assert "- Hiring:" not in brain.prompts[0]
    assert "Apply Now" not in brain.prompts[0]


@pytest.mark.asyncio
async def test_an_open_role_is_something_to_write_about(state):
    from tests.test_writer_require_tip import config
    from tests.test_writer_retry import GOOD, FakeBrain

    cid = await company(state)
    await fresh_board_role(state, cid)
    pid = (await person(state, cid)).id
    bare = (await person(state, "", n=2)).id
    await Writer(FakeBrain(reply=GOOD), state, config(require_tip=True), None).run()
    assert (await state.get_prospect(pid)).status == "queued"
    assert (await state.get_prospect(bare)).status == "no_tip"


@pytest.mark.asyncio
async def test_one_companys_role_never_reaches_the_shared_template(state):
    hiring = await company(state)
    await fresh_board_role(state, hiring, title="Dispatcher")
    quiet = await company(state, name="Example Gutters")
    brain = RecordingBrain(reply=[{"step": 1, "subject": "quick one",
                                   "body": "Hi {{first_name}}, who answers at {{company}}?",
                                   "delay_days": 0}])
    w = writer(brain, state)
    await w._write_sequence([await person(state, hiring, 1), await person(state, quiet, 2)])
    assert "Dispatcher" not in brain.prompts[0]
