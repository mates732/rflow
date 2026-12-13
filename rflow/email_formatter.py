"""Professional email formatter for R FLOW outreach.

Generates clean HTML and plain-text email bodies.
Separates internal metadata from actual email content.
"""

from __future__ import annotations

import html
import re
from typing import Optional




CANONICAL_SIGNATURE = "S pozdravem,\n\nAlex\nrTech"

# Legacy signatures to replace
LEGACY_SIGNATURES = [
    "S pozdravem,\n\nrTech",
    "S pozdravem,\n\nrTech Team",
    "S pozdravem,\n\nR FLOW",
    "S pozdravem,\n\nR Flow",
    "S pozdravem,\n\nRecepce",
    "S pozdravem,\nrTech",
    "S pozdravem,rTech",
    "S pozdravem,\n\nAlex rTech",
]


def normalize_signature(body: str) -> str:
    """Ensure the email body ends with the canonical signature.

    - Detects and replaces legacy signatures.
    - Prevents duplicate signatures.
    - Does not modify quoted conversation history.
    """
    text = body.rstrip()

    # Check if canonical signature already present
    if text.endswith(CANONICAL_SIGNATURE):
        return text

    # Remove any legacy signature at the end
    for legacy in LEGACY_SIGNATURES:
        if text.endswith(legacy):
            text = text[:-len(legacy)].rstrip()
            break

    # Also handle case where signature appears with extra whitespace
    # Remove trailing "S pozdravem," + any variant
    sig_pattern = re.compile(r"\n*\s*S pozdravem,\s*\n*(?:Alex\s*\n*)?(?:rTech(?:\s*Team)?)?\s*$", re.IGNORECASE)
    text = sig_pattern.sub("", text).rstrip()

    # Check if canonical signature already in body (not at end) — remove duplicates
    count = text.count(CANONICAL_SIGNATURE)
    if count > 1:
        # Keep only the last occurrence
        idx = text.rfind(CANONICAL_SIGNATURE)
        text = text[:idx].rstrip() + "\n\n" + text[idx:]

    # Append canonical signature
    if not text.endswith(CANONICAL_SIGNATURE):
        text = text + "\n\n" + CANONICAL_SIGNATURE

    return text


def format_plain_text(body: str) -> str:
    """Clean and normalize plain-text email body."""
    body = normalize_signature(body)
    # Remove any internal metadata markers
    lines = body.split("\n")
    cleaned = []
    for line in lines:
        stripped = line.strip()
        # Skip internal metadata lines
        if stripped.startswith("[R FLOW") or stripped.startswith("=== ") or stripped.startswith("---"):
            continue
        if "TEST" in stripped and "END" in stripped:
            continue
        cleaned.append(line)
    text = "\n".join(cleaned)
    # Normalize excessive whitespace
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def format_html(body: str) -> str:
    """Convert plain text body to clean HTML email."""
    body = normalize_signature(body)
    plain = format_plain_text(body)
    paragraphs = [p.strip() for p in plain.split("\n\n") if p.strip()]
    html_parts = []
    for p in paragraphs:
        # Convert single newlines within paragraph to <br>
        p_html = html.escape(p).replace("\n", "<br>")
        html_parts.append(f"<p style=\"margin:0 0 16px 0;\">{p_html}</p>")
    body_html = "\n".join(html_parts)

    return f"""<!DOCTYPE html>
<html lang="cs">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
</head>
<body style="margin:0;padding:0;background-color:#ffffff;font-family:Arial,Helvetica,sans-serif;font-size:15px;line-height:1.5;color:#1a1a1a;">
<div style="max-width:600px;margin:0 auto;padding:24px 20px;">
{body_html}
</div>
</body>
</html>"""


def build_multipart_email(
    subject: str,
    body: str,
    from_addr: str,
    to_addr: str,
    html_body: Optional[str] = None,
    plain_body: Optional[str] = None,
) -> "MIMEMultipart":
    """Build a multipart/alternative email with HTML and plain text."""
    from email.mime.text import MIMEText
    from email.mime.multipart import MIMEMultipart

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = from_addr
    msg["To"] = to_addr

    plain = plain_body or format_plain_text(body)
    html = html_body or format_html(body)

    msg.attach(MIMEText(plain, "plain", "utf-8"))
    msg.attach(MIMEText(html, "html", "utf-8"))
    return msg
