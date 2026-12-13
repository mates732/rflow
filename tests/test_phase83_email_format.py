"""Tests for email formatter."""

import pytest
from rflow.email_formatter import format_plain_text, format_html, build_multipart_email


def test_plain_text_no_metadata():
    body = "Dobrý den,\n\nTo je test.\n\nS pozdravem,\nrTech"
    result = format_plain_text(body)
    assert "===" not in result
    assert "TEST" not in result
    assert "Dobrý den," in result


def test_plain_text_normalizes_whitespace():
    body = "Line 1\n\n\n\n\nLine 2"
    result = format_plain_text(body)
    assert "\n\n\n" not in result


def test_html_has_proper_styling():
    body = "Dobrý den,\n\nTo je test.\n\nS pozdravem,\nrTech"
    result = format_html(body)
    assert "font-size:15px" in result or "font-size:14px" in result or "font-size:16px" in result
    assert "line-height:1.5" in result
    assert "font-family:Arial" in result
    assert "background-color:#ffffff" in result


def test_html_no_metadata():
    body = "Dobrý den,\n\nTo je test."
    result = format_html(body)
    assert "===" not in result
    assert "END OF TEST" not in result


def test_multipart_has_both_parts():
    msg = build_multipart_email(
        subject="Test",
        body="Dobrý den,\n\nTo je test.",
        from_addr="test@example.com",
        to_addr="recipient@example.com",
    )
    parts = msg.get_payload()
    assert len(parts) == 2
    assert parts[0].get_content_type() == "text/plain"
    assert parts[1].get_content_type() == "text/html"


def test_plain_and_html_equivalent_content():
    body = "Dobrý den,\n\nTo je testovací zpráva.\n\nS pozdravem,\nrTech"
    msg = build_multipart_email(
        subject="Test",
        body=body,
        from_addr="test@example.com",
        to_addr="recipient@example.com",
    )
    parts = msg.get_payload()
    plain = parts[0].get_payload(decode=True).decode("utf-8")
    html = parts[1].get_payload(decode=True).decode("utf-8")
    assert "Dobrý den," in plain
    assert "Dobrý den," in html
    assert "testovací zpráva" in plain
    assert "testovací zpráva" in html


def test_paragraph_spacing_preserved():
    body = "Paragraph one.\n\nParagraph two."
    result = format_plain_text(body)
    assert "Paragraph one." in result
    assert "Paragraph two." in result
    assert "\n\n" in result


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
