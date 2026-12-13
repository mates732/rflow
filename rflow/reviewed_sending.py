"""Opt-in reviewed content and atomic per-kind limits, using existing settings."""

import hashlib
import json
import re
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import aiosqlite

from rflow import outreach
from rflow.communication_previews import czech_workday, followup_due, has_inbound_since

ATTEMPT = "reviewed_send:attempt:"
APPROVAL = "reviewed_send:approval:"
UNIQUE = "reviewed_send:unique:"
FIELDS = ("prospect_id", "to_email", "subject", "body", "kind", "step",
          "campaign_id", "conversation_id", "thread_ref", "in_reply_to")


def enabled(config):
    return outreach.enabled(config) and config.compliance.czech_outreach.reviewed_sending.enabled


def category(item):
    if item["kind"] == "reply":
        return "reply"
    if item["kind"] == "sequence" and int(item["step"]) == 1:
        return "initial"
    if item["kind"] == "sequence" and int(item["step"]) == 2:
        return "followup"
    raise ValueError("Only initial outreach, one follow-up and conversation replies are permitted")


def digest(item):
    return hashlib.sha256(json.dumps({k: item.get(k, "") for k in FIELDS},
                                    sort_keys=True).encode()).hexdigest()


async def _records(db):
    rows = await (await db.execute(
        "SELECT value FROM settings WHERE key LIKE ?", (ATTEMPT + "%",))).fetchall()
    return [json.loads(row[0]) for row in rows]


async def _legacy_count(db, day):
    from rflow.state import HAND_SENT_REASON, MAYBE_SENT_PREFIX
    legacy = (await (await db.execute(
        "SELECT COUNT(*) FROM outreach_send_attempts WHERE day=? AND outbox_id NOT IN "
        "(SELECT substr(key,?) FROM settings WHERE key LIKE ?)",
        (day, len(ATTEMPT) + 1, ATTEMPT + "%"))).fetchone())[0]
    old = (await (await db.execute(
        "SELECT COUNT(*) FROM outbox o WHERE NOT EXISTS "
        "(SELECT 1 FROM outreach_send_attempts a WHERE a.outbox_id=o.id) "
        "AND NOT EXISTS (SELECT 1 FROM settings s WHERE s.key=?||o.id) "
        "AND (o.status='sent' OR o.error LIKE ? OR o.error=?) AND "
        "(date(COALESCE(o.sent_at,o.updated_at)) IS NULL OR "
        "date(COALESCE(o.sent_at,o.updated_at)) BETWEEN date(?,'-1 day') AND date(?,'+1 day'))",
        (ATTEMPT, MAYBE_SENT_PREFIX + "%", HAND_SENT_REASON, day, day)
    )).fetchone())[0]
    return legacy + old


async def _limits(db, config, now):
    policy = config.compliance.czech_outreach.reviewed_sending
    today = now.astimezone(ZoneInfo("Europe/Prague")).date()
    records = [r for r in await _records(db) if r["config_digest"] == outreach.config_digest(config)]
    days = sorted({r["day"] for r in records if r["day"] < today.isoformat()})
    successes = 0
    for day in days:
        at = datetime.fromisoformat(day).date()
        if not czech_workday(at):
            continue
        daily = await (await db.execute(
            "SELECT value FROM settings WHERE key=?", ("daily_outreach:" + day,))).fetchone()
        if daily:
            workflow = json.loads(daily[0])
            if workflow.get("errors") or workflow["status"] != "completed":
                continue
        rows = [r for r in records if r["day"] == day]
        target = policy.initial_daily_limits[min(successes, len(policy.initial_daily_limits) - 1)]
        if any(r["status"] != "sent" for r in rows):
            continue
        initial = [r for r in rows if r["category"] == "initial"]
        if len(initial) < target:
            continue
        # Late bounces invalidate evidence of a healthy day; no guessed delivery success.
        unhealthy = False
        for r in rows:
            bad = await (await db.execute(
                "SELECT 1 FROM outbox o JOIN prospects p ON p.id=o.prospect_id "
                "WHERE o.id=? AND (o.status!='sent' OR p.email_status='invalid' "
                "OR p.status='bounced')", (r["item_id"],))).fetchone()
            unhealthy |= bad is not None
        start = datetime.fromisoformat(day).replace(tzinfo=ZoneInfo("Europe/Prague"))
        from datetime import timedelta
        bounds = tuple(t.astimezone(UTC).replace(tzinfo=None).isoformat()
                       for t in (start, start + timedelta(days=1)))
        bad = await (await db.execute(
            "SELECT 1 FROM outbox WHERE status='failed' AND datetime(updated_at)>=datetime(?) "
            "AND datetime(updated_at)<datetime(?) UNION ALL "
            "SELECT 1 FROM suppressions WHERE reason LIKE '%bounce%' "
            "AND datetime(created_at)>=datetime(?) AND datetime(created_at)<datetime(?) LIMIT 1",
            bounds + bounds)).fetchone()
        if not unhealthy and bad is None:
            successes += 1
    initial_cap = policy.initial_daily_limits[min(successes, len(policy.initial_daily_limits) - 1)]
    warmup_cap = config.channels.email.warmup.daily_cap(initial_cap + policy.followup_daily_limit, today)
    return {"initial": initial_cap,
            "followup": policy.followup_daily_limit, "reply": policy.reply_daily_limit,
            "successful_workdays": successes, "warmup_cold_limit": warmup_cap}


