"""Legacy continuous heartbeat invoked by ``rflow run``.

The default Compose service starts the dashboard separately; its FastAPI
lifespan owns the dashboard's follow-up scheduler and outreach sync task.
"""

import asyncio
import logging
import sqlite3
from datetime import datetime, time, timedelta

import pytz

from rflow.ai_cost_control import CostControlManager
from rflow.brain import Brain
from rflow.config import (
    ConfigError,
    rFlowConfig,
    compliance_notice,
    legacy_sending_held,
    load_config,
    load_env,
    send_window_of,
    sending_notice,
)
from rflow.extensions import run_tick_steps
from rflow.integrations.mail_provider import NATIVE_PROVIDERS
from rflow.pipeline import run_profile_stage
from rflow.sending_mode import sync_sending_mode
from rflow.state import StateManager

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("rflow")


def quiet_http_client_logs():
    """Keep request URLs out of the terminal.

    httpx logs every request at INFO ("HTTP Request: GET https://...") with
    the full query string. Reoon and ZeroBounce only accept their API key as
    a query parameter, so at INFO `rflow run` would print those keys in
    clear text on every verification. Nothing in those lines is useful to a
    user, so both client loggers sit at WARNING.
    """
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)


quiet_http_client_logs()

# Backoff for consecutive failed cycles: 60s, 120s, 240s, ... capped at 15 min
ERROR_BACKOFF_BASE = 60
ERROR_BACKOFF_CAP = 900

# Hard ceiling on one cycle's parallel agents. return_exceptions=True on
# gather() only isolates a task that raises — a task that hangs (a socket or
# lock that never resolves) blocks gather() forever, taking the whole
# heartbeat loop down silently with it. This is the only thing standing
# between one stuck agent and rFlow freezing for hours with no agent
# knowing it's dead — found in production after exactly that happened.
CYCLE_TIMEOUT_SECONDS = 600

# Cap on a single quiet-hours sleep chunk. See the quiet-hours block in
# heartbeat() for why this exists — a system sleep/wake cycle during one
# multi-hour asyncio.wait_for left rFlow silently stalled well past when
# quiet hours actually ended.
QUIET_HOURS_POLL_SECONDS = 300

# Phase-1 tasks that read replies; sending waits for all of them to succeed.
REPLY_READERS = ("handle_replies", "read_replies")


def in_quiet_hours(config: rFlowConfig) -> bool:
    """Check if we're currently in quiet hours."""
    qh = config.usage.quiet_hours
    tz = pytz.timezone(qh.timezone)
    now = datetime.now(tz).time()
    start = time.fromisoformat(qh.start)
    end = time.fromisoformat(qh.end)

    if start <= end:
        return start <= now <= end
    else:
        # Quiet hours cross midnight (e.g., 22:00 - 07:00)
        return now >= start or now <= end


def sends_through_quiet_hours(config: rFlowConfig) -> bool:
    """True when quiet hours pause rFlow's own work but not cold email
    that is due in its recipient's window.

    With a send window in each recipient's time zone, the operator's night
    can be a recipient's morning. Prospecting and writing still sleep, and
    replies wait for the operator's hours as before. A heartbeat wakes only
    when a cold email can go now (Sender.cold_due_in_window): it reads and
    handles replies first (so stop-on-reply has run; reading a reply is what
    consumes it, so it can't be left for the morning), then runs the sender,
    which stages any draft campaign into the outbox (no model call, nothing
    sent) and sends only cold email. Otherwise it does nothing. Native mail
    providers only.
    """
    email = config.channels.email
    window = send_window_of(config)
    return bool(window is not None and window.recipient_timezone
                and email.enabled and email.provider in NATIVE_PROVIDERS)


def seconds_until_quiet_hours_end(config: rFlowConfig) -> int:
    """Calculate seconds until quiet hours end."""
    qh = config.usage.quiet_hours
    tz = pytz.timezone(qh.timezone)
    now = datetime.now(tz)
    end = time.fromisoformat(qh.end)
    end_today = now.replace(hour=end.hour, minute=end.minute, second=0, microsecond=0)

    if end_today <= now:
        # End time is tomorrow
        end_today = end_today + timedelta(days=1)

    delta = end_today - now
    return max(int(delta.total_seconds()), 60)


