"""Suppressions: addresses and domains never emailed, whoever asks."""

from datetime import UTC, datetime

import pytest

from rflow.integrations.mail_provider import InboundMessage
from tests.test_outbox_native import (
    FakeProvider,
    make_handler,
    make_sender,
    seed_campaign,
    seed_prospect,
    state,  # noqa: F401
)


def _now_iso():
    return datetime.now(UTC).replace(tzinfo=None).isoformat()


@pytest.mark.asyncio
async def test_add_and_match_address_and_domain(state):
    assert await state.add_suppression("address", " Contact1@Example.test ", "opted_out", "reply")
    assert not await state.add_suppression("address", "contact1@example.test", "opted_out")  # once
    assert await state.add_suppression("domain", "www.Blocked.example.test", "manual")
    assert await state.is_suppressed("CONTACT1@example.test") == "opted_out"
    assert await state.is_suppressed("contact2@blocked.example.test") == "manual"
    assert await state.is_suppressed("contact3@example.test") is None
    found = await state.suppressed_among(["contact1@example.test", "contact2@blocked.example.test", "x@other.test"])
    assert found == {"contact1@example.test": "opted_out", "contact2@blocked.example.test": "manual"}
    rows = await state.list_suppressions()
    assert {(r["kind"], r["value"]) for r in rows} == {("address", "contact1@example.test"),
                                                        ("domain", "blocked.example.test")}


@pytest.mark.asyncio
async def test_domain_suppression_matches_every_address(state):
    await state.add_suppression("domain", "example.test")
    emails = [f"contact{i}@example.test" for i in range(700)]  # more than one query chunk
    assert len(await state.suppressed_among(emails)) == 700


@pytest.mark.asyncio
async def test_bad_input_refused(state):
    for kind, value in (("address", "not-an-email"), ("phone", "x"), ("address", "")):
        with pytest.raises(ValueError):
            await state.add_suppression(kind, value)


@pytest.mark.asyncio
async def test_opt_out_reply_suppresses_address(state):
    pid = await seed_prospect(state, status="contacted")
    recipient = (await state.get_prospect(pid)).email
    queued = await state.add_outbox_item(prospect_id=pid, to_email=recipient, subject="s", body="b",
                                         send_at=_now_iso(), status="approved", campaign_id="c1", step=2)
    provider = FakeProvider()
    provider.inbound = [InboundMessage(provider_id="in1", from_email=recipient,
                                       subject="Re: hello", body="Please remove me from your list.")]
    await make_handler(state, provider, intent="unsubscribe")._run_native()
    assert await state.is_suppressed(recipient) == "opted_out"
    assert (await state.get_outbox_item(queued))["status"] == "cancelled"


@pytest.mark.asyncio
async def test_bounce_suppresses_address(state):
    pid = await seed_prospect(state, status="contacted")
    recipient = (await state.get_prospect(pid)).email
    item = await state.add_outbox_item(prospect_id=pid, to_email=recipient, subject="s", body="b",
                                       send_at=_now_iso(), status="approved", campaign_id="c1", step=1)
    await state.update_outbox_item(item, status="sent", message_id="<m1@x>", sent_at=_now_iso())
    provider = FakeProvider()
    provider.inbound = [InboundMessage(provider_id="b1", from_email="contact4@example.test",
                                       subject="Delivery Status Notification (Failure)", body="bounced",
                                       in_reply_to="<m1@x>", is_bounce=True)]
    await make_handler(state, provider)._run_native()
    assert await state.is_suppressed(recipient) == "bounced"


@pytest.mark.asyncio
async def test_sender_never_stages_or_sends_suppressed(state):
    pid = await seed_prospect(state)
    await seed_campaign(state, [pid])
    await state.add_suppression("domain", "example.test", "manual")
    sender = make_sender(state, FakeProvider(), require_approval=False)
    await sender._run_native()
    assert await state.get_outbox(status="pending_review") == []
    assert await state.get_outbox(status="approved") == []
    # Already queued before the suppression: cancelled at send time, never sent.
    pid2 = await seed_prospect(state, email="contact5@example.test")
    item = await state.add_outbox_item(prospect_id=pid2, to_email="contact5@example.test", subject="hello there",
                                       body="A short, plain note. Question?", send_at=_now_iso(),
                                       status="approved", kind="reply")
    await state.add_suppression("address", "contact5@example.test", "complaint")
    await sender._run_native()
    assert sender.provider.sent == []
    row = await state.get_outbox_item(item)
    assert row["status"] == "cancelled" and "suppressed" in (row.get("error") or "")


@pytest.mark.asyncio
async def test_domain_given_as_a_url_or_address_is_normalised(state):
    assert await state.add_suppression("domain", "https://www.Example.test/contact?x=1")
    assert [r["value"] for r in await state.list_suppressions()] == ["example.test"]
    assert not await state.add_suppression("domain", "contact1@example.test")  # the same domain
    with pytest.raises(ValueError):
        await state.add_suppression("domain", "https:///")


@pytest.mark.asyncio
async def test_a_suppressed_domain_covers_its_subdomains(state):
    await state.add_suppression("domain", "example.test")
    assert await state.is_suppressed("contact6@sub.example.test") == "manual"
    assert await state.is_suppressed("contact7@other.test") is None


def test_cli_lists_adds_and_removes(tmp_path, monkeypatch, capsys):
    from types import SimpleNamespace

    from rflow import cli
    db = str(tmp_path / "cli.db")
    monkeypatch.setattr("rflow.state.DB_PATH", db)
    assert cli.cmd_suppressions(SimpleNamespace(suppression_action="add", value="www.Example.test")) is None
    assert "Suppressed: example.test (domain)" in capsys.readouterr().out
    assert cli.cmd_suppressions(SimpleNamespace(suppression_action="list", value="")) is None
    listed = capsys.readouterr().out
    sid = listed.split()[0]
    assert "example.test" in listed
    with pytest.raises(SystemExit) as exc:
        cli.cmd_suppressions(SimpleNamespace(suppression_action="remove", value=sid))
    assert exc.value.code == 1
    assert "permanent" in capsys.readouterr().out
    assert cli.cmd_suppressions(SimpleNamespace(suppression_action="list", value="")) is None
    assert "example.test" in capsys.readouterr().out


def test_cli_exits_nonzero_on_a_bad_value(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from rflow import cli
    monkeypatch.setattr("rflow.state.DB_PATH", str(tmp_path / "cli.db"))
    with pytest.raises(SystemExit) as e:
        cli.cmd_suppressions(SimpleNamespace(suppression_action="add", value="not an address"))
    assert e.value.code == 1


@pytest.mark.asyncio
async def test_undoing_an_opt_out_cannot_lift_its_suppression(state):
    pid = await seed_prospect(state, status="opted_out")
    recipient = (await state.get_prospect(pid)).email
    await state.add_suppression("address", recipient, "opted_out", "reply")
    await state.add_suppression("domain", "blocked.example.test", "manual")
    with pytest.raises(PermissionError, match="active opt-out suppression is permanent"):
        await state.undo_opt_out(pid)
    assert (await state.get_prospect(pid)).status == "opted_out"
    assert await state.is_suppressed(recipient) == "opted_out"
    assert await state.is_suppressed("contact8@blocked.example.test") == "manual"


@pytest.mark.asyncio
async def test_undoing_an_opt_out_keeps_a_bounce(state):
    pid = await seed_prospect(state, status="opted_out")
    await state.add_suppression("address", "contact3@example.test", "bounced", "bounce")
    assert await state.undo_opt_out(pid)
    assert await state.is_suppressed("contact3@example.test") == "bounced"
