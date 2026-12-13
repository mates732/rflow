#!/bin/bash
# R FLOW Shadow Mode Preflight Check
# Verifies all conditions before processing real messages.
#
# Check categories:
#   [CONFIG]   Configuration present and valid
#   [AUTH]     Authentication credentials verified
#   [SAFETY]   Safety enforcement state (must be exact)
#   [EXEC]     Provider execution capability (does NOT imply paid calls)
#
# Does NOT perform OAuth, does NOT send email, does NOT make paid AI calls.

set -euo pipefail

ENV_FILE="/opt/rflow/apps/rflow/.env"
RFLOW_YAML="/opt/rflow/apps/rflow/rflow.yaml"
CONTAINER="rflow-app"

FAILURES=0

check() {
    local desc="$1"
    local result="$2"
    local category="$3"
    if [ "$result" = "PASS" ]; then
        echo "  [PASS] [$category] $desc"
    else
        echo "  [FAIL] [$category] $desc"
        FAILURES=$((FAILURES + 1))
    fi
}

echo "=== R FLOW Shadow Mode Preflight ==="
echo ""

# ── CONFIGURATION ──────────────────────────────────────────────

echo "--- Configuration ---"

# Provider configured
PROVIDER=$(grep "^brain:" -A4 "$RFLOW_YAML" 2>/dev/null | grep "provider:" | awk '{print $2}')
if [ "$PROVIDER" = "claude" ]; then
    check "Provider configured (claude)" "PASS" "CONFIG"
else
    check "Provider configured (claude)" "FAIL" "CONFIG"
fi

# Model configured
MODEL=$(grep "^brain:" -A4 "$RFLOW_YAML" 2>/dev/null | grep "^  model:" | awk '{print $2}')
if [ -n "$MODEL" ]; then
    check "Model configured ($MODEL)" "PASS" "CONFIG"
else
    check "Model configured" "FAIL" "CONFIG"
fi

# model_id configured (explicit model ID for paid calls)
MODEL_ID=$(grep "^brain:" -A4 "$RFLOW_YAML" 2>/dev/null | grep "^  model_id:" | awk '{print $2}')
if [ -n "$MODEL_ID" ]; then
    check "Model ID configured ($MODEL_ID)" "PASS" "CONFIG"
else
    check "Model ID configured" "FAIL" "CONFIG"
fi

# Config loads without validation errors
if docker exec "$CONTAINER" python3 -c "
from rflow.config import load_config
cfg = load_config()
print('OK')
" 2>/dev/null | grep -q "OK"; then
    check "rflow.yaml loads without validation errors" "PASS" "CONFIG"
else
    check "rflow.yaml loads without validation errors" "FAIL" "CONFIG"
fi

# Budget manager injection pattern present in main.py
if grep -q "brain.budget_manager = CostControlManager(state)" "$(dirname "$RFLOW_YAML")/rflow/main.py" 2>/dev/null; then
    check "Budget manager injection in main.py" "PASS" "CONFIG"
else
    check "Budget manager injection in main.py" "FAIL" "CONFIG"
fi

echo ""
echo "--- Authentication ---"

# Claude CLI available in container
if docker exec "$CONTAINER" which claude >/dev/null 2>&1; then
    CLAUDE_PATH=$(docker exec "$CONTAINER" which claude 2>/dev/null)
    check "Claude CLI available in container ($CLAUDE_PATH)" "PASS" "AUTH"
else
    check "Claude CLI available in container" "FAIL" "AUTH"
fi

# Claude CLI authentication status
if docker exec "$CONTAINER" claude auth status 2>/dev/null | python3 -c "import sys,json; d=json.load(sys.stdin); sys.exit(0 if d.get('loggedIn') else 1)" 2>/dev/null; then
    check "Claude CLI OAuth authenticated" "PASS" "AUTH"
else
    check "Claude CLI OAuth authenticated" "FAIL" "AUTH"
fi

# Zoho SMTP credentials configured
if grep -q "SMTP_HOST=" "$ENV_FILE" 2>/dev/null && [ -n "$(grep '^SMTP_HOST=' "$ENV_FILE" | cut -d= -f2)" ]; then
    check "SMTP_HOST configured" "PASS" "CONFIG"
else
    check "SMTP_HOST configured" "FAIL" "CONFIG"
fi

if grep -q "SMTP_USERNAME=" "$ENV_FILE" 2>/dev/null && [ -n "$(grep '^SMTP_USERNAME=' "$ENV_FILE" | cut -d= -f2)" ]; then
    check "SMTP_USERNAME configured" "PASS" "CONFIG"
else
    check "SMTP_USERNAME configured" "FAIL" "CONFIG"
fi

