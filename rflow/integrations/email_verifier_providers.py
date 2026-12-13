"""Email verification provider abstraction layer.

Defines a common interface for all email verification providers and provides
mock implementations for testing. Real implementations delegate to the
existing verification functions in email_finder.py.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any


@dataclass
class VerificationResult:
    """Normalized result from any email verification provider."""
    email: str
    status: str  # verified / risky / invalid / unknown
    catch_all: bool = False
    confidence: float = 0.0
    provider_response: dict | None = None
    error: str | None = None

    @property
    def is_verified(self) -> bool:
        return self.status == "verified"

    @property
    def is_sendable(self) -> bool:
        return self.status == "verified"

    @property
    def is_risky(self) -> bool:
        return self.status == "risky"

    @property
    def is_invalid(self) -> bool:
        return self.status == "invalid"


class EmailVerificationProvider(ABC):
    """Abstract base class for email verification providers."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Provider identifier (e.g., 'reoon', 'zerobounce', 'hunter', 'smtp')."""
        pass

    @abstractmethod
    async def verify(self, email: str) -> VerificationResult | None:
        """Verify a single email address.

        Returns VerificationResult on success (even if status is invalid/risky),
        or None if the provider is unavailable/errored.
        """
        pass


class ReoonProvider(EmailVerificationProvider):
    """Reoon email verifier provider (real implementation)."""

    def __init__(self, api_key: str):
        self.api_key = api_key

    @property
    def name(self) -> str:
        return "reoon"

    async def verify(self, email: str) -> VerificationResult | None:
        from rflow.integrations.email_finder import verify_reoon

        verdict = await verify_reoon(email, self.api_key)
        if verdict is None:
            return None
        return VerificationResult(
            email=email,
            status=_status_from_reoon_verdict(verdict),
            catch_all=verdict.get("catch_all", False),
            provider_response=verdict,
        )


class ZeroBounceProvider(EmailVerificationProvider):
    """ZeroBounce email verifier provider (real implementation)."""

    def __init__(self, api_key: str):
        self.api_key = api_key

    @property
    def name(self) -> str:
        return "zerobounce"

    async def verify(self, email: str) -> VerificationResult | None:
        from rflow.integrations.email_finder import verify_zerobounce

        verdict = await verify_zerobounce(email, self.api_key)
        if verdict is None:
            return None
        return VerificationResult(
            email=email,
            status=_status_from_zerobounce_verdict(verdict),
            catch_all=verdict.get("catch_all", False),
            provider_response=verdict,
        )


class HunterProvider(EmailVerificationProvider):
    """Hunter email verifier provider (real implementation)."""

    def __init__(self, api_key: str):
        self.api_key = api_key

    @property
    def name(self) -> str:
        return "hunter"

    async def verify(self, email: str) -> VerificationResult | None:
        from rflow.integrations.email_finder import verify_hunter

        verdict = await verify_hunter(email, self.api_key)
        if verdict is None:
            return None
        return VerificationResult(
            email=email,
            status=_status_from_hunter_verdict(verdict),
            catch_all=verdict.get("catch_all", False),
            provider_response=verdict,
        )


class SMTPProvider(EmailVerificationProvider):
    """SMTP RCPT check provider (real implementation).

    SMTP acceptance alone is NOT sufficient for "verified" status because
    catch-all domains accept all addresses. This provider performs an
    additional catch-all probe when SMTP accepts the address.
    """

    @property
    def name(self) -> str:
        return "smtp"

    async def verify(self, email: str) -> VerificationResult | None:
        from rflow.integrations.email_finder import verify_email_smtp, detect_catch_all

        result = await verify_email_smtp(email)
        if result is None:
            return None
        
        if result is True:
            # SMTP accepted the address - but could be catch-all
            domain = email.rsplit("@", 1)[1]
            catch_all = await detect_catch_all(domain)
            if catch_all is True:
                return VerificationResult(
                    email=email,
                    status="risky",
                    catch_all=True,
                    confidence=0.5,
                    provider_response={"smtp_code": 250, "catch_all": True},
                )
            # Not a catch-all (or couldn't determine) - treat as verified with lower confidence
            return VerificationResult(
                email=email,
                status="verified",
                catch_all=False,
                confidence=0.6,
                provider_response={"smtp_code": 250, "catch_all": catch_all},
            )
        
        # SMTP rejected the address
        return VerificationResult(
            email=email,
            status="invalid",
            catch_all=False,
            confidence=0.8,
            provider_response={"smtp_code": "550/551/553"},
        )


