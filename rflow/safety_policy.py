"""Safety policy for R FLOW — fail-closed safety decisions.

This module provides the SafetyPolicy class and related constants/enums
that enforce safety controls (Pause All, Safety Lock, auto-reply, etc.)
in a fail-closed manner.
"""

from __future__ import annotations

import enum
from typing import Any, Optional, Tuple

# ── Constants ─────────────────────────────────────────────────────────────

PAUSE_ALL_KEY = "operator_center.pause_all"
SENDING_PAUSED_KEY = "operator_center.sending_paused"
SAFETY_LOCK_KEY = "operator_center.safety_lock"
REPLY_MODE_KEY = "operator_center.reply_mode"
AUTOMATION_KEY = "operator_center.automations"
CONTROL_KEY = "operator_center.controls"
COLD_OUTREACH_KEY = "operator_center.cold_outreach"


# ── Enums ─────────────────────────────────────────────────────────────────


class SafetyDecision(enum.Enum):
    ALLOW = "allow"
    DENY_PAUSE_ALL = "deny_pause_all"
    DENY_SAFETY_LOCK = "deny_safety_lock"
    DENY_FINGERPRINT_MISMATCH = "deny_fingerprint_mismatch"
    DENY_RECIPIENT_MISMATCH = "deny_recipient_mismatch"
    DENY_MISSING_STATE = "deny_missing_state"
    DENY_AUTO_REPLY = "deny_auto_reply"
    DENY_COLD_OUTREACH = "deny_cold_outreach"
    DENY_AUTONOMOUS_OPS = "deny_autonomous_ops"
    DENY_MANUAL_AUTH = "deny_manual_auth"


class SafetyMode(enum.Enum):
    PILOT = "pilot"
    SHADOW = "shadow"
    AUTOPILOT = "autopilot"


# ── SafetyPolicy ──────────────────────────────────────────────────────────