async def status(state, config, now=None):
    now = now or datetime.now(UTC)
    async with state._connect() as db:
        limits = await _limits(db, config, now)
        day = now.astimezone(ZoneInfo("Europe/Prague")).date().isoformat()
        records = await _records(db)
    counts = {kind: sum(r["day"] == day and r["category"] == kind for r in records)
              for kind in ("initial", "followup", "reply")}
    return {"enabled": enabled(config), "day": day, "limits": limits, "attempts": counts}


async def context_problem(state, item, prospect, approval, now=None):
    now = now or datetime.now(UTC)
    kind = category(item)
    if item["to_email"] != prospect.email or item["prospect_id"] != prospect.id:
        return "recipient identity changed"
    if kind == "initial":
        return ""
    if approval is None:
        return "non-initial messages require explicit content review"
    if kind == "reply":
        convo = await state.get_conversation(item["conversation_id"])
        if (not convo or convo.prospect_id != prospect.id or convo.channel != "email"
                or convo.status == "closed" or convo.stage in ("closed_lost", "closed_won")
                or not convo.thread or convo.thread[-1].sender != "prospect"
                or convo.intent in ("not_interested", "ooo", "wrong_person")):
            return "reply conversation is missing, stopped or already answered"
        from rflow.agents.handler import _opt_out_reason
        if any(_opt_out_reason(m.content, m.content) for m in convo.thread if m.sender == "prospect"):
            return "conversation includes a refusal"
        context = hashlib.sha256(convo.thread_json().encode()).hexdigest()
        if context != approval["context_digest"] or convo.campaign_id != item["campaign_id"]:
            return "reply context or campaign changed since review"
        return ""
    parent = await state.get_outbox_item(approval["parent_id"])
    if (not parent or parent["status"] != "sent" or parent["step"] != 1
            or parent["kind"] != "sequence" or parent["prospect_id"] != prospect.id
            or parent["to_email"] != prospect.email or parent["campaign_id"] != item["campaign_id"]
            or not parent["sent_at"]):
        return "follow-up lacks the exact successfully sent first message"
    if digest(parent) != approval["context_digest"]:
        return "original message changed since follow-up review"
    if now < followup_due(datetime.fromisoformat(parent["sent_at"])):
        return "four Czech working days have not elapsed"
    if (prospect.status in {
            "replied", "opted_out", "unsubscribed", "bounced", "lost", "meeting", "closed",
        } or prospect.email_status == "invalid"):
        return "prospect was stopped or is no longer sendable"
    if await state.is_suppressed(prospect.email):
        return "recipient is suppressed"
    if await has_inbound_since(state, prospect.email, parent["sent_at"]):
        return "recipient mailbox has an inbound message"
    if await state.colleague_who_replied(prospect.id):
        return "company already replied"
    async with state._connect() as db:
        rows = await (await db.execute(
            "SELECT c.thread_json FROM conversations c JOIN prospects p ON p.id=c.prospect_id "
            "WHERE p.company_id=?", (prospect.company_id,))).fetchall()
        if any(any(m["sender"] == "prospect" for m in json.loads(row[0])) for row in rows):
            return "company has an inbound message"
        row = await (await db.execute(
            "SELECT 1 FROM outbox o JOIN prospects p ON p.id=o.prospect_id "
            "WHERE p.company_id=? AND o.id NOT IN (?,?) AND "
            "o.status IN ('pending_review','approved','sending','sent','failed') LIMIT 1",
            (prospect.company_id, item["id"], parent["id"]))).fetchone()
        if row:
            return "another company message prevents the single follow-up"
    return ""


