"""Restart-safe daily orchestration of existing collectors, Writer and Sender."""

import asyncio
import json
import logging
import os
import socket
import sqlite3
import uuid
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from rflow import outreach, storage

logger = logging.getLogger("rflow.daily")
PREFIX = "daily_outreach:"
LOCK = PREFIX + "owner"
PAUSE = PREFIX + "paused"
RESEARCH_LAST_KEY = "outreach_discovery_last_started"
TERMINAL = {"completed", "partial", "failed"}


def launch_plan(python, path_env):
    """Reject the retired heartbeat launch job without writing any files."""
    raise ValueError("R Flow does not support scheduled heartbeat jobs; start operations manually.")


def _alive(owner):
    if owner["host"] != socket.gethostname():
        return True  # A shared-filesystem owner cannot safely be probed locally.
    try:
        os.kill(owner["pid"], 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def schedule_status(db_path, config, now=None):
    """No initialization, credentials or network; SQLite is opened read-only."""
    now = now or datetime.now(UTC)
    zone = ZoneInfo(config.daily_workflow.timezone)
    local = now.astimezone(zone)
    hour, minute = map(int, config.daily_workflow.start_time.split(":"))
    start_date = config.daily_workflow.start_date
    first_date = max(local.date(), start_date) if start_date else local.date()
    due = datetime.combine(first_date, time(hour, minute), tzinfo=zone)
    with storage.connect_sync(db_path) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        rows = db.execute("SELECT key,value FROM settings WHERE key LIKE ? ORDER BY key DESC",
                          (PREFIX + "%",)).fetchall()
        settings = dict(rows)
        days = [json.loads(value) for key, value in rows
                if key not in (LOCK, PAUSE) and key.startswith(PREFIX + "20")]
        for record in days:
            start = datetime.fromisoformat(record["day"]).replace(tzinfo=zone)
            end = start + timedelta(days=1)
            bounds = (start.astimezone(UTC).replace(tzinfo=None).isoformat(),
                      end.astimezone(UTC).replace(tzinfo=None).isoformat())
            metrics = {}
            for name, table, column, condition in (
                ("emails_generated", "actions", "created_at", "action_type='write_campaign'"),
                ("prepared_emails", "outbox", "created_at", "1=1"),
                ("approved_emails", "actions", "created_at", "action_type='outbox_approved'"),
                ("sent_emails", "outbox", "sent_at", "status='sent'"),
                ("failed_emails", "outbox", "updated_at", "status='failed'"),
                ("rejected_emails", "outbox", "updated_at", "status='rejected'"),
                ("cancelled_emails", "outbox", "updated_at", "status='cancelled'"),
                ("suppressed_emails", "outbox", "updated_at",
                 "status='cancelled' AND error LIKE 'suppressed (%'"),
                ("bounces", "suppressions", "created_at", "reason LIKE '%bounce%'"),
                ("unsubscribes", "suppressions", "created_at", "reason LIKE '%opt%'"),
                ("replies", "actions", "created_at", "action_type='inbound_reply'"),
                ("positive_responses", "actions", "created_at",
                 "action_type='inbound_reply' AND "
                 "json_extract(details_json, '$.intent') IN ('interested','accepted_offer')"),
            ):
                if name == "approved_emails":
                    metrics[name] = db.execute(
                        "SELECT COUNT(DISTINCT json_extract(details_json, '$.outbox_id')) "
                        "FROM actions WHERE action_type='outbox_approved' "
                        "AND datetime(created_at)>=datetime(?) AND datetime(created_at)<datetime(?)",
                        bounds,
                    ).fetchone()[0]
                    continue
                metrics[name] = db.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE {condition} "
                    f"AND datetime({column})>=datetime(?) AND datetime({column})<datetime(?)",
                    bounds).fetchone()[0]
            record["outcomes"] = metrics
        today = next((d for d in days if d["day"] == local.date().isoformat()), None)
        if first_date == local.date() and today and today["status"] in TERMINAL:
            due += timedelta(days=1)
        while (due.date() < start_date if start_date else False) or due.weekday() not in config.daily_workflow.weekdays:
            due += timedelta(days=1)
        from rflow import reviewed_sending
        ramped = config.daily_workflow.mode == "outreach" and reviewed_sending.enabled(config)
        daily_limit = config.channels.email.max_daily_sends
        if config.daily_workflow.mode == "outreach":
            daily_limit = None if ramped else min(daily_limit, 5)
        return {"enabled": config.daily_workflow.enabled, "paused": bool(settings.get(PAUSE)),
                "timezone": str(zone), "start_time": config.daily_workflow.start_time,
                "start_date": start_date.isoformat() if start_date else None,
                "weekdays": list(config.daily_workflow.weekdays),
                "daily_limit": daily_limit,
                "daily_limit_reason": "reviewed_ramp" if ramped else "configured",
                "daily_ceiling": config.channels.email.max_daily_sends,
                "next_run": due.isoformat() if config.daily_workflow.enabled and not settings.get(PAUSE) else None,
                "last_run": days[0] if days else None, "runs": days}


