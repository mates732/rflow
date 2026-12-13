import runpy

from rflow.paths import PROJECT_ROOT


def _readiness():
    return runpy.run_path(str(PROJECT_ROOT / "scripts" / "zoho-readiness.py"))


def test_mail_readiness_does_not_expose_auth_error_text(monkeypatch):
    import smtplib

    readiness = _readiness()
    monkeypatch.setenv("SMTP_HOST", "smtp.example.test")
    monkeypatch.setenv("SMTP_PORT", "465")
    monkeypatch.setenv("SMTP_USERNAME", "sender@example.test")
    monkeypatch.setenv("SMTP_PASSWORD", "fixture-secret")

    class FakeSMTP:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def ehlo(self, *_args):
            pass

        def login(self, *_args):
            raise smtplib.SMTPAuthenticationError(535, b"fixture-secret server detail")

    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSMTP)
    ok, detail = readiness["check_smtp"]()

    assert not ok
    assert "fixture-secret" not in detail
    assert "server detail" not in detail


def test_mail_readiness_rejects_invalid_port_without_connecting(monkeypatch):
    import smtplib

    readiness = _readiness()
    monkeypatch.setenv("SMTP_HOST", "smtp.example.test")
    monkeypatch.setenv("SMTP_PORT", "70000")
    monkeypatch.setenv("SMTP_USERNAME", "sender@example.test")
    monkeypatch.setenv("SMTP_PASSWORD", "fixture-secret")

    def forbidden_connect(*_args, **_kwargs):
        raise AssertionError("invalid ports must be rejected before connecting")

    monkeypatch.setattr(smtplib, "SMTP", forbidden_connect)
    monkeypatch.setattr(smtplib, "SMTP_SSL", forbidden_connect)
    ok, detail = readiness["check_smtp"]()

    assert not ok
    assert detail == "SMTP_PORT must be a valid TCP port"


def test_mail_readiness_requires_matching_mailbox_identity(monkeypatch):
    readiness = _readiness()
    monkeypatch.setenv("SMTP_USERNAME", "sender@example.test")
    monkeypatch.setenv("IMAP_USERNAME", "other@example.test")

    ok, detail = readiness["check_mailbox_identity"]()

    assert not ok
    assert "must match" in detail
