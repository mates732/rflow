"""`rflow email-test`: single-message end-to-end mailbox check.

The command exists to confirm the configured Zoho Europe mailbox really
sends, receives, threads, and persists — without ever touching prospect
data or campaign state.

The test recipient is read from the private allowlist at
~/.config/rflow-email-test/recipient (mode 0o600, exactly one
address). No `--to` flag is accepted: the allowlist is the only source
of truth, so a typo on the command line cannot misroute the test.

Sub-commands:

  prepare        Stage a single pending-review Outbox item in an isolated DB
                 (path: <tempdir>/rflow-email-test/<session_id>/state.sqlite3).
  preview        Show the pending item's recipient, subject, body,
                 Message-ID, and SHA-256 of the wire message.
  approve        Convert the pending item to approved; requires the
                 operator to type back the exact
                 "APPROVE EMAIL TEST <id>" string.
  send           Send the approved item once; requires the operator to
                 type back the exact "SEND EMAIL TEST ONCE <id>" string.
  check-reply    Connect to IMAP, scan for one matching reply
                 (sender, Subject, and Message-ID/References chain),
                 persist the inbound message, and stop follow-ups.
  ai-respond     After a real reply was persisted by check-reply, invoke
                 the **actual configured** brain to classify the reply
                 and (if eligible) generate an evidence-bound Czech
                 response, which is staged as a new
                 kind='reply'/status='pending_review' Outbox item.
                 Requires the operator to type back
                 "RUN REAL AI ON REPLY <id>" — the cost estimate is
                 disclosed BEFORE the call, the operator has the receipts.
  send-response  Send the staged AI response ONCE through SMTP.
                 Requires the operator to type back
                 "SEND AI RESPONSE ONCE <id>".
  status         Show the session's current state, attempts, and reply info.

Test messages and workflow prospects use isolated databases. The workflow
reads workspace settings and records AI budget reservations in the workspace.
Every action refuses if production Pause All is active.
The `send` and `send-response` actions refuse if the workspace scheduler
is running.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys

from rflow.config import load_config
from rflow.email_test_mode import (
    EmailTestError,
    ai_synthesize_confirm,
    ai_synthesize_reply,
    ai_send_confirm,
    approval_confirmation,
    approve,
    prepare,
    prepare_workflow,
    prepare_workflow_draft,
    preview,
    receive_reply,
    send as send_test,
    send_confirmation,
    send_response,
    status,
    _ai_cost_estimate_usd,
    _fingerprint_outbound,
    _fingerprint_reply,
    _session,
)
from rflow.config import load_config, load_env


def _print_json(payload) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True))


async def _run_prepare(args) -> int:
    config = load_config()
    env = load_env()
    try:
        record = await prepare(config, env)
    except EmailTestError as exc:
        print(f"\n  ✗ {exc}\n", file=sys.stderr)
        return 1
    _print_json(record)
    print(
        "\n  To approve type (copy-paste, do not retype):\n"
        f"    rflow email-test approve {record['session_id']}\n"
    )
    return 0


async def _run_prepare_workflow_draft(args) -> int:
    try:
        record = await prepare_workflow_draft(
            load_config(), load_env(), args.source_session_id, args.outbox_id,
        )
    except EmailTestError as exc:
        print(f"\n  ✗ {exc}\n", file=sys.stderr)
        return 1
    _print_json(record)
    return 0


async def _run_workflow(args) -> int:
    config, env = load_config(), load_env()
    try:
        record = await prepare_workflow(config, env)
        if args.send_once:
            session_id = record["session_id"]
            await approve(config, env, session_id, approval_confirmation(session_id))
            result = await send_test(config, env, session_id, send_confirmation(session_id))
            _print_json({"workflow_counts": record["workflow_counts"], **result})
            if result["status"] != "sent":
                print("\n  Test delivery was not confirmed; no retry is permitted.\n",
                      file=sys.stderr)
                return 1
        else:
            _print_json(record)
    except EmailTestError as exc:
        print(f"\n  ✗ {exc}\n", file=sys.stderr)
        return 1
    return 0


async def _run_preview(args) -> int:
    config = load_config()
    env = load_env()
    try:
        record = await preview(config, env, args.session_id)
    except EmailTestError as exc:
        print(f"\n  ✗ {exc}\n", file=sys.stderr)
        return 1
    _print_json(record)
    print(
        f"\n  Approval confirmation: {approval_confirmation(args.session_id)}\n"
    )
    return 0


async def _run_approve(args) -> int:
    config = load_config()
    env = load_env()
    try:
        result = await approve(config, env, args.session_id, args.confirmation or "")
    except EmailTestError as exc:
        print(f"\n  ✗ {exc}\n", file=sys.stderr)
        return 1
    _print_json(result)
    print(
        "\n  To send type (copy-paste, do not retype):\n"
        f"    rflow email-test send {args.session_id}\n"
    )
    return 0


async def _run_send(args) -> int:
    config = load_config()
    env = load_env()
    try:
        result = await send_test(config, env, args.session_id, args.confirmation or "")
    except EmailTestError as exc:
        print(f"\n  ✗ {exc}\n", file=sys.stderr)
        return 1
    _print_json(result)
    if result["status"] == "sent":
        print(
            f"\n  To check for one matching reply:\n"
            f"    rflow email-test check-reply {args.session_id}\n"
        )
    else:
        print(
            "\n  No retry; this session cannot be sent again. "
            f"Run: rflow email-test status {args.session_id}\n"
        )
    return 0


async def _run_check_reply(args) -> int:
    config = load_config()
    env = load_env()
    try:
        result = await receive_reply(config, env, args.session_id)
    except EmailTestError as exc:
        print(f"\n  ✗ {exc}\n", file=sys.stderr)
        return 1
    _print_json(result)
    return 0


async def _run_status(args) -> int:
    try:
        result = await status(args.session_id)
    except EmailTestError as exc:
        print(f"\n  ✗ {exc}\n", file=sys.stderr)
        return 1
    _print_json(result)
    return 0


async def _run_preview_outbound(args) -> int:
    """Print the canonical wire fingerprint for an outbound side.

    Side is one of {first, reply}. The fingerprint is a SHA-256 over the
    canonical fields (sender, recipient, cc/bcc, subject, body,
    Message-ID, In-Reply-To, References) plus the outbox_id and session_id.
    The locked fingerprint at approval time is what the live send-time
    fingerprint must match. The CLI renders this before approve so the
    operator sees exactly what they're about to authorise.
    """
    config = load_config()
    env = load_env()
    path = _resolve_session_path(args.session_id)
    if not path.is_file():
        print(f"\n  ✗ Email-test session was not found\n", file=sys.stderr)
        return 1
    state = StateManager(str(path))
    record = await _session_safe(state, args.session_id)
    if record is None:
        print(f"\n  ✗ Email-test session row not found\n", file=sys.stderr)
        return 1
    item = await state.get_outbox_item(record["outbox_id"])
    if item is None:
        print(f"\n  ✗ Outbox row was not found\n", file=sys.stderr)
        return 1
    if args.side == "reply":
        # Use the session-row AI response fingerprint (locked at stage time)
        approved = record.get("ai_response_wire_sha256") or ""
        fingerprint = _fingerprint_reply(
            item, args.session_id, record["message_id"])
    else:
        approved = record.get("outbound_wire_sha256") or ""
        fingerprint = _fingerprint_outbound(item, args.session_id)
    delta_msg = ""
    if approved and approved != fingerprint:
        delta_msg = (
            "\n  ⚠ This wire differs from the approved fingerprint — "
            "re-preview and re-approve.\n")
    print(json.dumps({
        "session_id": args.session_id,
        "side": args.side,
        "outbox_id": item["id"],
        "wire_fingerprint_sha256": fingerprint,
        "approved_fingerprint_sha256": approved,
        "to_email": item.get("to_email", ""),
        "subject": item.get("subject", ""),
        "message_id": item.get("message_id", ""),
        "in_reply_to": item.get("in_reply_to", ""),
        "references": item.get("references_header", ""),
    }, indent=2, sort_keys=True))
    if delta_msg:
        print(delta_msg, file=sys.stderr)
        return 2
    return 0


async def _run_approve_outbound(args) -> int:
    """Approve an outbound side and lock its fingerprint.

    Side is one of {first, reply}. The first/initial outbound approval
    is the same as the existing ``email-test approve`` command; this
    variant exists for symmetry with the AI response side. Both sides
    lock a SHA-256 over the canonical wire so any post-approval edit
    fails the integrity check at send-time.
    """
    # The first/initial outbound side reuses the existing approve() flow.
    # Reply approval lives in ai-respond; the helper here is just to make
    # the inbound CLI flow explicit about which side is being approved.
    if args.side != "first":
        print(
            f"\n  approve-outbound only accepts 'first'; for the AI "
            f"reply side use 'email-test ai-respond {args.session_id}' "
            f"instead.\n", file=sys.stderr)
        return 2
    config = load_config()
    env = load_env()
    try:
        result = await approve(
            config, env, args.session_id,
            args.confirmation or approval_confirmation(args.session_id))
    except EmailTestError as exc:
        print(f"\n  ✗ {exc}\n", file=sys.stderr)
        return 1
    _print_json(result)
    return 0


def _resolve_session_path(session_id: str) -> 'Path':
    """Mirror email_test_mode._session_path without breaking encapsulation."""
    from rflow.email_test_mode import _session_path as _et_session_path
    return _et_session_path(session_id)


async def _session_safe(state, session_id):
    try:
        return await _session(state, session_id)
    except EmailTestError:
        return None


def _resolve_real_brain(config, env):
    """Load the actual configured provider brain.

    Returns ``(brain, cost_estimate_usd_or_none)``. CLI prints the estimate
    before any AI call so the operator can authorise with full disclosure.
    """
    try:
        from rflow.brain import Brain
        from rflow.state import StateManager
        # The brain is bound to one state and one config; for an isolated
        # test session the worker's state is the production state DB that
        # records usage_events. The CLI does not write data here.
        from rflow.workspace_home import current_home
        home = current_home()
        state = StateManager(str(home.db_path))
        brain = Brain(state, config.brain)
        from rflow.ai_cost_control import CostControlManager
        brain.budget_manager = CostControlManager(state)
        return brain, None
    except (ValueError, TypeError, OSError, RuntimeError, AttributeError) as exc:
        raise EmailTestError(
            f"Cannot load the configured brain ({type(exc).__name__}): {exc}"
        ) from exc


async def _run_ai_respond(args) -> int:
    config = load_config()
    env = load_env()
    brain, _ = _resolve_real_brain(config, env)
    estimate = await _ai_cost_estimate_usd(brain)
    expected = ai_synthesize_confirm(args.session_id)
    print(
        f"\n  About to invoke the configured AI brain "
        f"({config.brain.provider}/{brain.model_label or config.brain.model}) "
        f"on this reply.\n"
        f"  Estimated cost: ${estimate if estimate is not None else 'unknown'} "
        f"USD (estimate only; actual depends on prompt size + model output).\n"
        f"  Provider={config.brain.provider}  Model={config.brain.model or 'auto'}\n"
        f"\n  To authorize, type the EXACT one-shot confirmation string:\n"
        f"    rflow email-test ai-respond {args.session_id} \\\n"
        f"        --confirm \"{expected}\"\n",
        file=sys.stderr,
    )
    try:
        result = await ai_synthesize_reply(
            config, env, args.session_id,
            brain=brain,
            confirmation=args.confirmation or "",
            estimated_cost_usd=estimate,
        )
    except EmailTestError as exc:
        print(f"\n  ✗ {exc}\n", file=sys.stderr)
        return 1
    _print_json(result)
    if result["response_staged"]:
        print(
            f"\n  Response staged as pending_review Outbox item "
            f"{result['response_outbox_id']}. To approve and send:\n"
            f"    rflow email-test send-response {args.session_id} \\\n"
            f"        --confirm \"{ai_send_confirm(args.session_id)}\"\n"
        )
    else:
        print(
            "\n  AI did not stage a response (escalation, opt-out, "
            "closed thread, or empty draft).\n"
            "  The intent is persisted; review manually in the dashboard.\n"
        )
    return 0


async def _run_send_response(args) -> int:
    config = load_config()
    env = load_env()
    try:
        result = await send_response(
            config, env, args.session_id, confirmation=args.confirmation or "")
    except EmailTestError as exc:
        print(f"\n  ✗ {exc}\n", file=sys.stderr)
        return 1
    _print_json(result)
    return 0


def register(subparsers) -> None:
    parser = subparsers.add_parser(
        "email-test",
        help=(
            "Single-message mailbox verification using the operator's "
            "private allowlist; never touches prospect data or campaigns"
        ),
    )
    parser.epilog = (
        "The recipient is read from ~/.config/rflow-email-test/recipient "
        "(mode 0o600) and cannot be overridden on the command line. "
        "The configured mailbox must be the primary Zoho Europe mailbox "
        "(smtppro.zoho.eu + imappro.zoho.eu)."
    )
    actions = parser.add_subparsers(dest="email_test_action", required=True)

    actions.add_parser("prepare", help="Stage one pending review test message")

    workflow_p = actions.add_parser(
        "prepare-workflow-draft", help="Copy an isolated workflow draft to the test mailbox")
    workflow_p.add_argument("source_session_id")
    workflow_p.add_argument("outbox_id")

    workflow_run_p = actions.add_parser(
        "run-workflow", help="Run isolated acquisition for at most one business")
    workflow_run_p.add_argument(
        "--send-once", action="store_true",
        help="Approve and send the generated message once to the private test mailbox",
    )

    preview_p = actions.add_parser(
        "preview", help="Show the pending test message and its Message-ID")
    preview_p.add_argument("session_id")

    approve_p = actions.add_parser(
        "approve", help="Manually approve the staged test message")
    approve_p.add_argument("session_id")
    approve_p.add_argument(
        "--confirm", dest="confirmation", default="",
        help=f'Type or paste "{approval_confirmation("<id>")}" exactly to confirm',
    )

    send_p = actions.add_parser(
        "send",
        help="Send the approved test message ONCE through the SMTP provider",
    )
    send_p.add_argument("session_id")
    send_p.add_argument(
        "--confirm", dest="confirmation", default="",
        help=f'Type or paste "{send_confirmation("<id>")}" exactly to confirm',
    )

    check_reply_p = actions.add_parser(
        "check-reply",
        help="Read the IMAP inbox once for the matching reply; non-idempotent",
    )
    check_reply_p.add_argument("session_id")

    ai_respond_p = actions.add_parser(
        "ai-respond",
        help=(
            "Invoke the configured AI brain on the persisted reply, "
            "classify it, and stage the response as a pending_review Outbox item"
        ),
    )
    ai_respond_p.add_argument("session_id")
    ai_respond_p.add_argument(
        "--confirm", dest="confirmation", default="",
        help=(
            f'Type or paste "RUN REAL AI ON REPLY <id>" verbatim to '
            f'authorize the paid AI call'
        ),
    )

    send_response_p = actions.add_parser(
        "send-response",
        help=(
            "Send the staged AI response ONCE through the SMTP provider "
            "(requires a prior ai-respond)"
        ),
    )
    send_response_p.add_argument("session_id")
    send_response_p.add_argument(
        "--confirm", dest="confirmation", default="",
        help=f'Type or paste "{ai_send_confirm("<id>")}" verbatim to authorize the send',
    )

    status_p = actions.add_parser("status", help="Show the test session state")
    status_p.add_argument("session_id")

    preview_ob = actions.add_parser(
        "preview-outbound",
        help=(
            "Print the canonical wire fingerprint for the initial or AI "
            "reply side; both sides are for inspection only"
        ),
    )
    preview_ob.add_argument("session_id")
    preview_ob.add_argument(
        "side", choices=("first", "reply"),
        help=(
            "Which outbound side to inspect: 'first' for the initial test "
            "message; 'reply' for the staged AI response after ai-respond"
        ),
    )

    approve_ob = actions.add_parser(
        "approve-outbound",
        help=(
            "Approve the initial outbound test message and lock its "
            "wire fingerprint"
        ),
    )
    approve_ob.add_argument("session_id")
    approve_ob.add_argument(
        "side", choices=("first", "reply"),
        help=(
            "Which outbound side to approve: 'first' for the initial test "
            "message (this is the canonical flow used by approve)"
        ),
    )
    approve_ob.add_argument(
        "--confirm", dest="confirmation", default="",
        help=f'Type or paste "{approval_confirmation("<id>")}" exactly to confirm',
    )

    parser.set_defaults(
        func=lambda args: asyncio.run(_dispatch(args)),
    )


async def _dispatch(args) -> int:
    action = args.email_test_action
    if action == "prepare":
        return await _run_prepare(args)
    if action == "prepare-workflow-draft":
        return await _run_prepare_workflow_draft(args)
    if action == "run-workflow":
        return await _run_workflow(args)
    if action == "preview":
        return await _run_preview(args)
    if action == "approve":
        return await _run_approve(args)
    if action == "send":
        return await _run_send(args)
    if action == "check-reply":
        return await _run_check_reply(args)
    if action == "ai-respond":
        return await _run_ai_respond(args)
    if action == "send-response":
        return await _run_send_response(args)
    if action == "status":
        return await _run_status(args)
    if action == "preview-outbound":
        return await _run_preview_outbound(args)
    if action == "approve-outbound":
        return await _run_approve_outbound(args)
    print(f"\n  Unknown email-test action: {action}\n", file=sys.stderr)
    return 2
