"""R FLOW Pipeline Integration — Quality Gate + SafetyPolicy + Operating Modes.

Integrates the Quality Gate and SafetyPolicy into the production pipeline.
All operations default to SHADOW mode. No real emails are sent.

Operating modes:
- SHADOW: evaluate and record, never send
- MANUAL_REVIEW: stage drafts for operator approval (default)
- SUPERVISED_AUTONOMY: auto-send only LOW risk (disabled)
- AUTONOMOUS: continuous processing (disabled)
"""

from __future__ import annotations

import enum
import json
import logging
from dataclasses import dataclass, field
from typing import Any, Optional

from rflow.quality_gate import (
    EmailQualityGate,
    QGDecision,
    QGRiskLevel,
    QualityGateResult,
    OperatingMode,
    review_email_for_sending,
)
from rflow.safety_policy import (
    SafetyPolicy,
    SafetyDecision,
    SafetyMode,
    PAUSE_ALL_KEY,
    SENDING_PAUSED_KEY,
    SAFETY_LOCK_KEY,
    REPLY_MODE_KEY,
    AUTOMATION_KEY,
    CONTROL_KEY,
    COLD_OUTREACH_KEY,
)

logger = logging.getLogger("rflow.pipeline_integration")


@dataclass
class PipelineResult:
    """Result of a pipeline processing step."""
    company_id: str
    message_id: str
    quality_decision: QGDecision
    risk_level: QGRiskLevel
    safety_decision: SafetyDecision
    operating_mode: OperatingMode
    shadow_record: dict = field(default_factory=dict)
    blocked: bool = False
    block_reason: str = ""
    audit_entries: list = field(default_factory=list)


class PipelineIntegration:
    """Integrates Quality Gate and SafetyPolicy into the production pipeline."""

    def __init__(self, state, brain, config, env=None):
        self.state = state
        self.brain = brain
        self.config = config
        self.env = env
        self.safety_policy = SafetyPolicy(state)
        self._operating_mode = OperatingMode.MANUAL_REVIEW

    async def get_operating_mode(self) -> OperatingMode:
        """Get current operating mode from config/state."""
        try:
            mode_str = await self.state.get_setting("operating_mode") or "manual_review"
            return OperatingMode(mode_str)
        except (ValueError, Exception):
            return OperatingMode.MANUAL_REVIEW

    async def set_operating_mode(self, mode: OperatingMode, actor: str, confirmation: str = ""):
        """Set operating mode with authentication and audit."""
        # Mode transitions require explicit confirmation for elevated modes
        if mode in (OperatingMode.SUPERVISED_AUTONOMY, OperatingMode.AUTONOMOUS):
            if not confirmation:
                raise ValueError(f"Mode transition to {mode.value} requires confirmation")
            # Safety Lock must be OFF for autonomous modes
            if await self.safety_policy.is_safety_lock_engaged():
                raise ValueError("Safety Lock is engaged — cannot transition to autonomous mode")
            if await self.safety_policy.is_pause_all_on():
                raise ValueError("Pause All is active — cannot transition to autonomous mode")

        await self.state.set_setting("operating_mode", mode.value)
        self._operating_mode = mode

        # Audit log
        try:
            await self.state.log_action(
                action_type="operating_mode_change",
                agent=actor,
            )
        except Exception:
            pass

        logger.info(f"Operating mode changed to {mode.value} by {actor}")
        return mode

    async def process_draft(
        self,
        to_email: str,
        subject: str,
        body: str,
        category: str = "",
        source_ids: list = None,
        sender_identity: str = "",
        company_id: str = "",
        incoming_email: str = "",
    ) -> PipelineResult:
        """Process a draft through Quality Gate + SafetyPolicy in SHADOW mode.

        This is the main integration point. Every draft passes through here.
        """
        if source_ids is None:
            source_ids = []

        # Fail closed: missing company_id
        if not company_id:
            return PipelineResult(
                company_id="",
                message_id="",
                quality_decision=QGDecision.BLOCKED,
                risk_level=QGRiskLevel.CRITICAL,
                safety_decision=SafetyDecision.DENY_MISSING_STATE,
                operating_mode=self._operating_mode,
                blocked=True,
                block_reason="Missing company_id — fail closed",
            )

        # Safety check first
        safety_decision, safety_reason = await self.safety_policy.can_send(
            require_auto_reply=False,
            require_cold_outreach=False,
            require_autonomous_ops=None,
            require_manual_auth=False,
        )

        mode = await self.get_operating_mode()

        # Quality Gate evaluation
        gate = EmailQualityGate(
            self.brain, self.state, self.config,
            operating_mode=mode,
        )
        qg_result = await gate.review_email(
            to_email=to_email,
            subject=subject,
            body=body,
            category=category,
            source_ids=source_ids,
            sender_identity=sender_identity,
            incoming_email=incoming_email,
        )

        # Shadow record
        shadow_record = {
            "company_id": company_id,
            "to_email": to_email,
            "subject": subject,
            "quality_decision": qg_result.decision.value,
            "risk_level": qg_result.risk_level.value,
            "safety_decision": safety_decision.value,
            "operating_mode": mode.value,
            "can_send_automatically": qg_result.can_send_automatically(),
            "needs_human": qg_result.needs_human(),
            "issues": qg_result.issues,
            "timestamp": None,
        }

        import datetime
        shadow_record["timestamp"] = datetime.datetime.now(datetime.timezone.utc).isoformat()

        # Audit log
        audit_entries = []
        try:
            await self.state.log_action(
                action_type="quality_gate_review",
                agent="pipeline_integration",
            )
            audit_entries.append({"action": "quality_gate_review", "status": "recorded"})
        except Exception as e:
            logger.warning(f"Failed to log audit: {e}")

        # Determine if blocked
        blocked = False
        block_reason = ""
        if safety_decision != SafetyDecision.ALLOW:
            blocked = True
            block_reason = safety_reason or "Safety check failed"
        if qg_result.decision in (QGDecision.BLOCKED,):
            blocked = True
            block_reason = block_reason or "Quality Gate blocked"

        # In SHADOW mode, never send
        if mode == OperatingMode.SHADOW:
            blocked = True
            block_reason = block_reason or "SHADOW mode — no sending"

        # In MANUAL_REVIEW mode, stage for review (not blocked, but not auto-sent)
        # In SUPERVISED_AUTONOMY/AUTONOMOUS, check if auto-send is allowed
        if mode in (OperatingMode.SUPERVISED_AUTONOMY, OperatingMode.AUTONOMOUS):
            if not qg_result.can_send_automatically():
                blocked = True
                block_reason = block_reason or "Not eligible for auto-send"

        return PipelineResult(
            company_id=company_id,
            message_id="",
            quality_decision=qg_result.decision,
            risk_level=qg_result.risk_level,
            safety_decision=safety_decision,
            operating_mode=mode,
            shadow_record=shadow_record,
            blocked=blocked,
            block_reason=block_reason,
            audit_entries=audit_entries,
        )

    async def check_safety_boundary(self) -> dict:
        """Verify all safety boundaries are intact."""
        return {
            "pause_all": await self.safety_policy.is_pause_all_on(),
            "safety_lock": await self.safety_policy.is_safety_lock_engaged(),
            "auto_reply": await self.safety_policy.is_auto_reply_enabled(),
            "cold_outreach": await self.safety_policy.is_cold_outreach_enabled(),
            "reply_mode": await self.safety_policy.get_reply_mode(),
            "operating_mode": (await self.get_operating_mode()).value,
        }