# When nothing is writable, prospecting pauses for the rest of the day once
# this many unusable prospects (a guessed, invalid or missing email) were
# found in the last 24 hours. Without a working verifier every address is a
# guess, and prospecting every cycle would spend search and verifier credits
# on people rFlow can never email. Nothing re-checks a guess, so the window
# is a day, never all time: an all-time count would stop Scout for good.
PROSPECT_BACKLOG = 20


def _new_counts(summary: dict) -> tuple[int, int]:
    """(all 'new' prospects, the ones the Writer can draft for)."""
    prospects = summary.get("prospects") or {}
    new = (prospects.get("new", 0) if isinstance(prospects, dict) else 0) or 0
    # A summary built without the writable count keeps the old rule.
    writable = summary.get("writable_prospects", new) or 0
    return new, writable


def unusable_backlog_notice(summary: dict) -> str:
    """Why rFlow paused prospecting for the day, or ""."""
    _, writable = _new_counts(summary)
    recent = summary.get("recent_unusable_prospects", 0) or 0
    if writable or recent < PROSPECT_BACKLOG:
        return ""
    return (
        f"rFlow found {recent} prospects in the last day, but none has a verified "
        "or catch-all email, so it paused prospecting for about a day to save search "
        "and verifier credits. Add an email verifier key (REOON_API_KEY, "
        "ZEROBOUNCE_API_KEY or HUNTER_API_KEY in .env) or check it still has credits. "
        "`rflow export --all` exports the list as it is."
    )


async def decide_next_action(
    brain: Brain,
    state: StateManager,
    config: rFlowConfig,
    summary: dict | None = None,
) -> str:
    """Decide what rFlow should do next based on current state.

    Uses deterministic priority rules (send_campaign > write_campaign >
    prospect > idle) instead of burning a Claude call on a decision that is
    fully derivable from pipeline counts. This saves budget every cycle and
    removes a fragile LLM string-parsing step.

    Replies are not an action here: the handler rides along every cycle
    there is a mailbox or an open conversation to read. Making an open
    conversation the top priority starved everything else for as long as it
    stayed open, and one waiting on the prospect can stay open for weeks.
    """
    if summary is None:
        summary = await state.get_state_summary()

    # Only prospects the Writer can draft for trigger writing: one with a
    # guessed email stays 'new' for good, and counting it starved Scout.
    new_prospects, writable = _new_counts(summary)
    draft_campaigns = summary.get("draft_campaigns", 0) or 0

    # Drafts that can't deploy must not win the cycle: choosing send_campaign
    # for them every cycle would starve the writer and scout forever. That's
    # held Instantly drafts, any draft with the email channel off (the
    # list-building setup), and native drafts while the kill switch is set
    # (the Sender stages nothing until sending resumes).
    email = getattr(getattr(config, "channels", None), "email", None)
    native_paused = (summary.get("sending_paused")
                     and getattr(email, "provider", "") != "instantly")
    held = (legacy_sending_held(config) or native_paused
            or not getattr(email, "enabled", True))
    deployable = 0 if held else draft_campaigns

    if deployable > 0:
        action, reason = "send_campaign", f"{draft_campaigns} draft campaign(s) ready to deploy"
    elif writable > 0:
        action, reason = "write_campaign", f"{writable} new prospect(s) with no drafts ready"
    elif unusable_backlog_notice(summary):
        action, reason = "idle", "a day's worth of prospects with no usable email"
        logger.warning(unusable_backlog_notice(summary))
    else:
        action, reason = "prospect", f"{new_prospects} new prospect(s), none ready to write for"

    logger.info(f"Decision: {action} ({reason})")
    return action


async def _run_agents(tasks: list) -> dict:
    """Run (name, coroutine) pairs in parallel; return {name: outcome}.

    Errors are caught per task so one bad agent never takes down the cycle,
    and the whole batch is bounded so one HUNG agent (no exception, just
    never returns) can't either. A task's outcome is what it returned, or
    the exception it raised; a task cut off by the bound has no outcome.
    """
    if not tasks:
        return {}
    if len(tasks) > 1:
        logger.info(f"Running {len(tasks)} agents in parallel: {[t[0] for t in tasks]}")
    try:
        results = await asyncio.wait_for(
            asyncio.gather(*[t[1] for t in tasks], return_exceptions=True),
            timeout=CYCLE_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        logger.error(
            f"Cycle timed out after {CYCLE_TIMEOUT_SECONDS}s with "
            f"{[t[0] for t in tasks]} still running — cancelled, "
            "moving on to the next heartbeat instead of hanging forever."
        )
        results = []
    outcomes = {}
    for (name, _), result in zip(tasks, results):
        if isinstance(result, asyncio.CancelledError):
            raise result
        if isinstance(result, Exception):
            logger.error(f"Agent {name} failed: {result}", exc_info=result)
        outcomes[name] = result
    return outcomes


async def _interruptible_sleep(seconds: float, stop_event: asyncio.Event) -> bool:
    """Sleep up to `seconds`, waking immediately on shutdown.

    Returns True if a shutdown was requested during the sleep.
    """
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=seconds)
        return True
    except TimeoutError:
        return False


