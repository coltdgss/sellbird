"""The Outbox doesn't show a clock time for a follow-up that waits on the step
before it.

The sender holds a follow-up until the previous step has gone out and the
sequence's delay has passed, so the planned send_at of a follow-up queued
behind an unsent step means nothing yet; it can even fall before that step.
The Outbox says "3 days after step 1" for those instead.
"""

import asyncio
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import sellbird.dashboard as dash
from sellbird.models.campaign import Campaign, EmailStep
from sellbird.models.prospect import Prospect
from sellbird.state import StateManager


@pytest.fixture
def client(monkeypatch):
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "sellbird.db"
        monkeypatch.setattr(dash, "DB_PATH", db)
        monkeypatch.setattr(dash, "WEB_DIR", Path(__file__).resolve().parent.parent / "sellbird" / "web")
        dash.token_store.configure(Path(tmp) / "data" / "dashboard-token")
        token = dash.token_store.get()
        with TestClient(dash.app, base_url="http://127.0.0.1:5555",
                        headers={"Authorization": f"Bearer {token}"}) as c:
            c.db_path = db
            yield c


async def _seed(db_path):
    state = StateManager(str(db_path))
    await state.init_db()
    waiting = await state.add_prospect(Prospect(email="ana@waiting.example", company="Waiting Co"))
    started = await state.add_prospect(Prospect(email="ben@started.example", company="Started Co"))
    campaign_id = await state.add_campaign(Campaign(
        id="", name="trades-outreach", channel="email", status="active",
        prospect_ids=[waiting, started],
        sequence=[EmailStep(step=1, subject="a", body="a"),
                  EmailStep(step=2, subject="b", body="b", delay_days=3),
                  EmailStep(step=3, subject="c", body="c", delay_days=4)]))

    async def item(prospect_id, to, step, send_at, status):
        return await state.add_outbox_item(
            prospect_id=prospect_id, to_email=to, subject=f"step {step}", body="Hi",
            send_at=send_at, status=status, campaign_id=campaign_id, step=step)

    # Nothing sent yet to Waiting Co, and step 2's planned time is before step 1's.
    await item(waiting, "ana@waiting.example", 1, "2026-03-02T08:15:00", "approved")
    await item(waiting, "ana@waiting.example", 2, "2026-03-02T08:14:00", "approved")
    await item(waiting, "ana@waiting.example", 3, "2026-03-02T08:13:00", "pending_review")
    # Started Co already had step 1.
    await item(started, "ben@started.example", 1, "2026-02-26T08:00:00", "sent")
    await item(started, "ben@started.example", 2, "2026-03-02T08:20:00", "approved")


def _by(rows):
    return {(r["to_email"], r["step"]): r for r in rows}


def test_a_follow_up_behind_an_unsent_step_says_when_relative_to_it(client):
    asyncio.run(_seed(client.db_path))
    data = client.get("/api/outbox").json()
    approved, pending = _by(data["approved"]), _by(data["pending"])

    step2 = approved[("ana@waiting.example", 2)]
    assert (step2["after_step"], step2["after_days"]) == (1, 3)
    step3 = pending[("ana@waiting.example", 3)]
    assert (step3["after_step"], step3["after_days"]) == (2, 4)


def test_first_steps_and_follow_ups_whose_step_went_out_keep_their_time(client):
    asyncio.run(_seed(client.db_path))
    approved = _by(client.get("/api/outbox").json()["approved"])

    assert "after_step" not in approved[("ana@waiting.example", 1)]
    assert "after_step" not in approved[("ben@started.example", 2)]
    assert approved[("ben@started.example", 2)]["send_at"] == "2026-03-02T08:20:00"


def test_the_outbox_page_renders_the_wait_instead_of_a_time():
    js = (Path(__file__).resolve().parent.parent / "sellbird" / "web" / "app.js").read_text()
    assert "function sendsWhen(r)" in js
    assert "escHtml(sendsWhen(r))" in js and "escHtml(sendsWhen(it))" in js
    assert "' after step ' + r.after_step" in js