if grep -q "SMTP_PASSWORD=" "$ENV_FILE" 2>/dev/null && [ -n "$(grep '^SMTP_PASSWORD=' "$ENV_FILE" | cut -d= -f2)" ]; then
    check "SMTP_PASSWORD configured" "PASS" "CONFIG"
else
    check "SMTP_PASSWORD configured" "FAIL" "CONFIG"
fi

# Zoho IMAP credentials configured
if grep -q "IMAP_HOST=" "$ENV_FILE" 2>/dev/null && [ -n "$(grep '^IMAP_HOST=' "$ENV_FILE" | cut -d= -f2)" ]; then
    check "IMAP_HOST configured" "PASS" "CONFIG"
else
    check "IMAP_HOST configured" "FAIL" "CONFIG"
fi

if grep -q "IMAP_USERNAME=" "$ENV_FILE" 2>/dev/null && [ -n "$(grep '^IMAP_USERNAME=' "$ENV_FILE" | cut -d= -f2)" ]; then
    check "IMAP_USERNAME configured" "PASS" "CONFIG"
else
    check "IMAP_USERNAME configured" "FAIL" "CONFIG"
fi

if grep -q "IMAP_PASSWORD=" "$ENV_FILE" 2>/dev/null && [ -n "$(grep '^IMAP_PASSWORD=' "$ENV_FILE" | cut -d= -f2)" ]; then
    check "IMAP_PASSWORD configured" "PASS" "CONFIG"
else
    check "IMAP_PASSWORD configured" "FAIL" "CONFIG"
fi

# SMTP authentication test (AUTH only, no MAIL FROM/RCPT TO/DATA)
if set -a; . "$ENV_FILE"; set +a && python3 scripts/zoho-readiness.py 2>/dev/null | grep -q "\[PASS\] SMTP:"; then
    check "Zoho SMTP authentication (AUTH only)" "PASS" "AUTH"
else
    check "Zoho SMTP authentication (AUTH only)" "FAIL" "AUTH"
fi

# IMAP authentication test (read-only, no message modification)
if set -a; . "$ENV_FILE"; set +a && python3 scripts/zoho-readiness.py 2>/dev/null | grep -q "\[PASS\] IMAP:"; then
    check "Zoho IMAP authentication (read-only)" "PASS" "AUTH"
else
    check "Zoho IMAP authentication (read-only)" "FAIL" "AUTH"
fi

echo ""
echo "--- Database ---"

DB_PATH="/opt/rflow/apps/rflow/data/rflow.db"
if [ -f "$DB_PATH" ]; then
    check "Database file exists (host)" "PASS" "CONFIG"
else
    check "Database file exists (host)" "FAIL" "CONFIG"
fi

APP_DB_EXISTS=$(docker exec "$CONTAINER" test -f /app/data/rflow.db 2>&1 && echo "yes" || echo "no")
if [ "$APP_DB_EXISTS" = "yes" ]; then
    check "Database file exists (container)" "PASS" "CONFIG"
else
    check "Database file exists (container)" "FAIL" "CONFIG"
fi

# Database schema / migrations
if docker exec "$CONTAINER" python3 -c "
import asyncio
from rflow.state import StateManager
async def check():
    state = StateManager('/app/data/rflow.db')
    await state.init_db()
    print('OK')
asyncio.run(check())
" 2>/dev/null | grep -q "OK"; then
    check "Database schema / migrations OK" "PASS" "CONFIG"
else
    check "Database schema / migrations OK" "FAIL" "CONFIG"
fi

# Company isolation (rflow-owner.example configured)
COMPANY=$(grep "^  company:" "$RFLOW_YAML" | head -1 | awk '{print $2}')
if [ -n "$COMPANY" ]; then
    check "Company isolation configured ($COMPANY)" "PASS" "CONFIG"
else
    check "Company isolation configured" "FAIL" "CONFIG"
fi

echo ""
echo "--- Safety Enforcement ---"