def send_hold_reason(unread: list, paused: str, read_problem: str) -> str | None:
    """What to record about this cycle's send phase: why sending is held by
    unread replies, "" when it ran (clear the note), or None to leave the
    note alone (a paused brain has its own Today card)."""
    if paused:
        return None
    if unread:
        return read_problem or "replies couldn't all be read and handled."
    return ""


async def record_send_phase(state, held_reason: str):
    """Note why sending was held this cycle (Today and `rflow status` show
    it), or clear the note when sending ran. Never stops the loop."""
    try:
        if held_reason:
            await state.note_sends_held(held_reason)
        else:
            await state.clear_sends_held()
    except (sqlite3.Error, OSError) as e:
        logger.warning(f"Couldn't record the send hold: {e}")


async def heartbeat(stop_event: asyncio.Event | None = None, *, daily_only: bool = False):
    """rFlow's main loop. Wakes up, decides, acts, sleeps. Repeat."""
    if stop_event is None:
        stop_event = asyncio.Event()

    logger.info("=" * 60)
    logger.info("rFlow is online.")
    logger.info("=" * 60)

    try:
        config = load_config()
    except (ConfigError, Exception) as e:
        if isinstance(e, (KeyboardInterrupt, asyncio.CancelledError)):
            raise
        logger.error(f"Cannot start — configuration error:\n{e}")
        return
    env = load_env()
    state = StateManager()
    brain = Brain(state, config.brain)
    brain.budget_manager = CostControlManager(state)
    logger.info(
        f"Thinking with {brain.provider_label}"
        + (f" ({brain.model})" if brain.model else "")
        + ". Change brain.provider in rflow.yaml to switch."
    )
    for notice in (sending_notice(config), compliance_notice(config)):
        if notice:
            logger.warning("=" * 60)
            logger.warning(notice)
            logger.warning("=" * 60)

    await state.init_db()
    await state.bind_outreach_policy(config)
    logger.info("Database initialized.")

    # Import agents here to avoid circular imports
    from rflow.agents.analyst import Analyst
    from rflow.agents.handler import Handler
    from rflow.agents.scout import Scout
    from rflow.agents.sender import Sender
    from rflow.agents.writer import Writer

    scout = Scout(brain, state, config, env)
    writer = Writer(brain, state, config, env)
    sender = Sender(brain, state, config, env)
    handler = Handler(brain, state, config, env)
    analyst = Analyst(state)

    interval = config.usage.heartbeat_interval_minutes * 60
    max_calls = max(int(200 * (config.usage.max_daily_claude_percent / 100)), 1)
    consecutive_errors = 0
    daily_mode = daily_only or config.daily_workflow.enabled

    while not stop_event.is_set():
        try:
            # 0. Approval or autopilot, as the config file says now: the
            # dashboard can switch it while rFlow runs.
            await sync_sending_mode(config, state)
            from rflow.operator_center import automation_allowed, automation_status
            operator_status = await automation_status(state)
            if operator_status["pause_all"]:
                logger.warning("Operator Pause All is active; only suppression safety processing will run.")
                await handler.run(safety_only=True)
                if await _interruptible_sleep(interval, stop_event):
                    break
                continue

            # Opt-in daily mode replaces, rather than races, the legacy Scout/Writer cycle.
            from rflow.config import load_config as reload_daily_config
            current = reload_daily_config(config._source_path) if config._source_path else config
            daily_mode = daily_mode or current.daily_workflow.enabled
            if daily_mode:
                if current.brain != config.brain:
                    raise ConfigError("Restart rFlow after changing the daily workflow brain configuration")
                from rflow.daily import DailyWorkflow
                await DailyWorkflow(state, current, env, brain).tick()
                if await _interruptible_sleep(interval, stop_event):
                    break
                continue

            # 1. Check quiet hours. With send windows in recipients' own time
            # zones, quiet hours only stop prospecting and writing: a cycle
            # still reads replies and sends what's due (sends_through_quiet_hours).
            quiet = in_quiet_hours(config)
            send_only = quiet and sender.is_native and sends_through_quiet_hours(config)
            if quiet and not send_only:
                sleep_for = seconds_until_quiet_hours_end(config)
                logger.info(f"Quiet hours. Sleeping for {sleep_for // 60} minutes.")
                # Sleep in short polled chunks rather than one multi-hour
                # wait: found in production that a system sleep/wake cycle
                # during a long asyncio.wait_for left the process silently
                # stalled for the rest of the quiet-hours window (11+ hours
                # in one case) instead of resuming once the Mac woke up.
                # Re-checking wall-clock quiet hours every few minutes
                # bounds the worst case to QUIET_HOURS_POLL_SECONDS instead
                # of however long the missed timer would have run.
                shutting_down = False
                while in_quiet_hours(config):
                    if await _interruptible_sleep(QUIET_HOURS_POLL_SECONDS, stop_event):
                        shutting_down = True
                        break
                if shutting_down:
                    break
                continue
            # Quiet hours wake only for cold email that can go now: due,
            # inside its recipient's window, not held by a cap or a pause.
            # Replies wait for the operator's hours, as they always have.
            sender.cold_only = send_only
            if send_only and not await sender.cold_due_in_window():
                logger.info(
                    f"Quiet hours. No cold email can go now; checking again in "
                    f"{config.usage.heartbeat_interval_minutes} minutes."
                )
                if await _interruptible_sleep(interval, stop_event):
                    break
                continue

            # 2. Is the brain usable at all? (Codex: CLI version, isolation,
            # login, account and model checked without a prompt.) If not,
            # Claude-dependent writing is paused, but native SMTP sending of
            # pre-approved outbox does not need Claude, so the cycle continues
            # and only the writer is skipped further down.
            problem = await brain.preflight()
            if problem:
                logger.warning(
                    f"Brain unavailable ({problem}); Claude-dependent writing "
                    f"is paused this cycle, SMTP outbox sending continues."
                )

            # 3. Check usage budget (real subscription quota when readable,
            # else rFlow's own call counter)
            if not await brain.is_within_budget(
                max_calls, max_percent=config.usage.max_daily_claude_percent
            ):
                logger.info(
                    f"{brain.provider_label} usage limit reached "
                    f"({config.usage.max_daily_claude_percent}% of quota or "
                    f"{max_calls} calls). Sleeping 1h, then re-checking."
                )
                if await _interruptible_sleep(3600, stop_event):
                    break
                continue

            # 4. Decide what to do (in quiet hours: only read replies and send)
            if send_only:
                logger.info("Quiet hours: reading replies, then sending what's due "
                            "in recipients' own time zones.")
                summary = {}
                action = "quiet_hours_send"
            else:
                logger.info("Checking pipeline state...")
                summary = await state.get_state_summary()
                action = await decide_next_action(brain, state, config, summary=summary)

            can_discover = await automation_allowed(state, "lead_discovery")
            can_draft = await automation_allowed(state, "email_draft_generation")
            can_send = await automation_allowed(state, "outbound_email_sending")
            if action == "prospect" and not can_discover:
                action = "idle"
            elif action == "write_campaign" and not can_draft:
                action = "prospect" if can_discover else "idle"
            elif action == "send_campaign" and not can_send:
                action = ("write_campaign" if can_draft and _new_counts(summary)[1]
                          else "prospect" if can_discover else "idle")

            # 5. Execute — run independent agents in parallel where possible
            # Handler is always safe to run alongside other agents
            tasks = []
            # An auto-reply handed to you was open until now: keep reading for it.
            has_open_convos = (summary.get("open_conversations", 0)
                               + summary.get("auto_reply_handoffs", 0)) > 0

            if action == "prospect":
                if can_discover and await automation_allowed(state, "website_profiling"):
                    tasks.append(("prospect", scout.run()))
                elif can_discover:
                    from rflow.pipeline import run_prospecting
                    tasks.append(("prospect", run_prospecting(
                        state, config, provider="osm", max_spend=0, profile=False)))
                # Analyst is cheap (no Claude calls) — keep analytics fresh
                tasks.append(("analyze", analyst.run()))
            elif action == "write_campaign":
                tasks.append(("write_campaign", writer.run()))
            elif action == "idle":
                tasks.append(("analyze", analyst.run()))

            # Sending happens in a second phase, after every agent above has
            # finished: the handler's stop-on-reply must cancel follow-ups to
            # people who just replied before anything is sent. Native mail
            # providers drain the outbox every cycle, so their mailbox is
            # read every cycle too; any provider is read while a conversation
            # is open.
            send_tasks = []
            if can_send and action == "send_campaign":
                send_tasks.append(("send_campaign", sender.run))
            elif can_send and sender.is_native:
                send_tasks.append(("send_outbox", sender.run))
            if sender.is_native or has_open_convos:
                tasks.append(("handle_replies", handler.run(safety_only=bool(problem))))

            # Profiling rides along every cycle. Its bounded website reads
            # have no model call, so it costs nothing against the
            # Claude budget the rest of this loop is rationing — and it is what
            # turns a name and a domain into something worth writing about.
            from rflow import outreach
            if (summary.get("unprofiled", 0) and not outreach.enabled(config)
                    and await automation_allowed(state, "website_profiling")):
                tasks.append(("profile", run_profile_stage(state, limit=25, config=config)))

            outcomes = await _run_agents(tasks)

            # Phase 2: send — only after every reply-reading task this cycle
            # finished reading and handling replies, and the brain is still
            # usable. Otherwise stop-on-reply or automatic inbox analysis may
            # not have run, so queued emails wait.
            if send_tasks:
                reply_readers = [
                    name for name, _ in tasks if name in REPLY_READERS
                ]
                unread = [
                    name for name in reply_readers
                    if outcomes.get(name) is not True
                ]
                read_problem = getattr(handler, "last_read_problem", "")
                brain_problem = await brain.preflight()
                if brain_problem:
                    hold_reason = (
                        f"AI provider unavailable ({brain_problem}); "
                        "outbound sending is held."
                    )
                else:
                    hold_reason = send_hold_reason(unread, "", read_problem)
                await record_send_phase(state, hold_reason or "")
                if hold_reason:
                    logger.warning(f"Outbound sending held: {hold_reason}")
                else:
                    await _run_agents([(name, run()) for name, run in send_tasks])

            # Warmup: keep the sending mailbox(es) warm with real two-way
            # mail so cold email lands in the inbox instead of spam. Runs
            # alongside the outbox drain and never touches the cold cap.
            if sender.is_native:
                from rflow.warmup_service import WarmupService
                warmup = WarmupService(state, config, env)
                try:
                    report = await warmup.run_cycle()
                    if report.sent or report.received:
                        logger.info("Warmup: %s", report.detail)
                finally:
                    await warmup.close()

            # 6. Log the action (best-effort; never kills the loop)
            try:
                await state.log_action(action_type=action, agent="main")
            except (sqlite3.Error, OSError) as e:
                logger.warning(f"Failed to log action '{action}': {e}")

            # 7. Extensions' tick steps (rflow.extensions). Each is
            # isolated: a failing step is logged and never stops the loop.
            await run_tick_steps(config, state)

            consecutive_errors = 0

            # 8. Sleep until next heartbeat
            logger.info(
                f"Cycle complete. Sleeping for {config.usage.heartbeat_interval_minutes} minutes."
            )
            if await _interruptible_sleep(interval, stop_event):
                break

        except (KeyboardInterrupt, asyncio.CancelledError):
            break
        except Exception as e:
            consecutive_errors += 1
            backoff = min(
                ERROR_BACKOFF_BASE * (2 ** (consecutive_errors - 1)),
                ERROR_BACKOFF_CAP,
            )
            logger.error(
                f"Error in heartbeat (failure #{consecutive_errors}): {e}",
                exc_info=True,
            )
            logger.info(f"Recovering... sleeping {backoff}s before retry.")
            if await _interruptible_sleep(backoff, stop_event):
                break

    logger.info("rFlow shutting down. Deals don't close themselves, but I need a break.")


def main(*, daily_only: bool = False):
    """Run rFlow's heartbeat loop: decide, act, sleep, repeat.

    Discovers new companies, drafts emails with the brain, sends approved
    outbox items via SMTP, reads inbox replies into the dashboard chat, and
    schedules follow-ups (four business days after the first email when there
    is no reply). Runs until stopped.
    """
    from rflow.textio import utf8_stdio

    utf8_stdio()
    asyncio.run(heartbeat(daily_only=daily_only))


if __name__ == "__main__":
    from rflow.textio import utf8_stdio
    utf8_stdio()
    main()