# ── Mock providers for testing ──

class MockVerificationProvider(EmailVerificationProvider):
    """Configurable mock provider for testing.

    Allows pre-programming responses for specific emails or patterns.
    """

    def __init__(self, name: str = "mock"):
        self._name = name
        self._responses: dict[str, VerificationResult | None] = {}
        self._default_response: VerificationResult | None = None
        self._call_log: list[str] = []

    @property
    def name(self) -> str:
        return self._name

    def set_response(self, email: str, result: VerificationResult | None) -> None:
        """Set a specific response for an email address."""
        self._responses[email.lower()] = result

    def set_default(self, result: VerificationResult | None) -> None:
        """Set default response for any email not explicitly configured."""
        self._default_response = result

    async def verify(self, email: str) -> VerificationResult | None:
        self._call_log.append(email)
        email_lower = email.lower()
        if email_lower in self._responses:
            return self._responses[email_lower]
        return self._default_response

    def get_call_log(self) -> list[str]:
        return self._call_log.copy()

    def clear_call_log(self) -> None:
        self._call_log.clear()


class MockReoonProvider(MockVerificationProvider):
    """Mock Reoon provider with pre-configured common scenarios."""

    def __init__(self):
        super().__init__("reoon")
        self.set_default(VerificationResult(
            email="",
            status="unknown",
            provider_response={"status": "unknown"},
        ))


class MockZeroBounceProvider(MockVerificationProvider):
    """Mock ZeroBounce provider with pre-configured common scenarios."""

    def __init__(self):
        super().__init__("zerobounce")
        self.set_default(VerificationResult(
            email="",
            status="unknown",
            provider_response={"status": "unknown"},
        ))


class MockHunterProvider(MockVerificationProvider):
    """Mock Hunter provider with pre-configured common scenarios."""

    def __init__(self):
        super().__init__("hunter")
        self.set_default(VerificationResult(
            email="",
            status="unknown",
            provider_response={"status": "unknown"},
        ))


class MockSMTPProvider(MockVerificationProvider):
    """Mock SMTP provider with pre-configured common scenarios."""

    def __init__(self):
        super().__init__("smtp")
        self.set_default(VerificationResult(
            email="",
            status="unknown",
        ))


# ── Provider factory ──

def create_provider(provider_type: str, api_key: str = "") -> EmailVerificationProvider | None:
    """Factory function to create verification providers.

    Args:
        provider_type: One of 'reoon', 'zerobounce', 'hunter', 'smtp', 'mock'
        api_key: API key for the provider (ignored for mock/smtp)

    Returns:
        EmailVerificationProvider instance or None if type unknown
    """
    provider_type = provider_type.lower()
    if provider_type == "reoon" and api_key:
        return ReoonProvider(api_key)
    if provider_type == "zerobounce" and api_key:
        return ZeroBounceProvider(api_key)
    if provider_type == "hunter" and api_key:
        return HunterProvider(api_key)
    if provider_type == "smtp":
        return SMTPProvider()
    if provider_type == "mock":
        return MockVerificationProvider()
    return None


def create_mock_provider(provider_type: str) -> MockVerificationProvider:
    """Create a mock provider of the specified type."""
    provider_type = provider_type.lower()
    if provider_type == "reoon":
        return MockReoonProvider()
    if provider_type == "zerobounce":
        return MockZeroBounceProvider()
    if provider_type == "hunter":
        return MockHunterProvider()
    if provider_type == "smtp":
        return MockSMTPProvider()
    return MockVerificationProvider(provider_type)


# ── Verdict translation helpers (extracted from email_finder) ──

def _status_from_reoon_verdict(verdict: dict) -> str:
    from rflow.integrations.email_finder import _status_from_verdict
    return _status_from_verdict(verdict) or "unknown"


def _status_from_zerobounce_verdict(verdict: dict) -> str:
    from rflow.integrations.email_finder import _status_from_verdict
    return _status_from_verdict(verdict) or "unknown"


def _status_from_hunter_verdict(verdict: dict) -> str:
    from rflow.integrations.email_finder import _status_from_verdict
    return _status_from_verdict(verdict) or "unknown"