class DailyWorkflow:
    def __init__(self, state, config, env, brain=None, *, discovery_limit=None):
        self.state, self.config, self.env, self.brain = state, config, env, brain
        if discovery_limit is not None and discovery_limit < 1:
            raise ValueError("Discovery limit must be positive")
        self.discovery_limit = discovery_limit
        self.token = uuid.uuid4().hex
        self.record = None

    async def _claim(self, now, manual):
        local = now.astimezone(ZoneInfo(self.config.daily_workflow.timezone))
        start_date = self.config.daily_workflow.start_date
        if start_date and local.date() < start_date:
            return False
        if local.weekday() not in self.config.daily_workflow.weekdays:
            return False
        if not manual and local.strftime("%H:%M") < self.config.daily_workflow.start_time:
            return False
        async with self.state._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            paused = await (await db.execute("SELECT value FROM settings WHERE key=?", (PAUSE,))).fetchone()
            operator_paused = await (await db.execute(
                "SELECT value FROM settings WHERE key='operator_center.pause_all'"
            )).fetchone()
            if (paused and paused[0]) or (operator_paused and operator_paused[0] == "1"):
                await db.rollback()
                return False
            row = await (await db.execute("SELECT value FROM settings WHERE key=?", (LOCK,))).fetchone()
            if row and row[0]:
                owner = json.loads(row[0])
                if _alive(owner):
                    await db.rollback()
                    return False
            rows = await (await db.execute(
                "SELECT value FROM settings WHERE key LIKE ? ORDER BY key", (PREFIX + "20%",))).fetchall()
            records = [json.loads(r[0]) for r in rows]
            unfinished = next((r for r in records if r["status"] == "running"), None)
            day = local.date().isoformat()
            self.record = unfinished or next((r for r in records if r["day"] == day), None)
            if self.record and self.record["status"] in TERMINAL:
                await db.rollback()
                return False
            self.record = self.record or {
                "day": day, "status": "running", "stage": "discover", "inflight": "",
                "started_at": now.isoformat(), "errors": [], "discovery_run_id": "",
                "profile_run_id": "", "counts": {},
            }
            owner = {"token": self.token, "host": socket.gethostname(), "pid": os.getpid()}
            await db.execute("INSERT INTO settings(key,value) VALUES(?,?) "
                             "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                             (LOCK, json.dumps(owner)))
            await db.execute("INSERT INTO settings(key,value) VALUES(?,?) "
                             "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                             (PREFIX + self.record["day"], json.dumps(self.record)))
            await db.commit()
            return True

    async def _save(self):
        async with self.state._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            owner = await (await db.execute("SELECT value FROM settings WHERE key=?", (LOCK,))).fetchone()
            if not owner or json.loads(owner[0]).get("token") != self.token:
                raise RuntimeError("Daily workflow lost ownership")
            self.record["updated_at"] = datetime.now(UTC).isoformat()
            await db.execute("UPDATE settings SET value=?,updated_at=CURRENT_TIMESTAMP WHERE key=?",
                             (json.dumps(self.record), PREFIX + self.record["day"]))
            await db.commit()

    async def _release(self):
        async with self.state._connect() as db:
            row = await (await db.execute("SELECT value FROM settings WHERE key=?", (LOCK,))).fetchone()
            if row and json.loads(row[0]).get("token") == self.token:
                await db.execute("UPDATE settings SET value='' WHERE key=?", (LOCK,))
                await db.commit()

    async def _claim_dispatch(self):
        # Serialize mailbox processing too; outbox claims alone cannot protect IMAP acknowledgements.
        async with self.state._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            paused = await (await db.execute(
                "SELECT value FROM settings WHERE key='operator_center.pause_all'"
            )).fetchone()
            if paused and paused[0] == "1":
                await db.rollback()
                return False
            row = await (await db.execute("SELECT value FROM settings WHERE key=?", (LOCK,))).fetchone()
            if row and row[0] and _alive(json.loads(row[0])):
                await db.rollback()
                return False
            owner = {"token": self.token, "host": socket.gethostname(), "pid": os.getpid()}
            await db.execute("INSERT INTO settings(key,value) VALUES(?,?) "
                             "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                             (LOCK, json.dumps(owner)))
            await db.commit()
            return True

    async def _check_running(self):
        if not self.config.daily_workflow.enabled or await self.state.get_setting(PAUSE):
            raise RuntimeError("Daily workflow paused")

    async def run_due(self, *, manual=False, now=None):
        if not self.config.daily_workflow.enabled:
            return None
        from rflow.operator_center import automation_status
        if (await automation_status(self.state))["pause_all"]:
            return {"status": "paused", "reason": "operator_pause_all"}
        if not await self._claim(now or datetime.now(UTC), manual):
            return None
        try:
            await self.state.bind_outreach_policy(self.config)
            await self._recover()
            while self.record["stage"] != "done":
                if (await automation_status(self.state))["pause_all"]:
                    self.record["status"] = "paused"
                    await self._save()
                    return self.record
                await self._check_running()
                stage = self.record["stage"]
                from rflow.operator_center import automation_allowed
                stage_control = {
                    "discover": "lead_discovery",
                    "profile": "website_profiling",
                    "contacts": "lead_discovery",
                    "draft": "email_draft_generation",
                }.get(stage)
                if stage_control and not await automation_allowed(self.state, stage_control):
                    self.record.setdefault("counts", {}).setdefault(
                        "disabled_stages", []).append(stage)
                    self.record["stage"] = {
                        "discover": "profile", "profile": "qualify",
                        "qualify": "contacts", "contacts": "draft", "draft": "done",
                    }[stage]
                    await self._save()
                    continue
                self.record["inflight"] = stage
                await self._save()  # Persist intent before any external effect.
                async with asyncio.timeout(900):
                    await getattr(self, "_" + stage)()
                self.record["inflight"] = ""
                await self._save()
            self.record["status"] = "partial" if self.record["errors"] else "completed"
            self.record["ended_at"] = datetime.now(UTC).isoformat()
            await self._save()
            return self.record
        except asyncio.CancelledError:
            # Leave intent for restart recovery; do not repeat uncertain network operations.
            raise
        except Exception as exc:
            self.record["status"] = "failed"
            self.record["errors"].append(type(exc).__name__)
            await self._save()
            logger.exception("Daily workflow failed at %s", self.record["stage"])
            return self.record
        finally:
            await asyncio.shield(self._release())

    async def _recover(self):
        stage = self.record["inflight"]
        if not stage:
            return
        if stage in ("discover", "profile"):
            column, value = (("daily_key", PREFIX + self.record["day"]) if stage == "discover"
                             else ("discovery_run_id", self.record["discovery_run_id"]))
            async with self.state._connect() as db:
                db.row_factory = sqlite3.Row
                row = await (await db.execute(
                    "SELECT * FROM runs WHERE stage=? AND json_extract(params_json,?)=? "
                    "ORDER BY rowid DESC LIMIT 1",
                    ("discover" if stage == "discover" else "profile", "$." + column, value))).fetchone()
            if row:
                self.record[stage.replace("discover", "discovery") + "_run_id"] = row["id"]
            self.record["errors"].append("interrupted_" + stage + "_not_repeated")
            self.record["stage"] = "profile" if stage == "discover" and row and row["status"] == "completed" else "qualify"
        elif stage == "contacts":
            self.record["errors"].append("interrupted_verification_not_repeated")
            self.record["stage"] = "draft"
        # Qualification is read-only and campaign creation is transactional/idempotent.
        self.record["inflight"] = ""
        await self._save()

    async def _discover(self):
        from rflow.collectors.discover import build_queries, run_discovery
        c = self.config
        queries = build_queries(c, depth=10, limit=10)
        if not queries:
            raise ValueError("Daily discovery has no queries for the configured ICP")
        provider, budget = await outreach._discovery_budget(
            self.state, c, self.env, queries, datetime.now(UTC))
        limit = {} if self.discovery_limit is None else {"max_results": self.discovery_limit}
        report = await run_discovery(self.state, c, provider, queries,
                                     max_spend=budget,
                                     daily_key=PREFIX + self.record["day"], **limit)
        await self.state.set_setting(RESEARCH_LAST_KEY, datetime.now(UTC).isoformat())
        self.record["discovery_run_id"] = report.run_id
        self.record["counts"].update(new_companies=report.new_companies,
                                     discovery_results=report.found, queries=report.queries_ran)
        if report.errors or not report.run_id:
            self.record["errors"].append("discovery_incomplete")
        self.record["stage"] = "profile" if report.run_id else "qualify"

    async def _profile(self):
        from rflow.pipeline import run_profile_stage
        _, observations, run_id = await run_profile_stage(
            self.state, limit=self.config.daily_workflow.profile_limit, stale_days=7,
            config=self.config, discovery_run_id=self.record["discovery_run_id"])
        self.record["profile_run_id"] = run_id
        self.record["counts"]["profile_observations"] = observations
        if run_id:
            run = await self.state.get_run(run_id)
            self.record["counts"].update(profile_completed=run["succeeded"],
                                         profile_review=run["review"], profile_failed=run["failed"])
            if run["status"] != "completed":
                self.record["errors"].append("profile_incomplete")
        self.record["stage"] = "qualify"

    async def _qualify(self):
        from rflow.qualification import qualify_discovery
        run_id = self.record["discovery_run_id"]
        if run_id:
            rows = qualify_discovery(self.state.db_path, run_id)
            self.record["qualified_company_ids"] = [r["company_id"] for r in rows if r["category"] == 1]
            self.record["counts"]["qualification"] = {
                str(category): sum(r["category"] == category for r in rows)
                for category in range(1, 5)}
        self.record["stage"] = "contacts"

    async def _contacts(self):
        if self.config.daily_workflow.mode == "research":
            self.record["counts"]["contact_blocks"] = 0
        elif self.record["discovery_run_id"]:
            self.record["counts"]["contacts_created"] = await outreach.collect_public_contacts(
                self.state, self.config, self.env, discovery_run_id=self.record["discovery_run_id"],
                limit=self.config.daily_workflow.profile_limit,
                company_ids=set(self.record.get("qualified_company_ids", [])),
                verify=self.config.daily_workflow.mode == "outreach")
        self.record["stage"] = "draft"

    async def _draft(self):
        created = 0
        if self.config.daily_workflow.mode != "research":
            if self.brain is None:
                raise RuntimeError("Daily drafting requires the configured brain")
            from rflow.agents.writer import Writer
            created = await Writer(self.brain, self.state, self.config, self.env).run(
                max_prospects=self.config.daily_workflow.draft_target)
        self.record["counts"]["emails_generated"] = created
        self.record["stage"] = "done"

    async def _research_tick(self):
        from rflow.operator_center import automation_allowed

        now = datetime.now(UTC)
        start_date = self.config.daily_workflow.start_date
        local = now.astimezone(ZoneInfo(self.config.daily_workflow.timezone))
        if (local.weekday() not in self.config.daily_workflow.weekdays
                or (start_date and local.date() < start_date)
                or (start_date and local.date() == start_date
                    and local.strftime("%H:%M") < self.config.daily_workflow.start_time)):
            return
        previous = await self.state.get_setting(RESEARCH_LAST_KEY)
        if previous:
            at = datetime.fromisoformat(previous)
            if at.tzinfo is None:
                at = at.replace(tzinfo=UTC)
            if now - at < timedelta(minutes=self.config.daily_workflow.research_interval_minutes):
                return
        if not await self._claim_dispatch():
            return
        try:
            if outreach.enabled(self.config):
                from rflow.agents.scout import Scout
                if self.brain is None:
                    raise RuntimeError("Continuous research requires the configured brain")
                if (await automation_allowed(self.state, "lead_discovery")
                        and await automation_allowed(self.state, "website_profiling")):
                    await Scout(self.brain, self.state, self.config, self.env).run()
                elif await automation_allowed(self.state, "website_profiling"):
                    from rflow.pipeline import run_profile_stage
                    await run_profile_stage(
                        self.state, limit=self.config.daily_workflow.profile_limit,
                        config=self.config,
                    )
            else:
                from rflow.pipeline import create_profile_contacts, run_prospecting
                discovery_enabled = await automation_allowed(self.state, "lead_discovery")
                profiling_enabled = await automation_allowed(self.state, "website_profiling")
                if discovery_enabled:
                    await self.state.set_setting(RESEARCH_LAST_KEY, now.isoformat())
                    await run_prospecting(
                        self.state, self.config, provider="osm",
                        max_spend=0, profile=profiling_enabled,
                        profile_limit=self.config.daily_workflow.profile_limit,
                    )
                elif profiling_enabled:
                    from rflow.pipeline import run_profile_stage
                    await run_profile_stage(
                        self.state, limit=self.config.daily_workflow.profile_limit,
                        config=self.config,
                    )
                if (discovery_enabled and profiling_enabled
                        and self.config.daily_workflow.mode != "research"):
                    await create_profile_contacts(
                        self.state, self.config,
                        limit=self.config.daily_workflow.profile_limit,
                    )
        finally:
            await asyncio.shield(self._release())

    async def tick(self, *, manual=False):
        report = await self.run_due(manual=manual)
        if report and report["status"] == "failed":
            return report
        from rflow.operator_center import automation_allowed, automation_status
        if (not self.config.daily_workflow.enabled or await self.state.get_setting(PAUSE)
                or (await automation_status(self.state))["pause_all"]):
            return report
        local = datetime.now(ZoneInfo(self.config.daily_workflow.timezone))
        if (self.config.daily_workflow.start_date
                and (local.date() < self.config.daily_workflow.start_date
                     or (local.date() == self.config.daily_workflow.start_date
                         and local.strftime("%H:%M") < self.config.daily_workflow.start_time))):
            return report
        await self._research_tick()
        if self.config.daily_workflow.mode != "outreach":
            return report
        # Drain approved mail on every tick, not just at the once-daily acquisition.
        if (self.config.channels.email.enabled
                and await automation_allowed(self.state, "outbound_email_sending")
                and not await self.state.get_setting("sending_paused")):
            from rflow.main import in_quiet_hours
            if in_quiet_hours(self.config):
                return report
            problems = outreach.configuration_problems(self.config)
            problem = await outreach.activation_problem(self.state, self.config)
            if problem:
                problems.append(problem)
            if problems:
                await outreach.record_block(self.state, "", problems)
            else:
                from rflow.agents.handler import Handler
                from rflow.agents.sender import Sender
                if self.brain is None:
                    raise RuntimeError("Daily sending requires the configured brain")
                if await self.brain.preflight():
                    await self.state.note_sends_held("Daily workflow: brain preflight failed")
                    return report
                if not await self.brain.is_within_budget(
                    max(int(200 * self.config.usage.max_daily_claude_percent / 100), 1),
                    max_percent=self.config.usage.max_daily_claude_percent,
                ):
                    await self.state.note_sends_held("Daily workflow: brain budget exhausted")
                    return report
                if not await self._claim_dispatch():
                    return report
                try:
                    if await Handler(self.brain, self.state, self.config, self.env).run() is True:
                        local = datetime.now(ZoneInfo(self.config.daily_workflow.timezone))
                        if (not await self.state.get_setting(PAUSE)
                                and local.weekday() in self.config.daily_workflow.weekdays):
                            await Sender(self.brain, self.state, self.config, self.env).run()
                    else:
                        await self.state.note_sends_held("Daily workflow: mailbox processing incomplete")
                finally:
                    await asyncio.shield(self._release())
        return report
