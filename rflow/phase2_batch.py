"""Phase-2 paid-call batch runner with a hard provider budget (defect 7).

Minimal, operator-driven execution layer over
``rflow.company_intelligence.research_company``:

- explicit company allowlist, explicit company-count ceiling, explicit
  provider-call budget, explicit per-company candidate cap;
- concurrency fixed to 1 (enforced; anything else is rejected);
- the budget is checked atomically (lock + reserve-before-call) at the
  single provider boundary — a call that would exceed the budget is
  never delegated;
- every provider attempt and company outcome is appended to an
  auditable ledger (in memory and, optionally, JSONL on disk);
- resume skips companies with a ``company_done`` ledger entry or a fresh
  company-verification cache row;
- ``dry_run=True`` uses discover-only research and never invokes any
  provider (the runner does not even wrap one);
- no implicit allowlist expansion and no automatic next batch: the
  runner processes exactly the allowlist it was constructed with.

This module performs no I/O against production by itself and creates no
operator approval. Constructing/running it is an explicit operator act.
"""

from __future__ import annotations

import json
import threading
from dataclasses import asdict, is_dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, Sequence

from rflow.company_intelligence import (
    ProviderBudgetExhausted,
    research_company,
    validate_approved_emails,
)


class BudgetedProvider:
    """Thread-safe provider wrapper enforcing a hard invocation budget.

    The counter is reserved under a lock *before* delegating, so
    concurrent callers can never exceed the budget. When the next call
    would exceed it, :class:`ProviderBudgetExhausted` is raised and the
    wrapped provider is not invoked.
    """

    def __init__(
        self,
        delegate,
        *,
        budget: int,
        on_attempt: Callable[[str], None] | None = None,
        on_outcome: Callable[[str, Any], None] | None = None,
    ):
        self._delegate = delegate
        self.budget = budget
        self._count = 0
        self._lock = threading.Lock()
        self._on_attempt = on_attempt
        self._on_outcome = on_outcome
        self.name = getattr(delegate, "name", type(delegate).__name__)

    @property
    def used(self) -> int:
        with self._lock:
            return self._count

    @property
    def remaining(self) -> int:
        return max(0, self.budget - self.used)

    async def verify(self, email: str):
        with self._lock:
            if self._count >= self.budget:
                raise ProviderBudgetExhausted(
                    f"provider budget exhausted ({self._count}/{self.budget})"
                )
            self._count += 1
            attempt_no = self._count
        if self._on_attempt is not None:
            self._on_attempt(email)
        result = await self._delegate.verify(email)
        if self._on_outcome is not None:
            self._on_outcome(email, result)
        return result


