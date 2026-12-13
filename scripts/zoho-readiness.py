#!/usr/bin/env python3
"""R FLOW — SMTP/IMAP readiness validation.

Safe validation: connects and authenticates only. Never sends mail,
never modifies messages, never prints credentials.

Credentials are read from environment variables. Load them using the
deployment's secret mechanism before running this check.
"""

import imaplib
import smtplib
import socket
import ssl
import sys
import os


def _get(name: str) -> str:
    return (os.getenv(name) or "").strip()


def _port(name: str, default: int) -> int:
    value = _get(name)
    try:
        port = int(value) if value else default
    except ValueError:
        raise ValueError(f"{name} must be a valid TCP port") from None
    if not 1 <= port <= 65535:
        raise ValueError(f"{name} must be a valid TCP port")
    return port


def check_imap() -> tuple[bool, str]:
    """IMAP: TLS connect + LOGIN + SELECT (read-only) + LOGOUT.
    No messages are read, modified, or deleted.
    """
    host = _get("IMAP_HOST")
    user = _get("IMAP_USERNAME")
    pwd = _get("IMAP_PASSWORD")

    if not all([host, user, pwd]):
        return False, "IMAP_HOST / IMAP_USERNAME / IMAP_PASSWORD not configured"

    try:
        port = _port("IMAP_PORT", 993)
        ctx = ssl.create_default_context()
        with imaplib.IMAP4_SSL(host, port, ssl_context=ctx, timeout=30) as imap:
            typ, data = imap.login(user, pwd)
            if typ != "OK":
                return False, "IMAP LOGIN rejected"
            # SELECT INBOX (read-only operations only)
            typ, data = imap.select("INBOX", readonly=True)
            if typ != "OK":
                return False, "IMAP SELECT INBOX rejected"
            # STATUS is read-only
            typ, data = imap.status("INBOX", "(MESSAGES)")
            if typ != "OK":
                return False, "IMAP STATUS rejected"
            return True, f"IMAP TLS+AUTH OK ({host}:{port})"
    except imaplib.IMAP4.error as e:
        return False, f"IMAP error ({type(e).__name__})"
    except ssl.SSLError as e:
        return False, f"IMAP TLS error ({type(e).__name__})"
    except socket.gaierror as e:
        return False, f"IMAP DNS error ({type(e).__name__})"
    except (socket.timeout, OSError) as e:
        return False, f"IMAP connect error ({type(e).__name__})"
    except ValueError as e:
        return False, str(e)
    except Exception as e:  # noqa: BLE001
        return False, f"IMAP unexpected error: {type(e).__name__}"


def check_smtp() -> tuple[bool, str]:
    """SMTP: TLS connect + EHLO + AUTH LOGIN + QUIT.
    Never sends MAIL FROM, RCPT TO, or DATA.
    Credentials are never printed.
    """
    host = _get("SMTP_HOST")
    user = _get("SMTP_USERNAME")
    pwd = _get("SMTP_PASSWORD")

    if not all([host, user, pwd]):
        return False, "SMTP_HOST / SMTP_USERNAME / SMTP_PASSWORD not configured"

    try:
        port = _port("SMTP_PORT", 587)
        ctx = ssl.create_default_context()
        if port == 465:
            # SMTPS: implicit TLS from the start
            with smtplib.SMTP_SSL(host, port, context=ctx, timeout=30) as smtp:
                smtp.ehlo("rflow-readiness-check")
                smtp.login(user, pwd)
                smtp.quit()
        else:
            # Submission port: STARTTLS after plaintext connect
            with smtplib.SMTP(host, port, timeout=30) as smtp:
                smtp.ehlo("rflow-readiness-check")
                smtp.starttls(context=ctx)
                smtp.ehlo("rflow-readiness-check")
                smtp.login(user, pwd)
                smtp.quit()
        return True, f"SMTP TLS+AUTH OK ({host}:{port})"
    except smtplib.SMTPAuthenticationError as e:
        return False, f"SMTP auth rejected ({type(e).__name__})"
    except smtplib.SMTPException as e:
        return False, f"SMTP error ({type(e).__name__})"
    except ssl.SSLError as e:
        return False, f"SMTP TLS error ({type(e).__name__})"
    except socket.gaierror as e:
        return False, f"SMTP DNS error ({type(e).__name__})"
    except (socket.timeout, OSError, ConnectionRefusedError) as e:
        return False, f"SMTP connect error ({type(e).__name__})"
    except ValueError as e:
        return False, str(e)
    except Exception as e:  # noqa: BLE001
        return False, f"SMTP unexpected error: {type(e).__name__}"


def check_mailbox_identity() -> tuple[bool, str]:
    smtp_user = _get("SMTP_USERNAME").casefold()
    imap_user = (_get("IMAP_USERNAME") or _get("SMTP_USERNAME")).casefold()
    if smtp_user and imap_user and smtp_user != imap_user:
        return False, "SMTP_USERNAME and IMAP_USERNAME must match for this mailbox check"
    return True, "SMTP and IMAP usernames match"


def main() -> int:
    print("=== R FLOW SMTP/IMAP Readiness Validation ===")
    print()

    results = []

    ok, msg = check_imap()
    results.append(("IMAP authentication", ok, msg))
    print(f"  [{'PASS' if ok else 'FAIL'}] IMAP: {msg}")

    ok, msg = check_smtp()
    results.append(("SMTP authentication", ok, msg))
    print(f"  [{'PASS' if ok else 'FAIL'}] SMTP: {msg}")

    ok, msg = check_mailbox_identity()
    results.append(("Mailbox identity", ok, msg))
    print(f"  [{'PASS' if ok else 'FAIL'}] Mailbox: {msg}")

    print()
    all_pass = all(ok for _, ok, _ in results)
    if all_pass:
        print("STATUS: Mailbox credentials verified (read-only, no mail sent)")
    else:
        print("STATUS: Zoho readiness NOT verified")
        print()
        print("Required .env entries (never commit):")
        print("  SMTP_HOST / SMTP_PORT / SMTP_USERNAME / SMTP_PASSWORD")
        print("  IMAP_HOST / IMAP_PORT / IMAP_USERNAME / IMAP_PASSWORD")

    return 0 if all_pass else 1


if __name__ == "__main__":
    sys.exit(main())
