"""Tests for canonical sender signature."""

import pytest
from rflow.email_formatter import (
    normalize_signature,
    format_plain_text,
    format_html,
    build_multipart_email,
    CANONICAL_SIGNATURE,
)


def test_canonical_signature_constant():
    assert CANONICAL_SIGNATURE == "S pozdravem,\n\nAlex\nrTech"


def test_normalize_adds_signature():
    body = "Dobrý den,\n\nTo je test."
    result = normalize_signature(body)
    assert result.endswith(CANONICAL_SIGNATURE)


def test_normalize_no_duplicate():
    body = "Dobrý den,\n\nTo je test.\n\n" + CANONICAL_SIGNATURE
    result = normalize_signature(body)
    assert result.count(CANONICAL_SIGNATURE) == 1


def test_normalize_replaces_legacy_rtech():
    body = "Dobrý den,\n\nTo je test.\n\nS pozdravem,\n\nrTech"
    result = normalize_signature(body)
    assert result.endswith(CANONICAL_SIGNATURE)
    assert "rTech Team" not in result or result.count("rTech") == 1


def test_normalize_replaces_legacy_rtech_team():
    body = "Dobrý den,\n\nTo je test.\n\nS pozdravem,\n\nrTech Team"
    result = normalize_signature(body)
    assert result.endswith(CANONICAL_SIGNATURE)


def test_plain_text_has_signature():
    body = "Dobrý den,\n\nTo je test."
    result = format_plain_text(body)
    assert "S pozdravem," in result
    assert "Alex" in result
    assert "rTech" in result


def test_html_has_signature():
    body = "Dobrý den,\n\nTo je test."
    result = format_html(body)
    assert "S pozdravem," in result
    assert "Alex" in result
    assert "rTech" in result


def test_czech_diacritics_preserved():
    body = "Dobrý den,\n\nZkouška diakritiky: čšřžýáíéúů."
    result = format_plain_text(body)
    assert "čšřžýáíéúů" in result
    assert "Alex" in result


def test_multipart_signature():
    msg = build_multipart_email(
        subject="Test",
        body="Dobrý den,\n\nTo je test.",
        from_addr="test@example.com",
        to_addr="recipient@example.com",
    )
    parts = msg.get_payload()
    plain = parts[0].get_payload(decode=True).decode("utf-8")
    html = parts[1].get_payload(decode=True).decode("utf-8")
    assert "Alex" in plain
    assert "Alex" in html
    assert "rTech" in plain
    assert "rTech" in html


def test_quoted_message_not_modified():
    body = "Dobrý den,\n\nOdpověď.\n\n> Původní zpráva\n> Od: someone@example.com"
    result = normalize_signature(body)
    assert "> Původní zpráva" in result
    assert "> Od: someone@example.com" in result


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
