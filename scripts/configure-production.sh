#!/bin/bash
# R FLOW Production Configuration Wizard
# Secure interactive configuration - never echoes secrets

set -euo pipefail

ENV_FILE="/opt/rflow/apps/rflow/.env"
RFLOW_YAML="/opt/rflow/apps/rflow/rflow.yaml"

echo "=== R FLOW Production Configuration Wizard ==="
echo ""
echo "This script securely configures production settings."
echo "Secrets are never echoed to the terminal."
echo ""

# Ensure .env exists with proper permissions
if [ ! -f "$ENV_FILE" ]; then
    touch "$ENV_FILE"
fi
chmod 600 "$ENV_FILE"

# Function to read secret without echoing
read_secret() {
    local prompt="$1"
    local var_name="$2"
    local current_val=""
    
    # Check if already configured
    if grep -q "^${var_name}=" "$ENV_FILE" 2>/dev/null; then
        current_val=$(grep "^${var_name}=" "$ENV_FILE" | cut -d= -f2-)
        if [ -n "$current_val" ]; then
            echo "$prompt: [already configured]"
            read -p "Change? (y/N): " change
            if [ "$change" != "y" ] && [ "$change" != "Y" ]; then
                return
            fi
        fi
    fi
    
    echo -n "$prompt: "
    read -rs secret
    echo ""
    
    if [ -z "$secret" ]; then
        echo "No value entered, skipping."
        return
    fi
    
    # Update or add to .env
    if grep -q "^${var_name}=" "$ENV_FILE" 2>/dev/null; then
        sed -i "s|^${var_name}=.*|${var_name}=${secret}|" "$ENV_FILE"
    else
        echo "${var_name}=${secret}" >> "$ENV_FILE"
    fi
    echo "$var_name: updated"
}

echo "--- AI Provider Configuration ---"
echo ""

# Claude CLI check
CLI_PATH="/home/rflow/.local/bin/claude"
OAUTH_DIR="/home/rflow/.local/share/claude"

if [ -x "$CLI_PATH" ]; then
    echo "Claude CLI: INSTALLED ($(claude --version 2>/dev/null | head -1))"
else
    echo "Claude CLI: NOT INSTALLED"
    echo "  Install: docker exec -it rflow-app <install command>"
fi

if [ -d "$OAUTH_DIR" ] && [ "$(ls -A "$OAUTH_DIR" 2>/dev/null)" ]; then
    echo "Claude OAuth: AUTHENTICATED"
else
    echo "Claude OAuth: NOT AUTHENTICATED"
    echo "  To authenticate: docker exec -it rflow-app claude --login"
fi

echo ""
echo "  Alternative: Set ANTHROPIC_API_KEY for API-based access"
read_secret "Anthropic API Key (optional, leave blank to skip)" "ANTHROPIC_API_KEY"

echo ""
echo "--- Model Configuration ---"
MODEL_ID=$(grep "^brain:" -A3 "$RFLOW_YAML" 2>/dev/null | grep "model_id:" | awk '{print $2}')
if [ -n "$MODEL_ID" ]; then
    echo "Current model_id: $MODEL_ID"
else
    echo "model_id: NOT SET (using model name 'sonnet' as fallback)"
fi
echo "  To set model_id, edit rflow.yaml brain section"

echo ""
echo "--- Zoho Email Configuration ---"
echo ""
echo "SMTP/IMAP credentials for Zoho Europe:"
read_secret "SMTP_HOST (e.g., smtppro.zoho.eu)" "SMTP_HOST"
read_secret "SMTP_PORT (default 465)" "SMTP_PORT"
read_secret "SMTP_USERNAME" "SMTP_USERNAME"
read_secret "SMTP_PASSWORD (app password)" "SMTP_PASSWORD"
read_secret "IMAP_HOST (e.g., imappro.zoho.eu)" "IMAP_HOST"
read_secret "IMAP_PORT (default 993)" "IMAP_PORT"
read_secret "IMAP_USERNAME" "IMAP_USERNAME"
read_secret "IMAP_PASSWORD (app password)" "IMAP_PASSWORD"

# Set defaults for empty ports
if ! grep -q "^SMTP_PORT=" "$ENV_FILE" 2>/dev/null || [ -z "$(grep '^SMTP_PORT=' "$ENV_FILE" | cut -d= -f2)" ]; then
    echo "SMTP_PORT=465" >> "$ENV_FILE"
fi
if ! grep -q "^IMAP_PORT=" "$ENV_FILE" 2>/dev/null || [ -z "$(grep '^IMAP_PORT=' "$ENV_FILE" | cut -d= -f2)" ]; then
    echo "IMAP_PORT=993" >> "$ENV_FILE"
fi

echo ""
echo "--- Operating Mode ---"
echo "Current operating mode: not explicitly set (default: MANUAL_REVIEW)"
echo "Required for shadow pilot: SHADOW"
echo "  Set in pipeline integration or via environment"

echo ""
echo "--- Final Permissions ---"
chmod 600 "$ENV_FILE"
echo ".env permissions set to 600"

echo ""
echo "=== Configuration Complete ==="
echo ""
echo "Next steps:"
echo "  1. If Claude OAuth not set up: docker exec -it rflow-app claude --login"
echo "  2. Run: scripts/provider-readiness.sh"
echo "  3. Run: scripts/smtp-imap-check.sh"
echo "  4. Run shadow preflight check"
echo ""
echo "WARNING: Do not commit .env to Git. It is gitignored."
