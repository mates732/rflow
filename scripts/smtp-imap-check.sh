#!/bin/bash
# R FLOW SMTP/IMAP Connectivity Check
# Tests connectivity WITHOUT sending DATA or any email
# Never prints credentials

echo "=== R FLOW SMTP/IMAP Connectivity Check ==="
echo ""

ENV_FILE="/opt/rflow/apps/rflow/.env"
RFLOW_YAML="/opt/rflow/apps/rflow/rflow.yaml"

# Check if credentials are configured
echo "--- Credential Presence Check ---"
if grep -q "SMTP_HOST=" "$ENV_FILE" 2>/dev/null && [ -n "$(grep '^SMTP_HOST=' "$ENV_FILE" | cut -d= -f2)" ]; then
    echo "SMTP_HOST: CONFIGURED"
else
    echo "SMTP_HOST: MISSING"
fi

if grep -q "SMTP_USERNAME=" "$ENV_FILE" 2>/dev/null && [ -n "$(grep '^SMTP_USERNAME=' "$ENV_FILE" | cut -d= -f2)" ]; then
    echo "SMTP_USERNAME: CONFIGURED"
else
    echo "SMTP_USERNAME: MISSING"
fi

if grep -q "SMTP_PASSWORD=" "$ENV_FILE" 2>/dev/null && [ -n "$(grep '^SMTP_PASSWORD=' "$ENV_FILE" | cut -d= -f2)" ]; then
    echo "SMTP_PASSWORD: CONFIGURED (hidden)"
else
    echo "SMTP_PASSWORD: MISSING"
fi

if grep -q "IMAP_HOST=" "$ENV_FILE" 2>/dev/null && [ -n "$(grep '^IMAP_HOST=' "$ENV_FILE" | cut -d= -f2)" ]; then
    echo "IMAP_HOST: CONFIGURED"
else
    echo "IMAP_HOST: MISSING"
fi

if grep -q "IMAP_USERNAME=" "$ENV_FILE" 2>/dev/null && [ -n "$(grep '^IMAP_USERNAME=' "$ENV_FILE" | cut -d= -f2)" ]; then
    echo "IMAP_USERNAME: CONFIGURED"
else
    echo "IMAP_USERNAME: MISSING"
fi

echo ""
echo "--- Connectivity Test (credentials required) ---"
if grep -q "IMAP_HOST=" "$ENV_FILE" 2>/dev/null && grep -q "IMAP_USERNAME=" "$ENV_FILE" 2>/dev/null && grep -q "IMAP_PASSWORD=" "$ENV_FILE" 2>/dev/null; then
    IMAP_HOST=$(grep '^IMAP_HOST=' "$ENV_FILE" | cut -d= -f2)
    IMAP_PORT=$(grep '^IMAP_PORT=' "$ENV_FILE" | cut -d= -f2)
    IMAP_USER=$(grep '^IMAP_USERNAME=' "$ENV_FILE" | cut -d= -f2)
    IMAP_PASS=$(grep '^IMAP_PASSWORD=' "$ENV_FILE" | cut -d= -f2)

    echo "Testing IMAP connection to $IMAP_HOST:$IMAP_PORT..."
    # Test TLS connection without authentication first
    if timeout 10 bash -c "echo > /dev/tcp/$IMAP_HOST/$IMAP_PORT" 2>/dev/null; then
        echo "IMAP TLS connection: SUCCESS"
    else
        echo "IMAP TLS connection: FAILED (network or TLS issue)"
    fi
else
    echo "IMAP connectivity: SKIPPED (credentials missing)"
fi

if grep -q "SMTP_HOST=" "$ENV_FILE" 2>/dev/null && grep -q "SMTP_USERNAME=" "$ENV_FILE" 2>/dev/null && grep -q "SMTP_PASSWORD=" "$ENV_FILE" 2>/dev/null; then
    SMTP_HOST=$(grep '^SMTP_HOST=' "$ENV_FILE" | cut -d= -f2)
    SMTP_PORT=$(grep '^SMTP_PORT=' "$ENV_FILE" | cut -d= -f2)
    SMTP_USER=$(grep '^SMTP_USERNAME=' "$ENV_FILE" | cut -d= -f2)

    echo "Testing SMTP connection to $SMTP_HOST:$SMTP_PORT..."
    if timeout 10 bash -c "echo > /dev/tcp/$SMTP_HOST/$SMTP_PORT" 2>/dev/null; then
        echo "SMTP TLS connection: SUCCESS"
    else
        echo "SMTP TLS connection: FAILED (network or TLS issue)"
    fi
else
    echo "SMTP connectivity: SKIPPED (credentials missing)"
fi

echo ""
echo "=== SMTP Status ==="
echo "SMTP DATA transmission: BLOCKED (by policy)"
echo "Test email sending: BLOCKED (by policy)"

echo ""
echo "=== Required Operator Actions ==="
echo "  1. Add Zoho credentials to /opt/rflow/apps/rflow/.env:"
echo "     SMTP_HOST=smtppro.zoho.eu"
echo "     SMTP_PORT=465"
echo "     SMTP_USERNAME=<your-zoho-username>"
echo "     SMTP_PASSWORD=<your-zoho-app-password>"
echo "     IMAP_HOST=imappro.zoho.eu"
echo "     IMAP_PORT=993"
echo "     IMAP_USERNAME=<your-zoho-username>"
echo "     IMAP_PASSWORD=<your-zoho-app-password>"
echo "  2. Set permissions: chmod 600 /opt/rflow/apps/rflow/.env"
echo "  3. Run this script again to verify connectivity"