# Check safety state via PipelineIntegration
SAFETY_JSON=$(docker exec "$CONTAINER" python3 -c "
import asyncio, json
from rflow.state import StateManager
from rflow.pipeline_integration import PipelineIntegration
async def check():
    state = StateManager('/app/data/rflow.db')
    pipeline = PipelineIntegration(state, None, None)
    boundary = await pipeline.check_safety_boundary()
    print(json.dumps(boundary))
asyncio.run(check())
" 2>/dev/null)

if [ -n "$SAFETY_JSON" ]; then
    OPERATING_MODE=$(echo "$SAFETY_JSON" | python3 -c "import sys,json; print(json.load(sys.stdin).get('operating_mode',''))" 2>/dev/null)
    PAUSE_ALL=$(echo "$SAFETY_JSON" | python3 -c "import sys,json; print(json.load(sys.stdin).get('pause_all',''))" 2>/dev/null)
    SAFETY_LOCK=$(echo "$SAFETY_JSON" | python3 -c "import sys,json; print(json.load(sys.stdin).get('safety_lock',''))" 2>/dev/null)
    AUTO_REPLY=$(echo "$SAFETY_JSON" | python3 -c "import sys,json; print(json.load(sys.stdin).get('auto_reply',''))" 2>/dev/null)
    COLD_OUTREACH=$(echo "$SAFETY_JSON" | python3 -c "import sys,json; print(json.load(sys.stdin).get('cold_outreach',''))" 2>/dev/null)

    if [ "$OPERATING_MODE" = "shadow" ]; then
        check "Operating mode = SHADOW" "PASS" "SAFETY"
    else
        check "Operating mode = SHADOW (got: $OPERATING_MODE)" "FAIL" "SAFETY"
    fi

    if [ "$PAUSE_ALL" = "True" ]; then
        check "Pause All = ON" "PASS" "SAFETY"
    else
        check "Pause All = ON (got: $PAUSE_ALL)" "FAIL" "SAFETY"
    fi

    if [ "$SAFETY_LOCK" = "True" ]; then
        check "Safety Lock = ON" "PASS" "SAFETY"
    else
        check "Safety Lock = ON (got: $SAFETY_LOCK)" "FAIL" "SAFETY"
    fi

    if [ "$AUTO_REPLY" = "False" ]; then
        check "Auto-reply = OFF" "PASS" "SAFETY"
    else
        check "Auto-reply = OFF (got: $AUTO_REPLY)" "FAIL" "SAFETY"
    fi

    if [ "$COLD_OUTREACH" = "False" ]; then
        check "Cold outreach = OFF" "PASS" "SAFETY"
    else
        check "Cold outreach = OFF (got: $COLD_OUTREACH)" "FAIL" "SAFETY"
    fi
else
    check "Operating mode = SHADOW" "FAIL" "SAFETY"
    check "Pause All = ON" "FAIL" "SAFETY"
    check "Safety Lock = ON" "FAIL" "SAFETY"
    check "Auto-reply = OFF" "FAIL" "SAFETY"
    check "Cold outreach = OFF" "FAIL" "SAFETY"
fi

echo ""
echo "--- Modules ---"

if [ -f "$(dirname "$RFLOW_YAML")/rflow/quality_gate.py" ]; then
    check "Quality Gate module exists" "PASS" "CONFIG"
else
    check "Quality Gate module exists" "FAIL" "CONFIG"
fi

if [ -f "$(dirname "$RFLOW_YAML")/rflow/safety_policy.py" ]; then
    check "SafetyPolicy module exists" "PASS" "CONFIG"
else
    check "SafetyPolicy module exists" "FAIL" "CONFIG"
fi

if [ -f "$(dirname "$RFLOW_YAML")/rflow/pipeline_integration.py" ]; then
    check "PipelineIntegration module exists" "PASS" "CONFIG"
else
    check "PipelineIntegration module exists" "FAIL" "CONFIG"
fi

if [ -f "$(dirname "$RFLOW_YAML")/rflow/ai_cost_control.py" ]; then
    check "CostControlManager module exists" "PASS" "CONFIG"
else
    check "CostControlManager module exists" "FAIL" "CONFIG"
fi

echo ""
echo "=== PREFLIGHT RESULT ==="
if [ "$FAILURES" -eq 0 ]; then
    echo "STATUS: READY FOR SHADOW PILOT"
    echo ""
    echo "NOTE: READY means all configuration, authentication, and safety"
    echo "checks pass. It does NOT mean paid AI calls are authorized."
    echo "Paid calls require explicit budget activation and operator approval."
else
    echo "STATUS: NOT READY ($FAILURES failure(s))"
    echo ""
    echo "Resolve failures before processing messages."
fi

echo ""
echo "=== Required Operator Actions ==="
if ! docker exec "$CONTAINER" claude auth status 2>/dev/null | python3 -c "import sys,json; sys.exit(0 if json.load(sys.stdin).get('loggedIn') else 1)" 2>/dev/null; then
    echo "  1. Authenticate Claude CLI: docker exec -it $CONTAINER claude --login"
fi
if ! grep -q "SMTP_HOST=" "$ENV_FILE" 2>/dev/null || ! grep -q "IMAP_HOST=" "$ENV_FILE" 2>/dev/null; then
    echo "  2. Configure Zoho SMTP/IMAP credentials in $ENV_FILE (chmod 600)"
fi
if [ "$FAILURES" -eq 0 ]; then
    echo "  3. All checks pass. Shadow pilot may be executed (max 10 messages,"
    echo "     no autonomous execution, Pause All and Safety Lock remain ON)."
fi
echo "  4. Re-run this script to confirm readiness after changes."