class Phase2BatchRunner:
    """Sequential, budget-guarded research over an explicit allowlist."""

    def __init__(
        self,
        state_mgr,
        *,
        company_allowlist: Sequence[str],
        max_companies: int,
        max_provider_calls: int,
        max_candidates_per_company: int = 3,
        concurrency: int = 1,
        ledger_path: str | Path | None = None,
        email_provider=None,
        fetcher=None,
        mx_checker=None,
        icp_industries=(),
        reconcile_uncertain: bool = False,
        approved_emails=None,
    ):
        if concurrency != 1:
            raise ValueError("Phase-2 batch concurrency is fixed to 1")
        allowlist = [str(c) for c in company_allowlist]
        if not allowlist:
            raise ValueError("company_allowlist must be non-empty")
        if len(set(allowlist)) != len(allowlist):
            raise ValueError("company_allowlist contains duplicates")
        if max_companies < 1:
            raise ValueError("max_companies must be >= 1")
        if len(allowlist) > max_companies:
            raise ValueError(
                f"allowlist of {len(allowlist)} companies exceeds "
                f"max_companies={max_companies}; refusing implicit expansion"
            )
        if max_provider_calls < 0:
            raise ValueError("max_provider_calls must be >= 0")
        if max_candidates_per_company < 1:
            raise ValueError("max_candidates_per_company must be >= 1")
        self.sm = state_mgr
        self.company_allowlist = allowlist
        self.max_companies = max_companies
        self.max_provider_calls = max_provider_calls
        self.max_candidates_per_company = max_candidates_per_company
        self.concurrency = concurrency
        self.ledger_path = Path(ledger_path) if ledger_path else None
        self._delegate_provider = email_provider
        self._fetcher = fetcher
        self._mx_checker = mx_checker
        self.icp_industries = tuple(icp_industries or ())
        self.reconcile_uncertain = reconcile_uncertain
        # Fail-closed allowlist validation at construction (when supplied).
        # Paid runs additionally require a non-None map whose keys exactly
        # equal the company allowlist (checked in run() before any provider).
        self._approved_map = (
            validate_approved_emails(approved_emails)
            if approved_emails is not None else None
        )
        self.ledger: list[dict] = []
        self._seq = 0
        self._done_companies: set[str] = set()
        if self.ledger_path and self.ledger_path.exists():
            for line in self.ledger_path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                self.ledger.append(entry)
                self._seq = max(self._seq, int(entry.get("seq") or 0))
                if entry.get("event") == "company_done" and entry.get("company_id"):
                    self._done_companies.add(str(entry["company_id"]))
        self.budgeted_provider: BudgetedProvider | None = None

    # -- ledger ---------------------------------------------------------
    def _record(self, event: str, company_id: str = "", **detail: Any) -> dict:
        self._seq += 1
        entry = {
            "seq": self._seq,
            "ts": datetime.now(UTC).isoformat(),
            "event": event,
            "company_id": company_id,
            **detail,
        }
        self.ledger.append(entry)
        if self.ledger_path is not None:
            self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
            with self.ledger_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return entry

    # -- helpers --------------------------------------------------------
    async def _company_dict(self, company_id: str) -> dict | None:
        getter = getattr(self.sm, "get_company", None)
        if getter is None:
            return None
        company = await getter(company_id)
        if company is None:
            return None
        if isinstance(company, dict):
            return company
        if is_dataclass(company):
            return asdict(company)
        return dict(vars(company))

    async def _first_prospect_id(self, company_id: str) -> str:
        resolver = getattr(self.sm, "get_prospects_by_company", None)
        if resolver is not None:
            try:
                rows = await resolver(company_id)
            except Exception:
                rows = []
            if rows:
                first = rows[0]
                pid = first.get("id") if isinstance(first, dict) else getattr(first, "id", "")
                return str(pid or "")
            return ""
        connect = getattr(self.sm, "_connect", None)
        if connect is None:
            return ""
        environment = getattr(self.sm, "environment", "production")
        async with connect() as db:
            async with db.execute(
                "SELECT id FROM prospects WHERE company_id = ? AND environment = ? "
                "ORDER BY created_at ASC LIMIT 1",
                (company_id, environment),
            ) as cursor:
                row = await cursor.fetchone()
        if row is None:
            return ""
        try:
            return str(row["id"])
        except Exception:
            return str(row[0])

    # -- execution ------------------------------------------------------
    async def run(self, *, dry_run: bool = False) -> dict:
        if not dry_run:
            # Paid mode is fail-closed: no explicit operator-approved map,
            # or a map that does not exactly cover the company allowlist,
            # means zero provider calls (raise before wrapping/delegating).
            if self._approved_map is None:
                raise ValueError(
                    "approved_emails is required for a paid run (fail-closed); "
                    "use dry_run=True for a preview without an allowlist"
                )
            if set(self._approved_map) != set(self.company_allowlist):
                raise ValueError(
                    "approved_emails company keys must exactly equal the "
                    f"company allowlist (approved={sorted(self._approved_map)}, "
                    f"allowlist={sorted(self.company_allowlist)})"
                )
        if dry_run:
            provider = None  # structurally cannot invoke any provider
        else:
            if self._delegate_provider is None:
                raise ValueError(
                    "email_provider is required for a paid run; "
                    "use dry_run=True for a preview"
                )
            self.budgeted_provider = BudgetedProvider(
                self._delegate_provider,
                budget=self.max_provider_calls,
                on_attempt=lambda email: self._record(
                    "provider_attempt", email=email,
                    calls_used=self.budgeted_provider.used,
                ),
            )
            provider = self.budgeted_provider

        summary: dict[str, Any] = {
            "dry_run": dry_run,
            "companies": [],
            "halted": False,
            "halt_reason": None,
            "provider_calls_used": 0,
            "max_provider_calls": self.max_provider_calls,
        }
        self._record("batch_start", dry_run=dry_run,
                     allowlist=list(self.company_allowlist),
                     approved_emails_enforced=self._approved_map is not None)

        for company_id in self.company_allowlist:
            if company_id in self._done_companies and not dry_run:
                self._record("company_skipped_resume", company_id)
                summary["companies"].append(
                    {"company_id": company_id, "status": "skipped_resume"})
                continue
            company = await self._company_dict(company_id)
            if company is None:
                self._record("company_missing", company_id)
                summary["halted"] = True
                summary["halt_reason"] = f"company not found: {company_id}"
                summary["companies"].append(
                    {"company_id": company_id, "status": "missing"})
                break
            prospect_id = await self._first_prospect_id(company_id)
            self._record("company_start", company_id, prospect_id=prospect_id)
            try:
                result = await research_company(
                    self.sm,
                    company,
                    prospect_id,
                    fetcher=self._fetcher,
                    email_provider=provider,
                    icp_industries=self.icp_industries,
                    mx_checker=self._mx_checker,
                    max_verify_candidates=self.max_candidates_per_company,
                    discover_only=dry_run,
                    reconcile_uncertain=self.reconcile_uncertain,
                    approved_emails=self._approved_map,
                )
            except ProviderBudgetExhausted:
                self._record("budget_exhausted", company_id,
                             calls_used=self.budgeted_provider.used
                             if self.budgeted_provider else 0)
                self._record("company_interrupted", company_id,
                             reason="provider_budget_exhausted")
                summary["halted"] = True
                summary["halt_reason"] = "provider_budget_exhausted"
                summary["companies"].append(
                    {"company_id": company_id, "status": "interrupted_budget"})
                break
            used = self.budgeted_provider.used if self.budgeted_provider else 0
            entry = {
                "company_id": company_id,
                "status": "dry_run_preview" if dry_run else "done",
                "decision": result.get("decision"),
                "cached": result.get("cached"),
                "external_calls": result.get("external_calls"),
                "persisted": result.get("persisted"),
                "selected_email": result.get("selected_email"),
                "provider_calls_used_total": used,
            }
            if dry_run:
                entry["candidates"] = result.get("candidates")
                entry["expected_provider_calls_upper_bound"] = (
                    result.get("expected_provider_calls_upper_bound"))
                entry["not_operator_approved_emails"] = result.get(
                    "not_operator_approved_emails")
                entry["approved_emails_enforced"] = result.get(
                    "approved_emails_enforced")
            summary["companies"].append(entry)
            if not dry_run:
                self._record(
                    "company_done", company_id,
                    decision=result.get("decision"),
                    provider_calls_used_total=used,
                )
                self._done_companies.add(company_id)
            else:
                self._record("company_preview_done", company_id)

        summary["provider_calls_used"] = (
            self.budgeted_provider.used if self.budgeted_provider else 0)
        self._record(
            "batch_end", halted=summary["halted"],
            halt_reason=summary["halt_reason"],
            provider_calls_used=summary["provider_calls_used"],
        )
        return summary


__all__ = ["BudgetedProvider", "Phase2BatchRunner", "ProviderBudgetExhausted"]