async def approval_for(state, item):
    raw = await state.get_setting(APPROVAL + item["id"])
    return json.loads(raw) if raw else None


async def content_problem(state, config, item, prospect):
    approval = await approval_for(state, item)
    kind = category(item)
    if approval is None and kind == "initial" and item["subject"] == outreach.SUBJECT and item["body"] == outreach.draft(config, prospect):
            return ""
    if (approval is None or approval["content_digest"] != digest(item)
            or approval["config_digest"] != outreach.config_digest(config)
            or approval["company_id"] != prospect.company_id or not approval["reviewed_by"]
            or not approval["evidence_ref"] or item.get("approved_by") in ("", "autopilot")):
        return "content or identity lacks matching explicit human review"
    return await context_problem(state, item, prospect, approval)


async def approve_content(state, config, item_id, expected_digest, reviewed_by, evidence_ref, parent_id=""):
    """Explicit operator operation; it does not approve the outbox or dispatch."""
    if not enabled(config) or not config.channels.email.require_approval:
        raise ValueError("Reviewed sending mode and human approval are required")
    item = await state.get_outbox_item(item_id)
    if not item or item["status"] != "pending_review" or digest(item) != expected_digest:
        raise ValueError("Review must match the exact pending message")
    prospect = await state.get_prospect(item["prospect_id"])
    if not prospect or item["to_email"] != prospect.email or not reviewed_by.strip() or not evidence_ref.strip():
        raise ValueError("Recipient, reviewer and factual/legal review reference are required")
    kind = category(item)
    context = ""
    if kind == "reply":
        convo = await state.get_conversation(item["conversation_id"])
        if not convo:
            raise ValueError("Reply conversation missing")
        context = hashlib.sha256(convo.thread_json().encode()).hexdigest()
    elif kind == "followup":
        parent = await state.get_outbox_item(parent_id)
        if not parent:
            raise ValueError("Original message missing")
        context = digest(parent)
    approval = {"company_id": prospect.company_id, "content_digest": expected_digest,
                "config_digest": outreach.config_digest(config), "reviewed_by": reviewed_by,
                "evidence_ref": evidence_ref, "context_digest": context, "parent_id": parent_id}
    problem = await context_problem(state, item, prospect, approval)
    if problem:
        raise ValueError(problem)
    async with state._connect() as db:
        await db.execute("BEGIN IMMEDIATE")
        # The digest is checked again under the write lock using a fresh row.
        db.row_factory = aiosqlite.Row
        row = await (await db.execute("SELECT * FROM outbox WHERE id=?", (item_id,))).fetchone()
        if row is None or row["status"] != "pending_review" or digest(dict(row)) != expected_digest:
            raise ValueError("Content changed during review")
        await db.execute("INSERT INTO settings(key,value) VALUES (?,?) "
                         "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                         (APPROVAL + item_id, json.dumps(approval)))
        await db.commit()


async def reserve(state, config, item, prospect):
    """Serializes day caps and recipient/context uniqueness across workers."""
    kind = category(item)
    approval = await approval_for(state, item)
    now = datetime.now(UTC)
    day = now.astimezone(ZoneInfo("Europe/Prague")).date()
    if not czech_workday(day):
        return False
    async with state._connect() as db:
        await db.execute("BEGIN IMMEDIATE")
        paused = await (await db.execute("SELECT value FROM settings WHERE key='sending_paused'")).fetchone()
        if paused and paused[0]:
            return False
        limits = await _limits(db, config, now)
        records = await _records(db)
        legacy = await _legacy_count(db, day.isoformat())
        count = sum(r["day"] == day.isoformat() and r["category"] == kind for r in records)
        if kind == "initial":
            # Old v18 attempts remain company-unique and count conservatively toward the ramp.
            count += legacy
        cap = limits[kind]
        if cap is not None and count >= cap:
            return False
        if kind != "reply":
            cold_count = legacy + sum(r["day"] == day.isoformat() and r["category"] != "reply" for r in records)
            if cold_count >= limits["warmup_cold_limit"]:
                return False
        if kind == "initial":
            if await state._outreach_history(db, prospect.company_id):
                return False
            unique = "initial:" + prospect.company_id
        elif kind == "followup":
            unique = "followup:" + prospect.company_id
        else:
            unique = "reply:" + item["conversation_id"] + ":" + approval["context_digest"]
        existing = await (await db.execute(
            "SELECT 1 FROM settings WHERE key IN (?,?)",
            (UNIQUE + unique, ATTEMPT + item["id"]))).fetchone()
        if existing:
            return False
        if kind == "initial":
            cursor = await db.execute(
                "INSERT OR IGNORE INTO outreach_send_attempts(outbox_id,company_id,day) VALUES (?,?,?)",
                (item["id"], prospect.company_id, day.isoformat()))
            if cursor.rowcount != 1:
                return False
        record = {"item_id": item["id"], "company_id": prospect.company_id, "day": day.isoformat(),
                  "category": kind, "status": "attempted", "content_digest": digest(item),
                  "config_digest": outreach.config_digest(config)}
        await db.execute("INSERT INTO settings(key,value) VALUES (?,?)", (UNIQUE + unique, item["id"]))
        await db.execute("INSERT INTO settings(key,value) VALUES (?,?)",
                         (ATTEMPT + item["id"], json.dumps(record)))
        await db.commit()
        return True


async def consume(state, config, item, prospect):
    async with state._connect() as db:
        await db.execute("BEGIN IMMEDIATE")
        row = await (await db.execute("SELECT value FROM settings WHERE key=?", (ATTEMPT + item["id"],))).fetchone()
        paused = await (await db.execute("SELECT value FROM settings WHERE key='sending_paused'")).fetchone()
        if not row or (paused and paused[0]):
            return False
        record = json.loads(row[0])
        if (record["status"] != "attempted" or record["company_id"] != prospect.company_id
                or record["content_digest"] != digest(item)
                or record["config_digest"] != outreach.config_digest(config)
                or record["day"] != datetime.now(ZoneInfo("Europe/Prague")).date().isoformat()):
            return False
        limits = await _limits(db, config, datetime.now(UTC))
        cap = limits[record["category"]]
        records = await _records(db)
        legacy = await _legacy_count(db, record["day"])
        count = sum(r["day"] == record["day"] and r["category"] == record["category"] for r in records)
        if record["category"] == "initial":
            count += legacy
        if cap is not None and count > cap:
            return False
        if record["category"] != "reply" and legacy + sum(
                r["day"] == record["day"] and r["category"] != "reply" for r in records
        ) > limits["warmup_cold_limit"]:
            return False
        record["status"] = "dispatching"
        await db.execute("UPDATE settings SET value=? WHERE key=?",
                         (json.dumps(record), ATTEMPT + item["id"]))
        await db.commit()
        return True


async def stage_preview(state, config, preview, prospect_id, in_reply_to=""):
    """Stage one explicitly selected private preview; still requires two reviews."""
    manual_acquisition = (
        config.daily_workflow.enabled
        and config.daily_workflow.mode in ("draft", "outreach")
    )
    if not config.channels.email.require_approval and not manual_acquisition:
        raise ValueError("Private draft staging requires manual approval")
    prospect = await state.get_prospect(prospect_id)
    company = await state.get_company(prospect.company_id) if prospect else None
    if (not prospect or not company or preview.get("prospect_id") != prospect.id
            or preview.get("company_id") != company.id or preview.get("company") != company.name
            or preview.get("status") != "draft_review_only" or preview.get("sending_enabled") is not False):
        raise ValueError("Preview identity must match the selected stored company and recipient")
    if preview.get("handoff"):
        raise ValueError("Human takeover must not be automatically staged as a customer reply")
    subject, body = preview.get("subject"), preview.get("body")
    if (not isinstance(subject, str) or not subject.strip() or "\n" in subject or "\r" in subject
            or not isinstance(body, str) or not body.strip() or len(body) > 4000):
        raise ValueError("Preview has invalid subject or body")
    problems = await outreach.draft_problems(state, config, prospect)
    if problems:
        raise ValueError("; ".join(problems))
    kind = preview.get("kind", "initial")
    if kind not in ("initial", "reply", "followup"):
        raise ValueError("Unknown preview kind")
    if kind == "followup" and config.daily_workflow.enabled and config.daily_workflow.mode == "outreach":
        from rflow.operator_center import automation_allowed
        if not enabled(config) or not await automation_allowed(state, "follow_up_automation"):
            raise ValueError("Follow-ups are disabled in acquisition mode until separately approved")
    parent_id, convo_id, campaign_id = "", "", "reviewed:" + prospect.company_id
    send_at = datetime.now(UTC).replace(tzinfo=None).isoformat()
    context_digest = ""
    if kind == "reply":
        convo_id = preview.get("conversation_id", "")
        convo = await state.get_conversation(convo_id)
        if not convo or convo.prospect_id != prospect.id:
            raise ValueError("Reply conversation belongs to another recipient")
        if not in_reply_to or not re.fullmatch(r"<[^<>\s]+@[^<>\s]+>", in_reply_to):
            raise ValueError("Review the exact incoming Message-ID for reply threading")
        campaign_id = convo.campaign_id
        context_digest = hashlib.sha256(convo.thread_json().encode()).hexdigest()
        subject = "Re: " + subject.removeprefix("Re: ")
    elif kind == "followup":
        parent_id = preview.get("original_outbox_id", "")
        parent = await state.get_outbox_item(parent_id)
        if not parent:
            raise ValueError("Original message missing")
        campaign_id = parent["campaign_id"]
        context_digest = digest(parent)
        if not parent.get("message_id"):
            raise ValueError("Original sent Message-ID missing")
        in_reply_to = parent["message_id"]
        send_at = followup_due(datetime.fromisoformat(parent["sent_at"])).astimezone(
            UTC).replace(tzinfo=None).isoformat()
    elif await state.outreach_history_exists(prospect.company_id):
        raise ValueError("Company already contacted")
    item = {"id": "", "prospect_id": prospect.id, "to_email": prospect.email,
            "subject": subject, "body": body, "campaign_id": campaign_id,
            "conversation_id": convo_id, "kind": "reply" if kind == "reply" else "sequence",
            "step": 2 if kind == "followup" else 1, "thread_ref": "", "in_reply_to": in_reply_to}
    problem = await context_problem(state, item, prospect,
                                    {"parent_id": parent_id, "context_digest": context_digest})
    if problem:
        raise ValueError(problem)
    from rflow.gate import pre_send_check
    gate = pre_send_check(
        prospect.email, subject, body, postal_address="",
        do_not_contact=config.compliance.do_not_contact,
    )
    if gate.reasons:
        raise ValueError("; ".join(gate.reasons))
    async with state._connect() as db:
        await db.execute("BEGIN IMMEDIATE")
        # No parallel initial staging for another address at the same company.
        if kind == "initial":
            exists = await (await db.execute(
                "SELECT 1 FROM outbox o JOIN prospects p ON p.id=o.prospect_id "
                "WHERE p.company_id=? AND o.kind='sequence' AND o.step=1 "
                "AND o.status NOT IN ('rejected','cancelled') LIMIT 1", (company.id,))).fetchone()
            if exists:
                raise ValueError("Company already has an initial outreach item")
        elif kind == "reply":
            exists = await (await db.execute(
                "SELECT 1 FROM outbox WHERE conversation_id=? AND "
                "status IN ('pending_review','approved','sending') LIMIT 1", (convo_id,))).fetchone()
            if exists:
                raise ValueError("Conversation already has a queued response")
        else:
            exists = await (await db.execute(
                "SELECT 1 FROM outbox o JOIN prospects p ON p.id=o.prospect_id "
                "WHERE p.company_id=? AND o.kind='sequence' AND o.step>1 "
                "AND o.status NOT IN ('rejected','cancelled') LIMIT 1", (company.id,))).fetchone()
            if exists:
                raise ValueError("Company already has a follow-up")
        from rflow.state import _new_id
        item_id = _new_id()
        await db.execute(
            "INSERT INTO outbox(id,prospect_id,to_email,subject,body,campaign_id,conversation_id,"
            "kind,step,thread_ref,in_reply_to,send_at,status,provider) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (item_id, prospect.id, prospect.email, subject, body, campaign_id, convo_id,
             item["kind"], item["step"], "", in_reply_to, send_at, "pending_review", "smtp"))
        await db.commit()
    item["id"] = item_id
    return {"outbox_id": item_id, "content_digest": digest(item), "parent_id": parent_id,
            "status": "pending_review", "sent": False}


async def finish(db, item_id, status, error):
    row = await (await db.execute("SELECT value FROM settings WHERE key=?", (ATTEMPT + item_id,))).fetchone()
    if row:
        record = json.loads(row[0])
        if record["status"] == "sent" and status != "sent":
            raise ValueError("A sent reservation cannot be overwritten")
        record.update(status=status, error=error[:300])
        await db.execute("UPDATE settings SET value=? WHERE key=?", (json.dumps(record), ATTEMPT + item_id))
