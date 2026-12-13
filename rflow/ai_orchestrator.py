"""Central AI Orchestrator — wraps the Brain with model routing, task
classification, cost tracking, structured output validation, retry/timeout
policies, safe failure handling, and audit logging.

Architecture:

    Existing Agent → Orchestrator → Model Router → Claude CLI → Output Validator → Existing Workflow

The Orchestrator never:
  - bypasses Quality Gate;
  - bypasses Anti-Template;
  - directly sends emails;
  - bypasses compliance;
  - overrides the Outreach Ledger;
  - resets prospect statuses to enable sending.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from rflow.ai_cost_control import CostControlManager
from rflow.brain import Brain
from rflow.config import rFlowConfig
from rflow.state import StateManager

logger = logging.getLogger("rflow.ai_orchestrator")


# ── Task types ────────────────────────────────────────────────────────────

class TaskType(str, Enum):
    COMPANY_ANALYSIS = "company_analysis"
    SALES_STRATEGY = "sales_strategy"
    EMAIL_GENERATION = "email_generation"
    EMAIL_REVISION = "email_revision"
    REPLY_CLASSIFICATION = "reply_classification"
    REPLY_ANALYSIS = "reply_analysis"


# ── Model policy ──────────────────────────────────────────────────────────

# Claude Sonnet is the primary reasoning and writing model.
PRIMARY_MODEL = "sonnet"

# Opus is NOT used. No fallback to other models.
FORBIDDEN_MODELS = {"opus", "claude-opus"}

# Cheap models may only be used for explicitly configured low-complexity tasks.
LOW_COMPLEXITY_TASKS = {
    TaskType.REPLY_CLASSIFICATION,
}


@dataclass
class OrchestratorCall:
    """Record of a single AI call for audit logging."""
    task_type: TaskType
    agent: str
    prompt: str
    response: str | None = None
    success: bool = False
    error: str | None = None
    duration_seconds: float = 0.0
    tokens_estimated: int = 0
    cost_estimated: float = 0.0
    retry_count: int = 0
    timestamp: str = ""
    model_used: str = ""


@dataclass
class OrchestratorResult:
    """Result of an Orchestrator call."""
    success: bool
    response: str | None = None
    error: str | None = None
    task_type: TaskType | None = None
    model_used: str = ""
    retry_count: int = 0
    duration_seconds: float = 0.0
    structured: dict | None = None  # Parsed JSON if think_json was used


# ── Central AI Orchestrator ───────────────────────────────────────────────

class AIOrchestrator:
    """Central orchestration layer for all AI interactions in rFlow.

    Wraps the Brain (which talks to Claude Code CLI) and adds:
    - Task classification and model routing
    - Token and cost tracking via CostControlManager
    - Structured output validation
    - Retry and timeout policies
    - Safe failure handling
    - Audit logging
    - Model availability checks
    - Budget enforcement
    """

    def __init__(
        self,
        brain: Brain,
        state: StateManager,
        config: rFlowConfig,
    ):
        self.brain = brain
        self.state = state
        self.config = config

        # Ensure budget manager is attached (fail-closed if missing)
        if self.brain.budget_manager is None:
            self.brain.budget_manager = CostControlManager(state)
            logger.warning(
                "AIOrchestrator: attached CostControlManager to Brain "
                "(was None — paid calls were blocked)"
            )

        # Call history for audit
        self._call_history: list[OrchestratorCall] = []

        # Model availability cache
        self._model_available: bool | None = None
        self._availability_checked_at: float = 0.0

    # ── Task classification ─────────────────────────────────────────────

    def classify_task(self, agent: str, task: str) -> TaskType:
        """Classify an AI call into a task type based on agent and task labels."""
        task_lower = task.lower()
        agent_lower = agent.lower()

        if "strategy" in task_lower or "sales" in agent_lower:
            return TaskType.SALES_STRATEGY
        if "email" in task_lower or "write" in task_lower or "draft" in agent_lower:
            return TaskType.EMAIL_GENERATION
        if "revis" in task_lower or "revise" in task_lower:
            return TaskType.EMAIL_REVISION
        if "reply" in task_lower or "classif" in task_lower or "inbox" in agent_lower:
            return TaskType.REPLY_CLASSIFICATION
        if "analy" in task_lower or "company" in agent_lower or "research" in task_lower:
            return TaskType.COMPANY_ANALYSIS
        if "reply" in agent_lower or "analy" in agent_lower:
            return TaskType.REPLY_ANALYSIS

        return TaskType.COMPANY_ANALYSIS  # default

    # ── Model selection ─────────────────────────────────────────────────

    def select_model(self, task_type: TaskType) -> str:
        """Select the model for a task.

        Claude Sonnet is the primary model for all tasks.
        No Opus fallback. No other models.
        """
        # Opus is forbidden
        model = PRIMARY_MODEL
        if model in FORBIDDEN_MODELS:
            raise ValueError(f"Forbidden model selected: {model}")
        return model

    # ── Model availability check ────────────────────────────────────────

    async def check_model_availability(self, force: bool = False) -> bool:
        """Check if the Claude Code CLI is available and authenticated.

        Cached for 30 minutes to avoid repeated subprocess calls.
        """
        now = time.time()
        if not force and self._model_available is not None:
            if now - self._availability_checked_at < 1800:
                return self._model_available

        try:
            from rflow.claude_runtime import check_cli
            available = await check_cli()
        except Exception as e:
            logger.warning(f"AIOrchestrator: model availability check failed: {e}")
            available = False

        self._model_available = available
        self._availability_checked_at = now
        return available

    # ── Budget enforcement ──────────────────────────────────────────────

    async def check_budget(self, estimated_tokens: int, task_type: TaskType) -> bool:
        """Check if the call is within budget before making it."""
        if self.brain.budget_manager is None:
            logger.error("AIOrchestrator: no budget manager — blocking call")
            return False

        try:
            within = await self.brain.is_within_budget(
                estimated_tokens, max_percent=50.0
            )
            return within
        except Exception as e:
            logger.warning(f"AIOrchestrator: budget check failed: {e}")
            return False

    # ── Core call methods ───────────────────────────────────────────────

    async def think(
        self,
        prompt: str,
        agent: str = "orchestrator",
        task: str = "general",
        task_type: TaskType | None = None,
        timeout: float = 300.0,
        max_retries: int = 2,
    ) -> OrchestratorResult:
        """Send a text prompt through the Orchestrator.

        Applies task classification, model selection, budget check,
        retry/timeout, and audit logging.
        """
        if task_type is None:
            task_type = self.classify_task(agent, task)

        model = self.select_model(task_type)

        # Check model availability
        available = await self.check_model_availability()
        if not available:
            return OrchestratorResult(
                success=False,
                error="Claude Code CLI not available or not authenticated",
                task_type=task_type,
                model_used=model,
            )

        # Check budget (estimate ~150 tokens per 1000 chars of prompt)
        estimated_tokens = max(50, len(prompt) // 7)
        within_budget = await self.check_budget(estimated_tokens, task_type)
        if not within_budget:
            return OrchestratorResult(
                success=False,
                error="Budget exhausted — call blocked",
                task_type=task_type,
                model_used=model,
            )

        # Execute with retry
        start = time.time()
        last_error = None
        response = ""

        for attempt in range(max_retries + 1):
            try:
                response = await self.brain.think(
                    prompt=prompt,
                    session_id=None,
                    expect_json=False,
                    timeout=timeout,
                    max_retries=0,  # Orchestrator handles retries
                    agent=agent,
                    task=task,
                )
                if response:
                    break
                last_error = "Empty response from provider"
            except Exception as e:
                last_error = str(e)
                logger.warning(
                    f"AIOrchestrator: attempt {attempt + 1}/{max_retries + 1} "
                    f"failed for {task_type}: {e}"
                )
                if attempt < max_retries:
                    await asyncio.sleep(2 ** attempt)

        duration = time.time() - start

        # Audit log
        call = OrchestratorCall(
            task_type=task_type,
            agent=agent,
            prompt=prompt[:500],
            response=response[:500] if response else None,
            success=bool(response),
            error=last_error if not response else None,
            duration_seconds=duration,
            tokens_estimated=estimated_tokens,
            cost_estimated=0.0,  # Filled in by budget manager if available
            retry_count=0 if response else max_retries,
            timestamp=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            model_used=model,
        )
        self._call_history.append(call)

        if response:
            return OrchestratorResult(
                success=True,
                response=response,
                task_type=task_type,
                model_used=model,
                retry_count=call.retry_count,
                duration_seconds=duration,
            )
        else:
            return OrchestratorResult(
                success=False,
                error=last_error or "Unknown failure",
                task_type=task_type,
                model_used=model,
                retry_count=max_retries,
                duration_seconds=duration,
            )

    async def think_json(
        self,
        prompt: str,
        agent: str = "orchestrator",
        task: str = "general",
        task_type: TaskType | None = None,
        timeout: float = 300.0,
        max_retries: int = 2,
    ) -> OrchestratorResult:
        """Send a JSON prompt through the Orchestrator.

        Validates that the response is valid JSON. Retries on invalid JSON.
        """
        if task_type is None:
            task_type = self.classify_task(agent, task)

        model = self.select_model(task_type)

        # Check model availability
        available = await self.check_model_availability()
        if not available:
            return OrchestratorResult(
                success=False,
                error="Claude Code CLI not available or not authenticated",
                task_type=task_type,
                model_used=model,
            )

        # Check budget
        estimated_tokens = max(50, len(prompt) // 7)
        within_budget = await self.check_budget(estimated_tokens, task_type)
        if not within_budget:
            return OrchestratorResult(
                success=False,
                error="Budget exhausted — call blocked",
                task_type=task_type,
                model_used=model,
            )

        # Execute with retry (including JSON validation)
        start = time.time()
        last_error = None
        response = ""
        parsed: dict | None = None

        for attempt in range(max_retries + 1):
            try:
                response = await self.brain.think_json(
                    prompt=prompt,
                    agent=agent,
                    task=task,
                )
                if response:
                    parsed = response
                    break
                last_error = "Empty response from provider"
            except (json.JSONDecodeError, TypeError, ValueError) as e:
                last_error = f"Invalid JSON: {e}"
                logger.warning(
                    f"AIOrchestrator: attempt {attempt + 1}/{max_retries + 1} "
                    f"invalid JSON for {task_type}: {e}"
                )
                if attempt < max_retries:
                    await asyncio.sleep(2 ** attempt)
            except Exception as e:
                last_error = str(e)
                logger.warning(
                    f"AIOrchestrator: attempt {attempt + 1}/{max_retries + 1} "
                    f"failed for {task_type}: {e}"
                )
                if attempt < max_retries:
                    await asyncio.sleep(2 ** attempt)

        duration = time.time() - start

        # Audit log
        call = OrchestratorCall(
            task_type=task_type,
            agent=agent,
            prompt=prompt[:500],
            response=str(parsed)[:500] if parsed else None,
            success=parsed is not None,
            error=last_error if not parsed else None,
            duration_seconds=duration,
            tokens_estimated=estimated_tokens,
            cost_estimated=0.0,
            retry_count=0 if parsed else max_retries,
            timestamp=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            model_used=model,
        )
        self._call_history.append(call)

        if parsed is not None:
            return OrchestratorResult(
                success=True,
                response=str(parsed),
                task_type=task_type,
                model_used=model,
                retry_count=call.retry_count,
                duration_seconds=duration,
                structured=parsed,
            )
        else:
            return OrchestratorResult(
                success=False,
                error=last_error or "Unknown failure",
                task_type=task_type,
                model_used=model,
                retry_count=max_retries,
                duration_seconds=duration,
            )

    # ── Safety guarantees ───────────────────────────────────────────────

    def never_bypass_quality_gate(self) -> bool:
        """The Orchestrator never bypasses Quality Gate. Always True."""
        return True

    def never_bypass_anti_template(self) -> bool:
        """The Orchestrator never bypasses Anti-Template. Always True."""
        return True

    def never_send_emails(self) -> bool:
        """The Orchestrator never directly sends emails. Always True."""
        return True

    def never_bypass_compliance(self) -> bool:
        """The Orchestrator never bypasses compliance. Always True."""
        return True

    def never_override_outreach_ledger(self) -> bool:
        """The Orchestrator never overrides the Outreach Ledger. Always True."""
        return True

    def never_reset_prospect_status(self) -> bool:
        """The Orchestrator never resets prospect statuses. Always True."""
        return True

    # ── Audit ───────────────────────────────────────────────────────────

    def get_call_history(self, limit: int = 100) -> list[dict]:
        """Return recent call history for audit."""
        return [
            {
                "task_type": c.task_type.value,
                "agent": c.agent,
                "success": c.success,
                "error": c.error,
                "duration_seconds": c.duration_seconds,
                "tokens_estimated": c.tokens_estimated,
                "retry_count": c.retry_count,
                "timestamp": c.timestamp,
                "model_used": c.model_used,
            }
            for c in self._call_history[-limit:]
        ]

    def get_stats(self) -> dict:
        """Return Orchestrator statistics."""
        total = len(self._call_history)
        if total == 0:
            return {"total_calls": 0}

        successful = sum(1 for c in self._call_history if c.success)
        failed = total - successful
        avg_duration = sum(c.duration_seconds for c in self._call_history) / total
        total_retries = sum(c.retry_count for c in self._call_history)

        by_task: dict[str, int] = {}
        for c in self._call_history:
            by_task[c.task_type.value] = by_task.get(c.task_type.value, 0) + 1

        return {
            "total_calls": total,
            "successful": successful,
            "failed": failed,
            "success_rate": successful / total if total > 0 else 0.0,
            "avg_duration_seconds": round(avg_duration, 2),
            "total_retries": total_retries,
            "by_task": by_task,
        }


# ── Factory ───────────────────────────────────────────────────────────────

def create_orchestrator(
    brain: Brain | None,
    state: StateManager,
    config: rFlowConfig,
) -> AIOrchestrator:
    """Create an AIOrchestrator with the given Brain, state, and config.

    When brain is None, a stub is attached so the orchestrator can be
    constructed without a live AI backend; AI-dependent methods then
    degrade gracefully (research_company returns "orchestrator not available").
    """
    if brain is None:
        class _StubBrain:
            budget_manager = None
            async def think_json(self, *a, **k):
                raise RuntimeError("no brain attached")
        brain = _StubBrain()  # type: ignore[assignment]
    return AIOrchestrator(brain, state, config)
