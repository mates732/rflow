"""ICF Scorer Worker — Scores prospects on 4 ICF dimensions.

Job type: icf_score
Payload: {prospect_id?, company_id?, batch_size?, force_recalculate?}
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from rflow.config import rFlowConfig
from rflow.icf_scorer import ICFScorer
from rflow.state import StateManager
from rflow.workers.base_worker import BaseWorker, WorkerConfig

logger = logging.getLogger("rflow.workers.icf_scorer")


class IcfScorerWorker(BaseWorker):
    """Worker that scores prospects on ICP Fit, Contactability, Purchase Intent, Operational Fit."""

    @property
    def job_type(self) -> str:
        return "icf_score"

    def __init__(
        self,
        state: StateManager,
        config: rFlowConfig,
        worker_config: WorkerConfig | None = None,
    ):
        if worker_config is None:
            worker_config = WorkerConfig(
                worker_type="icf_scorer",
                environment=state.environment,
                max_concurrent_jobs=5,
                poll_interval=10.0,
            )
        super().__init__(state, config, worker_config)
        self.scorer = ICFScorer(state, config)

    async def process_job(self, job) -> dict:
        """Process an ICF scoring job."""
        payload = job.payload
        prospect_id = payload.get("prospect_id")
        company_id = payload.get("company_id")
        batch_size = payload.get("batch_size", 50)
        force_recalculate = payload.get("force_recalculate", False)

        results = []

        if prospect_id:
            # Score single prospect
            result = await self.scorer.score_prospect(prospect_id)
            results.append({
                "prospect_id": result.prospect_id,
                "total_score": result.total_score,
                "dimensions": {
                    "icp_fit": result.icp_fit.score,
                    "contactability": result.contactability.score,
                    "purchase_intent": result.purchase_intent.score,
                    "operational_fit": result.operational_fit.score,
                },
            })
        elif company_id:
            # Score all prospects for a company
            prospects = await self.state.get_prospects_by_company(company_id)
            for prospect in prospects[:batch_size]:
                try:
                    result = await self.scorer.score_prospect(prospect["id"])
                    results.append({
                        "prospect_id": result.prospect_id,
                        "total_score": result.total_score,
                        "dimensions": {
                            "icp_fit": result.icp_fit.score,
                            "contactability": result.contactability.score,
                            "purchase_intent": result.purchase_intent.score,
                            "operational_fit": result.operational_fit.score,
                        },
                    })
                except Exception as e:
                    logger.error(f"Failed to score prospect {prospect['id']}: {e}")
        else:
            # Batch score prospects needing scoring
            prospect_ids = await self._get_prospects_needing_score(batch_size, force_recalculate)
            if prospect_ids:
                score_results = await self.scorer.score_batch(prospect_ids)
                for result in score_results:
                    results.append({
                        "prospect_id": result.prospect_id,
                        "total_score": result.total_score,
                        "dimensions": {
                            "icp_fit": result.icp_fit.score,
                            "contactability": result.contactability.score,
                            "purchase_intent": result.purchase_intent.score,
                            "operational_fit": result.operational_fit.score,
                        },
                    })

        return {
            "scored_count": len(results),
            "results": results,
        }

    async def _get_prospects_needing_score(self, limit: int, force: bool) -> list[str]:
        """Get prospect IDs that need ICF scoring."""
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
                # Get all prospects in environment
                if is_pg:
                    cur = conn.cursor()
                    cur.execute("""
                        SELECT p.id FROM rflow.prospects p
                        WHERE p.environment = %s
                        ORDER BY p.created_at DESC
                        LIMIT %s
                    """, (self.worker_config.environment, limit))
                    rows = cur.fetchall()
                    cur.close()
                else:
                    cur = conn.cursor()
                    cur.execute("""
                        SELECT id FROM prospects
                        WHERE environment = ?
                        ORDER BY created_at DESC
                        LIMIT ?
                    """, (self.worker_config.environment, limit))
                    rows = cur.fetchall()
                return [r[0] if is_pg else r["id"] for r in rows]
            else:
                # Get prospects without scores or with stale scores (>7 days)
                if is_pg:
                    cur = conn.cursor()
                    cur.execute("""
                        SELECT p.id FROM rflow.prospects p
                        LEFT JOIN rflow.prospect_scores ps ON ps.prospect_id = p.id
                        WHERE p.environment = %s
                            AND (ps.prospect_id IS NULL
                                 OR ps.updated_at < NOW() - INTERVAL '7 days'
                                 OR ps.total_score = 0)
                        ORDER BY p.created_at DESC
                        LIMIT %s
                    """, (self.worker_config.environment, limit))
                    rows = cur.fetchall()
                    cur.close()
                else:
                    cur = conn.cursor()
                    cur.execute("""
                        SELECT p.id FROM prospects p
                        LEFT JOIN prospect_scores ps ON ps.prospect_id = p.id
                        WHERE p.environment = ?
                            AND (ps.prospect_id IS NULL
                                 OR ps.updated_at < datetime('now', '-7 days')
                                 OR ps.total_score = 0)
                        ORDER BY p.created_at DESC
                        LIMIT ?
                    """, (self.worker_config.environment, limit))
                    rows = cur.fetchall()
                return [r[0] if is_pg else r["id"] for r in rows]
        finally:
            conn.close()