"""Decision-Maker Worker — Selects and verifies decision-makers for companies.

Job type: decision_maker_select
Payload: {company_id?, batch_size?, force_reprocess?}
"""

from __future__ import annotations

import logging
from typing import Any

from rflow.config import rFlowConfig
from rflow.decision_maker_selector import DecisionMakerSelector
from rflow.state import StateManager
from rflow.workers.base_worker import BaseWorker, WorkerConfig

logger = logging.getLogger("rflow.workers.decision_maker")


class DecisionMakerWorker(BaseWorker):
    """Worker that selects and verifies decision-makers for companies."""

    @property
    def job_type(self) -> str:
        return "decision_maker_select"

    def __init__(
        self,
        state: StateManager,
        config: rFlowConfig,
        worker_config: WorkerConfig | None = None,
    ):
        if worker_config is None:
            worker_config = WorkerConfig(
                worker_type="decision_maker_selector",
                environment=state.environment,
                max_concurrent_jobs=5,
                poll_interval=10.0,
            )
        super().__init__(state, config, worker_config)
        self.selector = DecisionMakerSelector(state, config)

    async def process_job(self, job) -> dict:
        """Process a decision-maker selection job."""
        payload = job.payload
        company_id = payload.get("company_id")
        batch_size = payload.get("batch_size", 50)
        force_reprocess = payload.get("force_reprocess", False)

        results = []

        if company_id:
            # Process single company
            result = await self.selector.select_for_company(company_id)
            results.append({
                "company_id": result.company_id,
                "contacts_processed": result.contacts_processed,
                "primary_dm_id": result.primary_dm_id,
                "primary_dm_role": result.primary_dm_role,
                "primary_dm_verification_state": result.primary_dm_verification_state,
                "primary_dm_confidence": result.primary_dm_confidence,
            })
        else:
            # Batch process companies needing decision-maker selection
            company_ids = await self._get_companies_needing_dm_selection(batch_size, force_reprocess)
            if company_ids:
                selection_results = await self.selector.select_batch(company_ids)
                for result in selection_results:
                    results.append({
                        "company_id": result.company_id,
                        "contacts_processed": result.contacts_processed,
                        "primary_dm_id": result.primary_dm_id,
                        "primary_dm_role": result.primary_dm_role,
                        "primary_dm_verification_state": result.primary_dm_verification_state,
                        "primary_dm_confidence": result.primary_dm_confidence,
                    })

        return {
            "processed_count": len(results),
            "results": results,
        }

    async def _get_companies_needing_dm_selection(self, limit: int, force: bool) -> list[str]:
        """Get company IDs that need decision-maker selection."""
        db_path = self.state.db_path

        if db_path.startswith("pg:"):
            from rflow.postgres_backend import PostgresBackend
            backend = PostgresBackend()
            conn = backend.connect_sync(db_path[3:], timeout=30.0)
            is_pg = True
        else:
            import sqlite3
            from rflow.database_config import validate_sqlite_path
            conn = sqlite3.connect(validate_sqlite_path(db_path), timeout=30.0)
            conn.row_factory = sqlite3.Row
            is_pg = False

        try:
            if force:
                # Get all companies with contacts in environment
                if is_pg:
                    cur = conn.cursor()
                    cur.execute("""
                        SELECT DISTINCT c.id FROM rflow.companies c
                        JOIN rflow.contacts ct ON ct.company_id = c.id
                        WHERE c.environment = %s
                        ORDER BY c.created_at DESC
                        LIMIT %s
                    """, (self.worker_config.environment, limit))
                    rows = cur.fetchall()
                    cur.close()
                else:
                    cur = conn.cursor()
                    cur.execute("""
                        SELECT DISTINCT c.id FROM companies c
                        JOIN contacts ct ON ct.company_id = c.id
                        WHERE c.environment = ?
                        ORDER BY c.created_at DESC
                        LIMIT ?
                    """, (self.worker_config.environment, limit))
                    rows = cur.fetchall()
                return [r[0] if is_pg else r["id"] for r in rows]
            else:
                # Get companies where contacts lack decision-maker info or have stale data
                if is_pg:
                    cur = conn.cursor()
                    cur.execute("""
                        SELECT DISTINCT c.id FROM rflow.companies c
                        JOIN rflow.contacts ct ON ct.company_id = c.id
                        WHERE c.environment = %s
                            AND (
                                ct.decision_maker_role IS NULL OR ct.decision_maker_role = '' 
                                OR ct.decision_maker_role = 'unknown'
                                OR ct.verification_state IS NULL OR ct.verification_state = 'unverified'
                                OR ct.updated_at < NOW() - INTERVAL '30 days'
                            )
                        ORDER BY c.created_at DESC
                        LIMIT %s
                    """, (self.worker_config.environment, limit))
                    rows = cur.fetchall()
                    cur.close()
                else:
                    cur = conn.cursor()
                    cur.execute("""
                        SELECT DISTINCT c.id FROM companies c
                        JOIN contacts ct ON ct.company_id = c.id
                        WHERE c.environment = ?
                            AND (
                                ct.decision_maker_role IS NULL OR ct.decision_maker_role = '' 
                                OR ct.decision_maker_role = 'unknown'
                                OR ct.verification_state IS NULL OR ct.verification_state = 'unverified'
                                OR ct.updated_at < datetime('now', '-30 days')
                            )
                        ORDER BY c.created_at DESC
                        LIMIT ?
                    """, (self.worker_config.environment, limit))
                    rows = cur.fetchall()
                return [r[0] if is_pg else r["id"] for r in rows]
        finally:
            conn.close()