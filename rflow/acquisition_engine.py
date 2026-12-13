"""Persistent, operator-controlled execution for the existing acquisition pipeline."""

import asyncio
import json
import logging
import os
import uuid
from datetime import UTC, datetime

import aiosqlite

logger = logging.getLogger("rflow.acquisition_engine")

STAGE_PERMISSIONS = {
    "discover": "lead_discovery",
    "profile": "website_profiling",
    "find_emails": "lead_discovery",
    "verify_emails": "lead_discovery",
    "draft": "email_draft_generation",
}
STAGE_LABELS = {
    "discover": "Find businesses",
    "profile": "Read business websites",
    "find_emails": "Find public business emails",
    "verify_emails": "Verify email addresses",
    "draft": "Prepare first-contact drafts",
}


class AcquisitionControlError(RuntimeError):
    def __init__(self, message: str, status_code: int = 409, plan: dict | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.plan = plan or {}


def _json_object(raw: str) -> dict:
    try:
        value = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


class AcquisitionEngine:
    def __init__(self, state, config, env):
        self.state = state
        self.config = config
        self.env = env

    async def latest_job(self) -> dict:
        async with self.state._connect() as db:
            db.row_factory = aiosqlite.Row
            row = await (await db.execute(
                "SELECT * FROM acquisition_jobs ORDER BY created_at DESC, rowid DESC LIMIT 1"
            )).fetchone()
        return dict(row) if row else {}

    async def status(self) -> dict:
        job = await self.latest_job()
        if job.get("worker_active") and not self._pid_alive(job.get("worker_pid", 0)):
            await self._recover_interrupted_job(job["id"])
            job = await self.latest_job()
        progress = _json_object(job.get("progress_json", "{}"))
        result = _json_object(job.get("result_json", "{}"))
        metrics = await self._metrics()
        blockers = []
        if await self.state.count_writable_prospects() == 0:
            waiting = await self._unverified_contacts(limit=1)
            if not waiting and await self._has_unverified_contacts():
                reason = self._verification_requirement()
                if reason:
                    blockers.append(reason)
        return {
            "status": job.get("status", "idle"),
            "job_id": job.get("id", ""),
            "stage": job.get("stage", ""),
            "stage_label": STAGE_LABELS.get(job.get("stage", ""), ""),
            "progress": progress,
            "result": result,
            "error": job.get("error", ""),
            "created_at": job.get("created_at", ""),
            "updated_at": job.get("updated_at", ""),
            "finished_at": job.get("finished_at", ""),
            "worker_active": bool(job.get("worker_active", 0)),
            "metrics": metrics,
            "blockers": blockers,
        }

    async def start_next(self) -> dict:
        from rflow.operator_center import automation_allowed, automation_status

        await self._reconcile_email_checks()
        plan = await self.plan()

        # Pause All is the global kill switch: it wins over every permission.
        control = await automation_status(self.state)
        if control["pause_all"]:
            raise AcquisitionControlError("Pause All is active.")

        # Operator permissions for the planned stage.
        stage = plan["next_stage"]
        if not await automation_allowed(self.state, STAGE_PERMISSIONS[stage]):
            raise AcquisitionControlError(
                "The permission required for this stage is disabled.", 403)

        # No conflicting worker may already be active.
        total = plan["eligible_count"]
        eligible_ids = plan["eligible_ids"]
        job_id = uuid.uuid4().hex
        progress = {"processed": 0, "total": total, "remaining": total,
                    "errors": 0, "skipped": 0, "emails_found": 0,
                    "emails_verified": 0, "drafts_generated": 0, "cost_usd": 0.0,
                    "eligible_ids": eligible_ids}
        async with self.state._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            active = await (await db.execute(
                "SELECT id, status, worker_pid FROM acquisition_jobs "
                "WHERE worker_active=1 ORDER BY created_at DESC LIMIT 1"
            )).fetchone()
            if active:
                await db.rollback()
                if active[1] == "running" and not self._pid_alive(active[2]):
                    raise AcquisitionControlError(
                        "A previous acquisition job was interrupted; resume it before starting another.")
                raise AcquisitionControlError("An acquisition job is already active; resume or stop it.")
            await db.execute(
                """INSERT INTO acquisition_jobs
                   (id, status, stage, progress_json, worker_pid, worker_active)
                   VALUES (?, 'running', ?, ?, ?, 1)""",
                (job_id, stage, json.dumps(progress), os.getpid()),
            )
            await db.commit()
        await self.state.log_action(
            "acquisition_job_started", "dashboard",
            {"job_id": job_id, "stage": stage, "planned": total,
             "eligible_count": len(eligible_ids)},
        )
        return {"job_id": job_id, "stage": stage, "planned": total, "plan": plan}

    async def resume(self) -> dict:
        from rflow.operator_center import automation_allowed, automation_status

        job = await self.latest_job()
        if not job or job["status"] not in ("paused", "running"):
            raise AcquisitionControlError("There is no paused acquisition job to resume.")
        if job["status"] == "running" and self._pid_alive(job["worker_pid"]):
            raise AcquisitionControlError("The acquisition job is already running.")
        control = await automation_status(self.state)
        if control["pause_all"]:
            raise AcquisitionControlError("Pause All is active.")
        if not await automation_allowed(self.state, STAGE_PERMISSIONS[job["stage"]]):
            raise AcquisitionControlError("The permission required for this stage is disabled.", 403)
        await self._reconcile_email_checks()
        async with self.state._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            current = await (await db.execute(
                "SELECT status, worker_pid, worker_active FROM acquisition_jobs WHERE id=?",
                (job["id"],)
            )).fetchone()
            if not current or current[0] not in ("paused", "running"):
                await db.rollback()
                raise AcquisitionControlError("The acquisition job is no longer resumable.")
            if current[2] and self._pid_alive(current[1]):
                await db.rollback()
                raise AcquisitionControlError(
                    "The acquisition worker is still active; try resuming again shortly.")
            await db.execute(
                """UPDATE acquisition_jobs SET status='running', worker_pid=?,
                   worker_active=1, error='', updated_at=CURRENT_TIMESTAMP WHERE id=?""",
                (os.getpid(), job["id"]),
            )
            await db.commit()
        return {"job_id": job["id"], "stage": job["stage"]}

    async def control(self, action: str) -> dict:
        job = await self.latest_job()
        if not job or job.get("status") not in ("running", "paused"):
            raise AcquisitionControlError("There is no active acquisition job.")
        if action == "pause":
            changed = await self._set_job(job["id"], "paused", active_only=True)
        elif action == "stop":
            changed = await self._set_job(
                job["id"], "cancelled", finished=True, active_only=True)
        else:
            raise AcquisitionControlError("Unknown acquisition action.", 400)
        if not changed:
            raise AcquisitionControlError("The acquisition job already finished.")
        await self.state.log_action(
            "acquisition_job_" + action, "dashboard", {"job_id": job["id"]})
        return {"job_id": job["id"], "status": "paused" if action == "pause" else "cancelled"}

    async def run(self, job_id: str) -> None:
        job = await self._job(job_id)
        if not job:
            return
        try:
            await self._execute(job)
            current = await self._job(job_id)
            if current and current["status"] == "running":
                progress = _json_object(current.get("progress_json", "{}"))
                processed = int(progress.get("processed") or 0)
                errors = int(progress.get("errors") or 0)
                if processed and errors >= processed:
                    failed = await self._set_job(
                        job_id, "failed", finished=True, only_if_running=True,
                        error=f"All {processed} items in this stage failed. "
                              "Each reason is recorded in the run log.")
                    if failed:
                        await self.state.log_action(
                            "acquisition_job_failed", "dashboard",
                            {"job_id": job_id, "stage": job["stage"],
                             "error": "all_items_failed", "processed": processed},
                        )
                    return
                completed = await self._set_job(
                    job_id, "completed", finished=True, only_if_running=True)
                if completed:
                    await self.state.log_action(
                        "acquisition_job_completed", "dashboard",
                        {"job_id": job_id, "stage": job["stage"]},
                    )
        except asyncio.CancelledError:
            await asyncio.shield(self._set_job(
                job_id, "paused", error="Worker stopped; resume explicitly.",
                only_if_running=True))
            raise
        except Exception as exc:
            from rflow.logsafety import redact

            message = redact(str(exc))[:300] or type(exc).__name__
            logger.exception("Acquisition stage %s failed", job["stage"])
            failed = await self._set_job(
                job_id, "failed", error=message, finished=True, only_if_running=True)
            if failed:
                await self.state.log_action(
                    "acquisition_job_failed", "dashboard",
                    {"job_id": job_id, "stage": job["stage"], "error": type(exc).__name__},
                )
        finally:
            await self._release_worker(job_id)

    async def _execute(self, job: dict) -> None:
        from rflow.operator_center import automation_allowed

        async def checkpoint(processed: int, total: int, **counts):
            current = await self._job(job["id"])
            if not current or current["status"] != "running":
                raise _JobStopped
            if (await self.state.get_setting("operator_center.pause_all")) == "1":
                await self._set_job(
                    job["id"], "paused",
                    error="Pause All is active; resume acquisition explicitly.",
                    only_if_running=True)
                raise _JobStopped
            if not await automation_allowed(
                self.state, STAGE_PERMISSIONS[job["stage"]], honor_pause_all=False
            ):
                await self._set_job(
                    job["id"], "paused",
                    error="The permission required for this stage was disabled.",
                    only_if_running=True)
                raise _JobStopped
            progress = _json_object(current["progress_json"])
            progress.update(processed=processed, total=total,
                            remaining=max(0, total - processed), **counts)
            await self._update_progress(job["id"], progress)

        try:
            await checkpoint(0, _json_object(job["progress_json"]).get("total", 0))
            result = await self._run_stage(job, checkpoint)
        except _JobStopped:
            return
        if result:
            await self._set_result(job["id"], result)

    async def _run_stage(self, job: dict, checkpoint) -> dict:
        stage = job["stage"]
        if stage == "profile":
            from rflow.pipeline import run_profile_stage

            total = await self.state.count_companies_needing_profile()
            limit = min(total, self.config.daily_workflow.profile_limit)
            processed = 0
            errors = 0
            skipped = 0

            async def profile_progress(_company_id, outcome, _observations):
                nonlocal processed, errors, skipped
                processed += 1
                errors += int(outcome == "failed")
                skipped += int(outcome == "review")
                try:
                    await checkpoint(processed, limit, errors=errors, skipped=skipped)
                except _JobStopped:
                    return

            async def profile_continue(_company_id):
                current = await self._job(job["id"])
                if not current or current["status"] != "running":
                    return False
                if (await self.state.get_setting("operator_center.pause_all")) == "1":
                    await self._set_job(
                        job["id"], "paused",
                        error="Pause All is active; resume acquisition explicitly.",
                        only_if_running=True)
                    return False
                from rflow.operator_center import automation_allowed
                if not await automation_allowed(
                    self.state, STAGE_PERMISSIONS[stage], honor_pause_all=False
                ):
                    await self._set_job(
                        job["id"], "paused",
                        error="The permission required for this stage was disabled.",
                        only_if_running=True)
                    return False
                return True

            _attempted, observations, run_id = await run_profile_stage(
                self.state, limit=limit, config=self.config,
                progress_callback=profile_progress,
                continue_callback=profile_continue,
            )
            return {"companies_processed": processed, "observations": observations,
                    "profile_run_id": run_id}

        if stage == "find_emails":
            from rflow.outreach import collect_public_contacts

            eligible_ids = set(_json_object(job["progress_json"]).get("eligible_ids", []))
            companies = await self.state.companies_needing_public_contacts(
                limit=self.config.daily_workflow.profile_limit)
            companies = [c for c in companies if c["id"] in eligible_ids]
            if "BUSINESS_CONTACT" not in await self.state.confirmed_signal_codes():
                raise AcquisitionControlError(
                    "Confirm the BUSINESS_CONTACT signal before collecting public emails.", 409)
            found = 0
            for index, company in enumerate(companies, start=1):
                await checkpoint(index - 1, len(companies), emails_found=found)
                created = await collect_public_contacts(
                    self.state, self.config, self.env, limit=1,
                    company_ids={company["id"]},
                )
                found += created
                await self.state.mark_prospects_checked(company["id"])
                await checkpoint(index, len(companies), emails_found=found)
            return {"companies_processed": len(companies), "emails_found": found}

        if stage == "verify_emails":
            from rflow.outreach import collect_public_contacts

            eligible_ids = set(_json_object(job["progress_json"]).get("eligible_ids", []))
            prospects = [p for p in await self._unverified_contacts(
                limit=self.config.daily_workflow.profile_limit)
                if p["id"] in eligible_ids]
            verified = 0
            for index, prospect in enumerate(prospects, start=1):
                await checkpoint(index - 1, len(prospects), emails_verified=verified)
                await collect_public_contacts(
                    self.state, self.config, self.env, limit=1,
                    company_ids={prospect["company_id"]},
                    email_address=prospect["email"], verify=True,
                )
                if await self._is_verified(prospect["id"]):
                    verified += 1
                await checkpoint(index, len(prospects), emails_verified=verified)
            return {"emails_processed": len(prospects), "emails_verified": verified}

        if stage == "draft":
            from rflow.agents.writer import Writer
            from rflow.ai_cost_control import CostControlManager
            from rflow.brain import Brain
            from rflow.config import load_env

            self.config.daily_workflow.enabled = True
            self.config.daily_workflow.mode = "draft"

            async def draft_progress(processed, total, created):
                await checkpoint(processed, total, drafts_generated=created)

            _brain = Brain(self.state, self.config.brain)
            _brain.budget_manager = CostControlManager(self.state)
            created = await Writer(
                _brain, self.state, self.config, load_env()
            ).run(max_prospects=self.config.daily_workflow.draft_target, manual=True,
                  progress_callback=draft_progress)
            return {"drafts_generated": created}

        if stage == "discover":
            from rflow.collectors.discover import build_queries, run_discovery
            from rflow.outreach import _discovery_budget

            queries = build_queries(self.config, depth=10, limit=10)
            provider, budget = await _discovery_budget(
                self.state, self.config, self.env, queries, datetime.now(UTC))

            async def discovery_continue():
                current = await self._job(job["id"])
                if not current or current["status"] != "running":
                    return False
                if (await self.state.get_setting("operator_center.pause_all")) == "1":
                    await self._set_job(
                        job["id"], "paused",
                        error="Pause All is active; resume acquisition explicitly.",
                        only_if_running=True)
                    return False
                from rflow.operator_center import automation_allowed
                if not await automation_allowed(
                    self.state, STAGE_PERMISSIONS[stage], honor_pause_all=False
                ):
                    await self._set_job(
                        job["id"], "paused",
                        error="The permission required for this stage was disabled.",
                        only_if_running=True)
                    return False
                return True

            async def discovery_progress(processed, total, cost):
                current = await self._job(job["id"])
                if not current or current["status"] != "running":
                    return
                progress = _json_object(current["progress_json"])
                progress.update(processed=processed, total=total,
                                remaining=max(0, total - processed), cost_usd=cost)
                await self._update_progress(job["id"], progress)

            report = await run_discovery(
                self.state, self.config, provider, queries, max_spend=budget,
                continue_callback=discovery_continue,
                progress_callback=discovery_progress,
            )
            cost = float(report.actual_cost or 0)
            current = await self._job(job["id"])
            if current and current["status"] == "running":
                await checkpoint(report.queries_ran, len(queries), cost_usd=cost,
                                 errors=len(report.errors))
            return report.as_dict()

        raise RuntimeError(f"Unsupported acquisition stage: {stage}")

    async def plan(self) -> dict:
        """Authoritative, single-source acquisition plan.

        Determines the next eligible stage and the exact records it would run
        on, without starting any work or contacting providers. This is the only
        place that decides which stage is next and which records are eligible;
        the dashboard and the Go endpoint both consume this result.
        """
        from rflow.operator_center import automation_status

        control = await automation_status(self.state)
        paused = bool(control.get("pause_all"))
        automations = control.get("automations", {})

        metrics = await self._metrics()
        blockers: list[str] = []
        if paused:
            blockers.append("Pause All is active.")

        confirmed = await self.state.confirmed_signal_codes()
        limit = self.config.daily_workflow.profile_limit

        def gate(stage: str) -> bool:
            item = automations.get(STAGE_PERMISSIONS[stage], {})
            return bool(item.get("enabled") and (not paused))

        def _plan_dict(stage: str, eligible_ids: list[str],
                       eligible_count: int | None = None) -> dict:
            if eligible_count is None:
                eligible_count = len(eligible_ids)
            perm = gate(stage)
            all_blockers = list(blockers)
            if not perm:
                all_blockers.append(
                    f"The permission required for {STAGE_LABELS.get(stage, stage)} is disabled.")
            can_start = eligible_count > 0 and not paused and perm and not blockers
            if eligible_count == 0:
                status = "idle"
            elif not can_start:
                status = "blocked"
            else:
                status = "ready"
            return {
                "next_stage": stage,
                "next_stage_label": STAGE_LABELS.get(stage, stage),
                "eligible_count": eligible_count,
                "processed_count": 0,
                "remaining_count": eligible_count,
                "status": status,
                "blockers": all_blockers,
                "metrics": metrics,
                "can_start": can_start,
                "eligible_ids": list(eligible_ids),
            }

        # ── Stage 2: Profile businesses whose profiles genuinely need it. ──
        # A fresh, validated profile is never reprofiled; only stale or never
        # read companies are offered.
        profile_companies = await self.state.companies_needing_profile(limit=limit)
        if profile_companies:
            return _plan_dict("profile", [c["id"] for c in profile_companies])

        # ── Stage 3: Find public emails for validated, profiled businesses. ──
        contact_companies = await self.state.companies_needing_public_contacts(limit=limit)
        if contact_companies:
            return _plan_dict("find_emails", [c["id"] for c in contact_companies])

        # ── Stage 4: Verify emails not yet checked under the verification policy. ──
        unverified = await self._unverified_contacts(limit=limit)
        if unverified and "BUSINESS_CONTACT" in confirmed:
            return _plan_dict("verify_emails", [r["id"] for r in unverified])

        # ── Stage 5: Write first emails for qualified, authorized records. ──
        writable = await self.state.writable_prospects(limit=self.config.daily_workflow.draft_target)
        if writable:
            return _plan_dict("draft", [p["id"] for p in writable])

        # ── Stage 1: Find businesses (discovery) — last resort only. ──
        from rflow.collectors.discover import build_queries
        try:
            queries = build_queries(self.config, depth=10, limit=10)
        except (ValueError, TypeError):
            queries = []
        return _plan_dict("discover", [], eligible_count=len(queries))

    async def _next_stage(self) -> tuple[str, int]:
        plan = await self.plan()
        return plan["next_stage"], plan["eligible_count"]

    async def _unverified_contacts(self, limit: int) -> list[dict]:
        from rflow.outreach import EMAIL_RE

        provider_ready = self._verification_ready()
        async with self.state._connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """SELECT p.id, p.company_id, p.email, c.verdict
                   FROM prospects p
                   LEFT JOIN outreach_email_checks c
                     ON c.company_id=p.company_id AND lower(c.email)=lower(p.email)
                   WHERE p.email_status IN ('guess', '')
                     AND p.email != '' AND p.source_url != ''
                     AND (c.email IS NULL OR (c.verdict='guess' AND ?))
                   ORDER BY p.created_at, p.id LIMIT ?""",
                (int(provider_ready), int(limit)),
            ) as cursor:
                rows = [dict(row) for row in await cursor.fetchall()]
        candidates = []
        from rflow.outreach import verifier_evidence_key

        for row in rows:
            if not EMAIL_RE.fullmatch(row["email"]):
                continue
            if (row["verdict"] == "guess"
                    and await self.state.get_setting(
                        verifier_evidence_key(row["company_id"], row["email"]))):
                continue
            candidates.append(row)
        return candidates

    async def _has_unverified_contacts(self) -> bool:
        async with self.state._connect() as db:
            row = await (await db.execute(
                """SELECT 1 FROM prospects
                   WHERE email_status IN ('guess', '') AND email != ''
                     AND source_url != '' LIMIT 1"""
            )).fetchone()
        return row is not None

    def _verification_ready(self) -> bool:
        strict = self.config.compliance.czech_outreach
        if strict.require_processor_review and (
            not strict.processor_reviewed or not strict.processor_evidence_ref.strip()
        ):
            return False
        provider_env_names = {
            "reoon": "reoon_api_key",
            "zerobounce": "zerobounce_api_key",
            "hunter": "hunter_api_key",
        }
        env_name = provider_env_names.get(strict.verifier)
        return bool(env_name and getattr(self.env, env_name, ""))

    def _verification_requirement(self) -> str:
        strict = self.config.compliance.czech_outreach
        if strict.require_processor_review and (
            not strict.processor_reviewed or not strict.processor_evidence_ref.strip()
        ):
            return "Third-party email verification is waiting for reviewed processor evidence."
        if not self._verification_ready():
            return "The selected email verifier is not configured in the environment."
        return ""

    async def _is_verified(self, prospect_id: str) -> bool:
        async with self.state._connect() as db:
            row = await (await db.execute(
                "SELECT email_status FROM prospects WHERE id=?", (prospect_id,)
            )).fetchone()
        return bool(row and row[0] == "verified")

    async def _reconcile_email_checks(self) -> None:
        async with self.state._connect() as db:
            rows = await (await db.execute(
                """SELECT p.id, p.email, c.verdict
                   FROM prospects p JOIN outreach_email_checks c
                     ON c.company_id=p.company_id AND lower(c.email)=lower(p.email)
                   WHERE p.email_status IN ('guess', '')
                     AND p.source_url=c.source_url
                     AND c.syntax_valid=1
                     AND (c.verdict='invalid' OR
                          (c.domain_valid=1 AND c.verdict IN ('verified','risky')))"""
            )).fetchall()
        for prospect_id, email, verdict in rows:
            await self.state.update_prospect_email(prospect_id, email, verdict)

    async def _metrics(self) -> dict:
        async with self.state._connect() as db:
            companies = await (await db.execute("SELECT COUNT(*) FROM companies")).fetchone()
            profiled = await (await db.execute(
                """SELECT COUNT(*) FROM companies c
                   JOIN profile_attempts p ON p.rowid=(
                     SELECT MAX(latest.rowid) FROM profile_attempts latest
                     WHERE latest.company_id=c.id)
                   WHERE p.status='completed' AND p.identity_status='validated'"""
            )).fetchone()
            email_counts = await (await db.execute(
                """SELECT COUNT(CASE WHEN email != '' THEN 1 END),
                          COUNT(CASE WHEN email_status='verified' THEN 1 END)
                   FROM prospects"""
            )).fetchone()
            drafts = await (await db.execute(
                """SELECT COUNT(*) FROM outbox
                   WHERE kind='sequence' AND step=1
                     AND status NOT IN ('rejected', 'cancelled')"""
            )).fetchone()
            costs = await (await db.execute(
                "SELECT COALESCE(SUM(cost_usd), 0) FROM runs "
                "WHERE stage='discover' AND date(started_at)=date('now','localtime')"
            )).fetchone()
        return {
            "businesses_total": int(companies[0]),
            "businesses_profiled": int(profiled[0]),
            "businesses_remaining": await self.state.count_companies_needing_profile(),
            "emails_found": int(email_counts[0]),
            "emails_verified": int(email_counts[1]),
            "drafts_generated": int(drafts[0]),
            "provider_cost_today_usd": float(costs[0] or 0),
        }

    async def _job(self, job_id: str) -> dict:
        async with self.state._connect() as db:
            db.row_factory = aiosqlite.Row
            row = await (await db.execute(
                "SELECT * FROM acquisition_jobs WHERE id=?", (job_id,)
            )).fetchone()
        return dict(row) if row else {}

    async def _set_job(self, job_id: str, status: str, *, error: str = "",
                       finished: bool = False, release_worker: bool = False,
                       only_if_running: bool = False, active_only: bool = False) -> bool:
        finished_at = datetime.now(UTC).isoformat() if finished else ""
        where = "AND status='running'" if only_if_running else (
            "AND status IN ('running','paused')" if active_only else "")
        async with self.state._connect() as db:
            cursor = await db.execute(
                """UPDATE acquisition_jobs SET status=?, error=?,
                   worker_pid=CASE WHEN ? THEN 0
                     WHEN ?='running' THEN ? ELSE worker_pid END,
                   worker_active=CASE WHEN ? THEN 0 ELSE worker_active END,
                   updated_at=CURRENT_TIMESTAMP, finished_at=? WHERE id=? """ + where,
                (status, error, int(release_worker), status, os.getpid(),
                 int(release_worker), finished_at, job_id),
            )
            await db.commit()
        return cursor.rowcount == 1

    async def _release_worker(self, job_id: str) -> None:
        async with self.state._connect() as db:
            await db.execute(
                """UPDATE acquisition_jobs SET worker_active=0, worker_pid=0,
                   updated_at=CURRENT_TIMESTAMP WHERE id=?""",
                (job_id,),
            )
            await db.commit()

    async def _recover_interrupted_job(self, job_id: str) -> None:
        async with self.state._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            row = await (await db.execute(
                "SELECT status, worker_pid, worker_active FROM acquisition_jobs WHERE id=?",
                (job_id,),
            )).fetchone()
            if row and row[2] and not self._pid_alive(row[1]):
                status = "paused" if row[0] == "running" else row[0]
                error = ("Interrupted by application shutdown; resume explicitly."
                         if row[0] == "running" else None)
                await db.execute(
                    """UPDATE acquisition_jobs SET status=?,
                       error=COALESCE(?, error), worker_active=0, worker_pid=0,
                       updated_at=CURRENT_TIMESTAMP WHERE id=?""",
                    (status, error, job_id),
                )
            await db.commit()

    async def _update_progress(self, job_id: str, progress: dict) -> None:
        async with self.state._connect() as db:
            await db.execute(
                """UPDATE acquisition_jobs SET progress_json=?, updated_at=CURRENT_TIMESTAMP
                   WHERE id=? AND status='running'""",
                (json.dumps(progress, ensure_ascii=False), job_id),
            )
            await db.commit()

    async def _set_result(self, job_id: str, result: dict) -> None:
        async with self.state._connect() as db:
            await db.execute(
                """UPDATE acquisition_jobs SET result_json=?, updated_at=CURRENT_TIMESTAMP
                   WHERE id=?""",
                (json.dumps(result, ensure_ascii=False, default=str), job_id),
            )
            await db.commit()

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        if not pid:
            return False
        try:
            os.kill(int(pid), 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True


class _JobStopped(Exception):
    pass