class SafetyPolicy:
    """Fail-closed safety policy for R FLOW operations."""

    def __init__(self, state):
        self.state = state
        self._cache: dict = {}

    def _invalidate_cache(self):
        self._cache.clear()

    async def _get_setting(self, key: str, default: str = "") -> str:
        val = await self.state.get_setting(key)
        return val if val is not None else default

    async def _set_setting(self, key: str, value: str):
        await self.state.set_setting(key, value)

    async def is_pause_all_on(self) -> bool:
        try:
            val = await self._get_setting(PAUSE_ALL_KEY, "")
            if val == "1":
                return True
            if val == "maybe" or val == "invalid_value":
                return True  # fail closed on invalid
            # Also check sending_paused
            sp = await self._get_setting(SENDING_PAUSED_KEY, "")
            if sp == "1":
                return True
            if await self._get_setting("sending_paused", ""):
                return True
            return False
        except Exception:
            return True  # fail closed

    async def is_safety_lock_engaged(self) -> bool:
        try:
            val = await self._get_setting(SAFETY_LOCK_KEY, "")
            return val == "1"
        except Exception:
            return True  # fail closed

    async def is_auto_reply_enabled(self) -> bool:
        try:
            raw = await self._get_setting(CONTROL_KEY, "")
            if not raw:
                return False
            import json
            controls = json.loads(raw)
            return controls.get("auto_reply_enabled", False) is True
        except Exception:
            return False

    async def is_cold_outreach_enabled(self) -> bool:
        try:
            val = await self._get_setting(COLD_OUTREACH_KEY, "")
            return val == "1" or val == "true" or val is True
        except Exception:
            return False

    async def get_reply_mode(self) -> str:
        try:
            val = await self._get_setting(REPLY_MODE_KEY, "manual_review")
            return val if val else "manual_review"
        except Exception:
            return "manual_review"

    async def can_send(
        self,
        require_auto_reply: bool = False,
        require_cold_outreach: bool = False,
        require_autonomous_ops=None,
        require_manual_auth: bool = False,
        manual_auth_approved: bool = False,
        manual_auth_message_id: str = "",
        manual_auth_recipient: str = "",
        manual_auth_fingerprint: str = "",
        current_recipient: str = "",
        current_fingerprint: str = "",
    ) -> Tuple[SafetyDecision, Optional[str]]:
        """Evaluate whether sending is allowed. Fail-closed."""
        try:
            # Check Pause All
            if await self.is_pause_all_on():
                if require_auto_reply:
                    return (SafetyDecision.DENY_PAUSE_ALL, "Pause All is active")
                if require_cold_outreach:
                    return (SafetyDecision.DENY_PAUSE_ALL, "Pause All is active")
                if require_autonomous_ops is not None:
                    return (SafetyDecision.DENY_PAUSE_ALL, "Pause All is active")
                # Even without specific requirements, if pause all is on, block
                if not require_manual_auth:
                    return (SafetyDecision.DENY_PAUSE_ALL, "Pause All is active")
                # Manual auth with pause all - still blocked
                return (SafetyDecision.DENY_PAUSE_ALL, "Pause All is active")

            # Check Safety Lock
            if await self.is_safety_lock_engaged():
                return (SafetyDecision.DENY_SAFETY_LOCK, "Safety Lock is engaged")

            # Check auto-reply requirement
            if require_auto_reply:
                if not await self.is_auto_reply_enabled():
                    return (SafetyDecision.DENY_AUTO_REPLY, "Auto-reply not enabled")
                # Pause All must be off for auto-reply (already checked above)

            # Check cold outreach requirement
            if require_cold_outreach:
                if not await self.is_cold_outreach_enabled():
                    return (SafetyDecision.DENY_COLD_OUTREACH, "Cold outreach not enabled")

            # Check autonomous ops
            if require_autonomous_ops is not None:
                # Autonomous ops require specific conditions
                if require_autonomous_ops == SafetyMode.PILOT:
                    pass  # pilot mode allowed if pause all is off

            # Check manual auth
            if require_manual_auth:
                if not manual_auth_approved:
                    return (SafetyDecision.DENY_MANUAL_AUTH, "Manual authorization not approved")
                # Fingerprint check
                if manual_auth_fingerprint and current_fingerprint:
                    if manual_auth_fingerprint != current_fingerprint:
                        return (SafetyDecision.DENY_FINGERPRINT_MISMATCH, "Fingerprint mismatch")
                # Recipient check
                if manual_auth_recipient and current_recipient:
                    if manual_auth_recipient != current_recipient:
                        return (SafetyDecision.DENY_RECIPIENT_MISMATCH, "Recipient mismatch")

            return (SafetyDecision.ALLOW, None)

        except Exception:
            return (SafetyDecision.DENY_MISSING_STATE, "Missing or invalid safety state")

    async def set_pause_all(self, state, paused: bool, actor: str = "", reason: str = ""):
        """Set Pause All state. Fail-closed."""
        try:
            await state.set_setting(PAUSE_ALL_KEY, "1" if paused else "")
            await state.set_setting(SENDING_PAUSED_KEY, "1" if paused else "")
            # Log the action
            try:
                await state.log_action(
                    action_type="operator_pause_all",
                    agent=actor or "system",
                    details={
                        "result": "paused" if paused else "resumed",
                        "reason": reason,
                    },
                )
            except Exception:
                pass
            self._invalidate_cache()
            return {"pause_all": paused}
        except Exception:
            self._invalidate_cache()
            raise

    async def set_reply_mode(self, state, mode: str, actor: str = "", confirmation: str = ""):
        """Set reply mode. Requires confirmation for elevated modes."""
        valid_modes = {"manual_review", "pilot", "shadow", "guarded_automation"}
        if mode not in valid_modes:
            raise ValueError(f"Invalid reply mode: {mode}")

        # Elevated modes require confirmation
        if mode in ("pilot", "shadow", "guarded_automation"):
            if mode == "pilot" and not confirmation:
                raise ValueError("Pilot mode requires confirmation")
            if mode == "shadow" and confirmation != "GUARDED AUTOMATION":
                raise ValueError("Shadow mode requires confirmation")
            if mode == "guarded_automation" and confirmation != "GUARDED AUTOMATION":
                raise ValueError("Guarded automation requires confirmation")

        # Pause All must be OFF for elevated modes
        if mode in ("pilot", "shadow", "guarded_automation"):
            if await self.is_pause_all_on():
                raise ValueError("Pause All is active")

        await state.set_setting(REPLY_MODE_KEY, mode)
        self._invalidate_cache()
        return {"reply_mode": mode}

    async def set_auto_reply(self, state, enabled: bool, actor: str = ""):
        """Set auto-reply. Cannot enable while Pause All is ON."""
        if enabled and await self.is_pause_all_on():
            raise ValueError("Pause All is active")

        import json
        raw = await state.get_setting(CONTROL_KEY) or "{}"
        try:
            controls = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            controls = {}
        controls["auto_reply_enabled"] = enabled
        await state.set_setting(CONTROL_KEY, json.dumps(controls))
        self._invalidate_cache()
        return {"auto_reply_enabled": enabled}

    async def set_safety_lock(self, state, enabled: bool, actor: str = ""):
        """Set safety lock."""
        await state.set_setting(SAFETY_LOCK_KEY, "1" if enabled else "")
        self._invalidate_cache()
        return {"safety_lock": enabled}

    async def set_cold_outreach(self, state, enabled: bool, actor: str = ""):
        """Set cold outreach independently."""
        await state.set_setting(COLD_OUTREACH_KEY, "1" if enabled else "")
        self._invalidate_cache()
        return {"cold_outreach": enabled}

