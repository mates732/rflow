"""Controlled Recovery Protocol — canary decision engine + pause sources.

The engine decides whether ONE hypothetical canary first-touch may
proceed under an explicit operator authorization. It is wired into
``send_gateway.py`` Check 0 ONLY for bounce-originated pauses; it
never clears ``sending_paused``, never modifies historical bounce
data or the production metric, and creates no authorization by
itself (creation is an operator-only StateManager call; no agent,
scheduler or UI path creates one).

Hard policy (enforced at every layer, fail-closed):
- Authorization must exist, be unexpired, carry an explicit prospect
  allowlist, and stay within hard caps (total <= 3, Prague-day <= 1;
  the DailyGuard clamps again inside the reservation transaction).
- Pause source must be provably BOUNCE_GUARD. MANUAL_OPERATOR,
  DASHBOARD_OPERATOR, COMPLIANCE, SECURITY and UNKNOWN never pass.
- Contact must be VERIFIED with current evidence, Quality Gate
  APPROVED and current, not suppressed, no hard-bounce history, no
  consumed first-touch. FirstTouchGuard and DailyGuard still run
  unchanged after this branch.
- Any post-authorization bounce or uncertain canary outcome denies
  and lazily revokes the authorization (REVOKED audit event).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

ALLOW_CANARY = "ALLOW_CANARY"
DENY = "DENY"

PAUSE_BOUNCE_GUARD = "BOUNCE_GUARD"
PAUSE_MANUAL_OPERATOR = "MANUAL_OPERATOR"
PAUSE_DASHBOARD_OPERATOR = "DASHBOARD_OPERATOR"
PAUSE_COMPLIANCE = "COMPLIANCE"
PAUSE_SECURITY = "SECURITY"
PAUSE_UNKNOWN = "UNKNOWN"

PAUSE_SOURCES = frozenset({
    PAUSE_BOUNCE_GUARD, PAUSE_MANUAL_OPERATOR, PAUSE_DASHBOARD_OPERATOR,
    PAUSE_COMPLIANCE, PAUSE_SECURITY, PAUSE_UNKNOWN,
})
PAUSE_SOURCE_SETTING_KEY = "sending_paused_source"

REQUIRED_PREREQUISITES = (
    "root_causes_documented",
    "bounced_addresses_suppressed",
    "company_contact_verification_operational",
    "dkim_spf_evidence_available",
    "dmarc_monitoring_established",
    "compliance_requirements_satisfied",
)

_BLOCKING_FIRST_TOUCH = {"reserved", "sending", "sent", "uncertain"}
_CONSUMING_CANARY_STATES = ("reserved", "sending", "sent", "uncertain")
HARD_CANARY_TOTAL_CAP = 3
HARD_CANARY_DAILY_CAP = 1


def classify_pause_source(reason: str = "", stored_source: str = "") -> str:
    """Structured pause source: stored setting wins, else exact reason shape.

    The legacy latch predates the structured setting, so the bounce
    guard's exact generated reason prefix is accepted as provable
    BOUNCE_GUARD attribution. Anything unrecognized is UNKNOWN (deny).
    """
    stored = (stored_source or "").strip().upper()
    if stored in PAUSE_SOURCES:
        return stored
    text = (reason or "").strip()
    if text.startswith("30-day bounce rate"):
        return PAUSE_BOUNCE_GUARD
    if text == "paused from dashboard":
        return PAUSE_DASHBOARD_OPERATOR
    if text == "paused manually":
        return PAUSE_MANUAL_OPERATOR
    low = text.lower()
    if "compliance" in low:
        return PAUSE_COMPLIANCE
    if "security" in low or "statistics unavailable" in low:
        return PAUSE_SECURITY
    return PAUSE_UNKNOWN


def _parse_dt(raw: Any) -> datetime | None:
    if raw is None:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _fact(facts: dict, key: str, default=None):
    return facts.get(key, default)


def evaluate_canary_decision(
    authorization: dict | None,
    facts: dict,
    *,
    now: datetime | None = None,
) -> dict:
    """Pure decision over pre-gathered facts (no I/O, no side effects)."""
    moment = now or datetime.now(UTC)
    reasons: list[str] = []
    checks: dict[str, Any] = {}

    if not authorization:
        return {
            "decision": DENY,
            "reasons": ["no explicit operator recovery authorization"],
            "checks": checks,
            "metric": facts.get("metric"),
            "canary_sent_count": facts.get("canary_sent_count", 0),
            "canary_remaining": 0,
        }

    expires = _parse_dt(authorization.get("expires_at"))
    expired = expires is None or expires <= moment
    checks["authorization_expired"] = expired
    if expired:
        reasons.append("recovery authorization expired or lacks expiry")

    prereqs = authorization.get("prerequisites") or {}
    missing = [k for k in REQUIRED_PREREQUISITES if not prereqs.get(k)]
    checks["missing_prerequisites"] = missing
    if missing:
        reasons.append(f"prerequisites not evidenced: {', '.join(missing)}")

    # Explicit prospect allowlist (required, never implicit).
    if "allowlist_prospect_ids" not in authorization:
        reasons.append("authorization lacks an explicit prospect allowlist")
        allowlist: list[str] = []
    else:
        allowlist = [str(p) for p in (authorization.get("allowlist_prospect_ids") or [])]
    prospect_id = str(_fact(facts, "prospect_id") or "")
    checks["allowlisted"] = bool(prospect_id) and prospect_id in allowlist
    if not checks["allowlisted"]:
        reasons.append("prospect is not on the authorization allowlist")

    max_total = min(int(authorization.get("max_messages") or 0), HARD_CANARY_TOTAL_CAP)
    max_daily = min(int(authorization.get("max_daily_messages") or 0), HARD_CANARY_DAILY_CAP)
    used = int(facts.get("canary_sent_count") or 0)
    used_today = int(facts.get("canary_today_count") or 0)
    checks["canary_budget"] = {
        "max_total": max_total, "used": used,
        "max_daily": max_daily, "used_today": used_today,
    }
    if max_total <= 0 or max_daily <= 0:
        reasons.append("canary budget is zero/unset (fail-closed)")
    else:
        if used >= max_total:
            reasons.append("canary total budget exhausted (max 3)")
        if used_today >= max_daily:
            reasons.append("canary daily budget exhausted (max 1/Prague day)")

    pause_source = _fact(facts, "pause_source")
    checks["pause_source"] = pause_source
    if pause_source is not None and pause_source != PAUSE_BOUNCE_GUARD:
        reasons.append(
            f"pause source {pause_source} is never canary-bypassable "
            "(only BOUNCE_GUARD is eligible)"
        )
    if pause_source is None:
        reasons.append("pause source unattributed (deny)")

    if facts.get("bounce_after_authorization"):
        checks["bounce_after_authorization"] = True
        reasons.append(
            "bounce recorded after authorization — canary must stop and be reviewed"
        )
    if facts.get("uncertain_canary_outcome"):
        checks["uncertain_canary_outcome"] = True
        reasons.append("uncertain canary provider outcome — authorization must stop")

    if (facts.get("email_status") or "") != "verified":
        reasons.append(
            f"contact not VERIFIED (email_status={facts.get('email_status') or 'missing'})"
        )
    if facts.get("email_verification_current") is False:
        reasons.append("latest e-mail verification is not current VERIFIED")
    if (facts.get("prospect_status") or "") not in ("new", "queued"):
        reasons.append(
            "prospect not eligible for a first touch "
            f"(status={facts.get('prospect_status') or 'missing'})"
        )
    if facts.get("suppressed"):
        reasons.append("contact is suppressed")
    if facts.get("hard_bounce_history"):
        reasons.append("historical hard bounce (never send again)")
    ft_state = str(facts.get("first_touch_state") or "")
    if ft_state in _BLOCKING_FIRST_TOUCH:
        reasons.append(f"first-touch already consumed/in-flight (state={ft_state})")

    if authorization.get("require_gate_approval", True):
        gate = str(facts.get("quality_gate_decision") or "")
        checks["quality_gate_decision"] = gate or None
        if gate != "APPROVED":
            reasons.append(
                "canary requires Company Quality Gate APPROVED "
                f"(found: {gate or 'none'})"
            )
        elif facts.get("gate_current") is False:
            reasons.append("company verification behind the gate decision has expired")

    remaining = max(0, max_total - used) if max_total > 0 else 0
    return {
        "decision": ALLOW_CANARY if not reasons else DENY,
        "reasons": reasons or ["all canary prerequisites and per-contact checks pass"],
        "checks": checks,
        "metric": facts.get("metric"),
        "canary_sent_count": used,
        "canary_today_count": used_today,
        "canary_remaining": remaining,
        "authorization_id": authorization.get("id") or "",
    }




def _pget(prospect: Any, key: str, default: str = "") -> str:
    if isinstance(prospect, dict):
        return str(prospect.get(key) or default)
    return str(getattr(prospect, key, "") or default)


async def _gather_facts(state_mgr, authorization: dict | None, prospect) -> dict:
    """Read-only fact gathering from a StateManager (temp or prod)."""
    email = _pget(prospect, "email").strip().lower()
    facts: dict[str, Any] = {
        "prospect_id": _pget(prospect, "id"),
        "email_status": _pget(prospect, "email_status"),
        "prospect_status": _pget(prospect, "status"),
        "suppressed": False,
        "hard_bounce_history": False,
        "first_touch_state": "",
        "quality_gate_decision": "",
        "gate_current": False,
        "email_verification_current": None,
        "canary_sent_count": 0,
        "canary_today_count": 0,
        "bounce_after_authorization": False,
        "uncertain_canary_outcome": False,
        "metric": None,
        "pause_source": PAUSE_UNKNOWN,
    }

    # Pause source (structured setting wins; legacy reason is parsed).
    try:
        reason = await state_mgr.get_setting("sending_paused") or ""
        stored = await state_mgr.get_setting(PAUSE_SOURCE_SETTING_KEY) or ""
    except Exception:
        reason, stored = "", ""
    facts["pause_source"] = classify_pause_source(reason, stored)

    suppressed = False
    for name in ("is_contact_suppressed", "is_suppressed"):
        fn = getattr(state_mgr, name, None)
        if fn is None:
            continue
        try:
            if await fn(email):
                suppressed = True
        except Exception:
            suppressed = True  # fail closed
    facts["suppressed"] = suppressed

    bfn = getattr(state_mgr, "contact_bounce_history", None)
    if bfn is not None:
        try:
            history = await bfn(email)
            facts["hard_bounce_history"] = any(
                (b.get("bounce_class") or "") == "hard" for b in (history or [])
            )
        except Exception:
            facts["hard_bounce_history"] = True  # fail closed

    ft_fn = getattr(state_mgr, "first_touch_state_for", None)
    if ft_fn is not None:
        try:
            facts["first_touch_state"] = str(await ft_fn(email) or "")
        except Exception:
            facts["first_touch_state"] = "uncertain"

    gate_fn = getattr(state_mgr, "get_latest_quality_gate", None)
    if gate_fn is not None:
        try:
            gate = await gate_fn(
                company_id=_pget(prospect, "company_id"),
                prospect_id=_pget(prospect, "id"),
            )
            if isinstance(gate, dict):
                facts["quality_gate_decision"] = str(gate.get("decision") or "")
        except Exception:
            facts["quality_gate_decision"] = "UNKNOWN"

    cv_fn = getattr(state_mgr, "get_latest_company_verification", None)
    if cv_fn is not None:
        try:
            latest = await cv_fn(
                company_id=_pget(prospect, "company_id"),
                prospect_id=_pget(prospect, "id"),
            )
            exp = _parse_dt((latest or {}).get("expires_at"))
            facts["gate_current"] = bool(latest and exp is not None and exp > datetime.now(UTC))
        except Exception:
            facts["gate_current"] = False

    ev_fn = getattr(state_mgr, "latest_verification_for_email", None)
    if ev_fn is not None:
        try:
            evh = await ev_fn(email)
        except Exception:
            evh = None
        if evh is not None:
            exp = _parse_dt(evh.get("expires_at"))
            verified_fresh = (
                str(evh.get("verification_state") or "") == "provider_verified"
                and exp is not None and exp > datetime.now(UTC)
            )
            facts["email_verification_current"] = bool(verified_fresh)

    metric_fn = getattr(state_mgr, "recent_delivery_feedback", None)
    if metric_fn is not None:
        try:
            facts["metric"] = await metric_fn(window_days=30)
        except Exception:
            facts["metric"] = None

    if authorization:
        created_at = str(authorization.get("created_at") or "")
        auth_id = str(authorization.get("id") or "")
        env = getattr(state_mgr, "environment", "production")
        prague_today = datetime.now(ZoneInfo("Europe/Prague")).date().isoformat()
        try:
            async with state_mgr._connect() as db:
                placeholders = ",".join("?" for _ in _CONSUMING_CANARY_STATES)
                row = await (await db.execute(
                    "SELECT COUNT(*) FROM canary_reservations "
                    f"WHERE environment=? AND authorization_id=? AND state IN ({placeholders})",
                    (env, auth_id, *_CONSUMING_CANARY_STATES),
                )).fetchone()
                facts["canary_sent_count"] = int(row[0] or 0) if row else 0
                row = await (await db.execute(
                    "SELECT COUNT(*) FROM canary_reservations "
                    f"WHERE environment=? AND authorization_id=? AND prague_date=? AND state IN ({placeholders})",
                    (env, auth_id, prague_today, *_CONSUMING_CANARY_STATES),
                )).fetchone()
                facts["canary_today_count"] = int(row[0] or 0) if row else 0
                row = await (await db.execute(
                    "SELECT COUNT(*) FROM canary_reservations "
                    "WHERE environment=? AND authorization_id=? AND state='uncertain'",
                    (env, auth_id),
                )).fetchone()
                facts["uncertain_canary_outcome"] = bool(row and row[0])
                brow = await (await db.execute(
                    "SELECT COUNT(*) FROM actions WHERE action_type='bounce' "
                    "AND environment=? AND created_at>=?",
                    (env, created_at),
                )).fetchone()
                facts["bounce_after_authorization"] = bool(brow and brow[0])
        except Exception:
            # Authorization store unreadable: fail closed everywhere.
            facts["canary_sent_count"] = int(authorization.get("max_messages") or 0)
            facts["bounce_after_authorization"] = True
            facts["uncertain_canary_outcome"] = True
    return facts


async def evaluate_recovery_for_prospect(
    state_mgr,
    authorization: dict | None,
    prospect,
    *,
    now: datetime | None = None,
) -> dict:
    """Canary decision for one prospect (used by gateway Check 0).

    Side effect (audit only): if the facts show a post-authorization
    bounce or an uncertain canary outcome, the authorization is
    lazily REVOKED via an append-only event. Never sends, never
    touches ``sending_paused``.
    """
    if prospect is None:
        return {
            "decision": DENY,
            "reasons": ["prospect not found"],
            "checks": {},
            "metric": None,
            "canary_sent_count": 0,
            "canary_remaining": 0,
        }
    facts = await _gather_facts(state_mgr, authorization or {}, prospect) \
        if authorization else await _gather_facts(state_mgr, None, prospect)
    decision = evaluate_canary_decision(authorization, facts, now=now)
    if authorization and decision["decision"] == DENY and (
        facts.get("bounce_after_authorization") or facts.get("uncertain_canary_outcome")
    ):
        revoke = getattr(state_mgr, "revoke_canary_authorization", None)
        if revoke is not None:
            try:
                reason = (
                    "post_authorization_bounce" if facts.get("bounce_after_authorization")
                    else "uncertain_canary_outcome"
                )
                stamp = (now or datetime.now(UTC)).isoformat()
                await revoke(str(authorization.get("id") or ""),
                             reason=reason, operator="system", created_at=stamp)
            except Exception:
                pass  # denial already fail-closed; revoke is best-effort audit
    return decision

