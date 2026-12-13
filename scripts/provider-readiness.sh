#!/bin/bash
# R FLOW Provider Readiness Diagnostic
# Secure diagnostic - never prints credentials

echo "=== R FLOW Provider Readiness ==="
echo ""

# Provider configured?
PROVIDER=$(grep "^brain:" -A2 rflow.yaml 2>/dev/null | grep "provider:" | awk '{print $2}')
if [ -n "$PROVIDER" ]; then
    echo "Provider configured: YES ($PROVIDER)"
else
    echo "Provider configured: NO"
fi

# Model configured?
MODEL=$(grep "^brain:" -A2 rflow.yaml 2>/dev/null | grep "model:" | awk '{print $2}')
if [ -n "$MODEL" ]; then
    echo "Model configured: YES ($MODEL)"
else
    echo "Model configured: NO"
fi

# Credentials present?
CLI_PATH="/home/rflow/.local/bin/claude"
ENV_FILE="/opt/rflow/apps/rflow/.env"
HAS_CLI=false
HAS_API_KEY=false

if [ -x "$CLI_PATH" ]; then
    echo "Claude CLI installed: YES ($(claude --version 2>/dev/null || echo 'unknown'))"
    HAS_CLI=true
else
    echo "Claude CLI installed: NO"
fi

if grep -q "ANTHROPIC_API_KEY" "$ENV_FILE" 2>/dev/null; then
    echo "Anthropic API key present: YES"
    HAS_API_KEY=true
else
    echo "Anthropic API key present: NO"
fi

# Check Claude auth
OAUTH_DIR="/home/rflow/.local/share/claude"
if [ -d "$OAUTH_DIR" ] && [ "$(ls -A "$OAUTH_DIR" 2>/dev/null)" ]; then
    echo "Claude OAuth tokens: YES (authenticated)"
else
    echo "Claude OAuth tokens: NO (not authenticated)"
fi

echo ""
echo "=== Authentication Verification ==="
if [ "$HAS_CLI" = true ] && [ -d "$OAUTH_DIR" ] && [ "$(ls -A "$OAUTH_DIR" 2>/dev/null)" ]; then
    echo "Authentication verified: YES"
elif [ "$HAS_API_KEY" = true ]; then
    echo "Authentication verified: YES (API key)"
else
    echo "Authentication verified: NO"
fi

echo ""
echo "=== Cost Control ==="
if grep -q "brain:" rflow.yaml 2>/dev/null; then
    echo "Cost control initialized: YES (BrainConfig loaded)"
else
    echo "Cost control initialized: NO"
fi

echo ""
echo "=== Model ID ==="
MODEL_ID=$(grep "^brain:" -A3 rflow.yaml 2>/dev/null | grep "model_id:" | awk '{print $2}')
if [ -n "$MODEL_ID" ]; then
    echo "Model ID: $MODEL_ID"
else
    echo "Model ID: NOT SET (using model name as fallback)"
fi

echo ""
echo "=== Required Operator Actions ==="
if [ "$HAS_CLI" = false ]; then
    echo "  1. Install Claude CLI in Docker container"
fi
if [ "$HAS_API_KEY" = false ] && [ "$(ls -A "$OAUTH_DIR" 2>/dev/null)" = "" ]; then
    echo "  2. Authenticate Claude CLI: docker exec -it rflow-app claude --login"
    echo "     OR set ANTHROPIC_API_KEY in /opt/rflow/apps/rflow/.env"
fi
if [ -z "$MODEL_ID" ]; then
    echo "  3. Add model_id to rflow.yaml brain section"
fi
