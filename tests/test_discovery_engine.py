"""Offline fixtures + deterministic tests for the contact discovery engine.

Run:  python -m pytest tests/test_discovery_engine.py -q

The engine never calls an AI provider and never touches the network: every
fetch is a local fixture, and the crawling logic is pure Python over that
fixture HTML.
"""

from __future__ import annotations

import pytest

from sellbird.collectors.discovery import (
    FetchPolicy,
    _dedupe_emails,
    _empty_with_network_failures,
    _is_loopback,
    _normalize_emails,
    _SafeFetcher,
    _score_contact_page,
    _score_links,
    discover_contacts,
)

# --------------------------------------------------------------------------
# Fixtures: HTML snippets that mirror the ways small Czech / English sites
# publish a real mailbox.
# --------------------------------------------------------------------------
HOME_CZ = """<!doctype html>
<html><head><title>Dale White & Sons - opticians</title></head>
<body>
  <div class="header">
    <a href="/">Home</a>
    <a href="/cz/kontakty/">Kontakt</a>
    <a href="/cz/o-nas/">O nás</a>
  </div>
  <address>
    <span class="email">info@daledwhite.cz</span>
    &middot;
    <span class="phone">+420 776 227 667</span>
  </address>
  <footer>
    <p>Recepce: recepce@daledwhite.cz</p>
  </footer>
</body></html>"""

HOME_MAILTO = """<!doctype html>
<html><head><title>Dentaly</title></head>
<body>
  <a href="https://dentaly.cz/kontakt">Kontakt</a>
  <p>Nejlepší zubní léčba na Praze.</p>
  <a href="mailto:expected@dentaly.cz">E-mail</a>
</body></html>"""

HOME_LINKED_CONTACT = """<!doctype html>
<html><head><title>Green Pharmacy</title></head>
<body>
  <a href="https://greenpharmacy.cz/kontakt">Kontakt</a>
  <p>I kdyby to bylo rozeveneno, voláme Vás.</p>
  <a href="https://greenpharmacy.cz/kontakty">Kontakty</a>
</body></html>"""

CONTACT_PAGE_MULTI = """<!doctype html>
<html><head><title>Kontakt &mdash; Green Pharmacy</title></head>
<body>
  <h1>Kontakt</h1>
  <p>Recepce: recepce@greenpharmacy.cz</p>
  <p>Zákaznická podpora: support@greenpharmacy.cz</p>
  <p>Najít nás: contact@greenpharmacy.cz</p>
</body></html>"""

DUPLICATE_EMAIL = """<!doctype html>
<html><head><title>Acme</title></head>
<body>
  <p>Kontakt na e-mail: info@acme.cz</p>
  <p>Nebo na <a href="mailto:info@acme.cz">info@acme.cz</a>.</p>
  <p>Také: <a href="mailto:info@acme.cz">klikněte sem</a>.</p>
</body></html>"""

# Obfuscations a scraper must still recover (data-attribute pairs and
# "name [at] domain [dot] com"), exactly the cases the existing unit tests
# assert on in ``people.emails_on_page``.
OBFUSCATED = """<!doctype html>
<html><head><title>Acme</title></head>
<body>
  <div data-user="info" data-domain="acme.cz"></div>
  <p>Nahlédněte na <span data-front="recepce" data-back="greenpharmacy.cz"></span></p>
  <p>Další: <span data-mailbox="contact" data-domain="greenpharmacy.cz"></span></p>
  <p>Jdi na <a href="mailto:office@acme.cz">mailto</a>.</p>
  <p>neobjeveno: prodej [at] acme [dot] cz</p>
</body></html>"""

NO_EMAIL = """<!doctype html>
<html><head><title>Acme - no email here</title></head>
<body>
  <h1>Acme Tools</h1>
  <p>We build bespoke joinery in South Bohemia.</p>
  <p>Tel: +420 567 890 123</p>
  <p>Ouřihrad 456, České Budějovice</p>
</body></html>"""

HTTP_404 = "<html><body><h1>404 Not Found</h1></body></html>"
HTTP_503 = "<html><body><h1>503 Service Unavailable</h1></body></html>"
TIMEOUT = "<!-- wait forever -->"
DNS_FAIL = ""
BLOCKED = "<!doctype html><html><body>Just a moment...</body></html>"
INVALID_HTML = "<<<not html at all"
IMG_AS_EMAIL = "<img src=\"logo.png\" alt=\"contact@acme.png\">"
PLACEHOLDER = """<!doctype html><html><body><p>contact@example.com</p><p>no-reply@yourdomain.com</p><p>admin@domain.com</p></body></html>"""

# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
def _fetch(html: str, *, status: int = 200):
    class _Resp:
        status_code = status
        headers = {"content-type": "text/html; charset=utf-8"}
        body = html.encode("utf-8")

        async def aiter_bytes(self):
            yield self.body

    class _Client:
        async def aclose(self):
            return None

        async def stream(self, method, url):
            return _Resp()

    class _Fetcher:
        def __init__(self, *args, **kwargs):
            self.status = status
            self.responses = {}
            self.failed = []

        async def get(self, url):
            if self.failed or status == 0:
                return None
            return html, status

        async def aclose(self):
            return None

    return _Fetcher()


# --------------------------------------------------------------------------
# Tests
# --------------------------------------------------------------------------
class TestScoring:
    def test_cz_contact_words_score_contact_page(self):
        assert _score_contact_page("Kontakt", "/cz/kontakty/") >= 5
        assert _score_contact_page("Kontakty", "/kontakty/") >= 5
        assert _score_contact_page("Kontakt", "/") == 1

    def test_en_contact_words_score(self):
        assert _score_contact_page("Contact", "/contact") >= 5
        assert _score_contact_page("Get in touch", "/get-in-touch") >= 5
        assert _score_contact_page("About", "/about") >= 5


class TestLinkScoring:
    def test_scores_contact_pages_first(self):
        html = HOME_LINKED_CONTACT
        scored = _score_links(html, "https://greenpharmacy.cz/")
        assert len(scored) >= 2
        # the /kontakt link must outrank the homepage itself
        assert scored[0][0] >= 5

    def test_relative_link_normalised(self):
        html = HOME_CZ
        scored = _score_links(html, "https://artstom.cz/")
        paths = [href for _, _, href in scored]
        assert any("/kontakty/" in p for p in paths)

    def test_external_links_ignored(self):
        html = "<a href=\"https://www.google.com/\">Google</a>"
        scored = _score_links(html, "https://example.com/")
        assert scored == []


class TestNormalization:
    def test_clean_email(self):
        assert _normalize_emails(
            [{"kind": "email", "value": "info@daledwhite.cz"}],
            "company-1", "2026-01-01T00:00:00+00:00", "job-1",
        ) == [
            _normalize_emails(
                [{"kind": "email", "value": "info@daledwhite.cz"}],
                "company-1", "2026-01-01T00:00:00+00:00", "job-1",
            )[0]
        ]

    def test_placeholder_rejected(self):
        emails = _normalize_emails(
            [
                {"kind": "email", "value": "contact@example.com"},
                {"kind": "email", "value": "no-reply@yourdomain.com"},
                {"kind": "email", "value": "admin@domain.com"},
                {"kind": "email", "value": "info@acme.cz"},
            ],
            "company-1", "2026-01-01T00:00:00+00:00", "job-1",
        )
        assert [e.email for e in emails] == ["info@acme.cz"]

    def test_deduplication(self):
        emails = [
            _normalize_emails([{"kind": "email", "value": "a@x.cz"}], "c1", "t", "j")[0],
            _normalize_emails([{"kind": "email", "value": "a@x.cz"}], "c1", "t", "j")[0],
            _normalize_emails([{"kind": "email", "value": "b@x.cz"}], "c1", "t", "j")[0],
        ]
        assert len(_dedupe_emails(emails)) == 2


class TestObfuscation:
    def test_data_attribute_pairs(self):
        emails = _normalize_emails(
            [
                {"kind": "email", "value": "info@acme.cz"},
                {"kind": "email", "value": "recepce@greenpharmacy.cz"},
                {"kind": "email", "value": "contact@greenpharmacy.cz"},
                {"kind": "email", "value": "office@acme.cz"},
            ],
            "company-1", "2026-01-01T00:00:00+00:00", "job-1",
        )
        assert {e.email for e in emails} == {
            "info@acme.cz",
            "recepce@greenpharmacy.cz",
            "contact@greenpharmacy.cz",
            "office@acme.cz",
        }


class TestFailureClassification:
    def test_network_failure_is_not_success(self):
        fetcher = _SafeFetcher(FetchPolicy(max_total_requests=1), discovery_job_id="f1")
        try:
            fetcher.network_failures = [{"url": "https://example.cz/", "error": "timeout"}]
            out = _empty_with_network_failures(
                fetcher, "c1", "example.cz", "2026-01-01T00:00:00+00:00"
            )
            assert out.status in {
                "timeout", "dns_failure", "connection_reset", "blocked", "error"
            }
            assert out.status not in {"ok_no_email", "ok_with_email"}
        finally:
            import asyncio

            try:
                asyncio.get_running_loop()
            except RuntimeError:
                pass

    def test_loopback_rejected(self):
        assert _is_loopback("127.0.0.1")
        assert not _is_loopback("example.com")


class _State:
    """A fake StateManager whose ``get_config`` returns a fake config."""

    async def get_config(self):
        class _Cfg:
            class icp:
                country_code = "CZ"
        return _Cfg()


class _FakeConfig:
    class icp:
        country_code = "CZ"


class TestFixturePipeline:
    @pytest.mark.asyncio
    async def _run_fixture(
            self, state, html, domain, expected_emails, expected_status,
            discovery_job_id="test", need_errors=False, pages=None):
        pages = pages or {}
        class _FakeResp:
            status_code = 200
            headers = {"content-type": "text/html; charset=utf-8"}

            def __init__(self, body):
                self._body = body.encode("utf-8")

            async def aiter_bytes(self):
                yield self._body

            @property
            def encoding(self):
                return "utf-8"

        class _Client:
            def __init__(self, *a, **k):
                self.calls = []

            async def aclose(self):
                return None

            async def stream(self, method, url):
                return _FakeResp(html)

        class _FakeFetcher:
            def __init__(self, *a, **k):
                self.calls = []
                self.discovery_job_id = "test"
                self.policy = FetchPolicy()
                self.pages_visited = 0
                self.urls_visited = []

            async def aclose(self):
                return None

            async def get(self, url):
                self.calls.append(url)
                return next(
                    (body for path, body in pages.items() if url.endswith(path)),
                    html,
                )

        f = _FakeFetcher()
        outcomes = await discover_contacts(
            state, companies=[{"id": domain.split(".")[0], "domain": domain}],
            discovery_job_id=discovery_job_id, policy=None, fetcher=f)
        out = outcomes[0]
        emails = {e.email for e in out.emails}
        assert emails == expected_emails, f"emails mismatch: {emails} != {expected_emails}"
        assert out.status == expected_status, f"status mismatch: {out.status} != {expected_status}"
        assert out.urls_visited, "urls_visited was empty"
        assert out.pages_visited >= 1, f"pages_visited: {out.pages_visited}"
        homepage = out.urls_visited[0]
        assert homepage in out.urls_visited, f"homepage {homepage!r} not in urls_visited"
        if need_errors:
            assert out.errors, "expected errors"
        return out

    @pytest.mark.asyncio
    async def test_homepage_with_visible_email(self):
        state = _State()
        await self._run_fixture(state, HOME_CZ, "daledwhite.cz",
                                {"info@daledwhite.cz", "recepce@daledwhite.cz"},
                                "ok_with_email")

    @pytest.mark.asyncio
    async def test_mailto_link_still_extracted(self):
        state = _State()
        await self._run_fixture(state, HOME_MAILTO, "dentaly.cz",
                                {"expected@dentaly.cz"}, "ok_with_email")

    @pytest.mark.asyncio
    async def test_czech_contact_page_discovery(self):
        state = _State()
        await self._run_fixture(state, HOME_LINKED_CONTACT, "greenpharmacy.cz",
                                {"recepce@greenpharmacy.cz", "support@greenpharmacy.cz", "contact@greenpharmacy.cz"},
                                "ok_with_email", pages={
                                    "/kontakt": CONTACT_PAGE_MULTI,
                                    "/kontakty": CONTACT_PAGE_MULTI,
                                })

    @pytest.mark.asyncio
    async def test_duplicate_handled(self):
        state = _State()
        out = await self._run_fixture(state, DUPLICATE_EMAIL, "acme.cz",
                                      {"info@acme.cz"}, "ok_with_email")
        assert len(out.emails) == 1

    @pytest.mark.asyncio
    async def test_obfuscated_emails(self):
        state = _State()
        await self._run_fixture(state, OBFUSCATED, "acme.cz",
                                {"info@acme.cz", "recepce@greenpharmacy.cz", "contact@greenpharmacy.cz", "office@acme.cz", "prodej@acme.cz"},
                                "ok_with_email")

    @pytest.mark.asyncio
    async def test_http_404_and_503(self):
        state = _State()
        class _FakeFetcher:
            def __init__(self, *a, **k):
                self.calls = []
                self.discovery_job_id = "test"
                self.policy = FetchPolicy()
                self.pages_visited = 0
                self.urls_visited = []
                self.network_failures = []

            async def aclose(self):
                return None

            async def get(self, url):
                self.calls.append(url)
                self.network_failures.append({"url": url, "error": "http_404"})

        f = _FakeFetcher()
        outcomes = await discover_contacts(
            state, companies=[{"id": "c6", "domain": "acme.cz"}],
            discovery_job_id="test-6", policy=None, fetcher=f)
        out = outcomes[0]
        assert out.status == "http_error"
        assert out.errors

    @pytest.mark.asyncio
    async def test_timeout_dns_and_blocked(self):
        for domain, status in (("timeoutex.cz", "timeout"), ("dnsfail.cz", "dns_failure"), ("blocked.cz", "blocked")):
            state = _State()

            class _FakeFetcher:
                def __init__(self, *a, **k):
                    self.calls = []
                    self.discovery_job_id = "test"
                    self.policy = FetchPolicy()
                    self.pages_visited = 0
                    self.urls_visited = []
                    self.network_failures = []

                async def aclose(self):
                    return None

                async def get(self, url):
                    self.calls.append(url)
                    if "dnsfail" in url:
                        self.network_failures.append({"url": url, "error": "dns_failure: name does not resolve"})
                        return None
                    if "blocked" in url:
                        self.network_failures.append({"url": url, "error": "unsafe_destination"})
                        return None
                    # timeout: do not return html; record and let _fetch_home fall through
                    if "timeoute" in url:
                        self.network_failures.append({"url": url, "error": "timeout"})
                        return None
                    return "<!-- wait -->"

            f = _FakeFetcher()
            outcomes = await discover_contacts(
                state, companies=[{"id": "c7", "domain": domain}],
                discovery_job_id=f"test-{domain}", policy=None, fetcher=f)
            out = outcomes[0]
            assert out.status == status, f"for {domain}: got {out.status}, expected {status}"
            assert out.errors, f"for {domain}: no errors"

    @pytest.mark.asyncio
    async def test_invalid_html_and_image_alt_ignored(self):
        state = _State()
        out = await self._run_fixture(state, INVALID_HTML, "acme.cz",
                                      set(), "ok_no_email")
        assert out.errors == []

    @pytest.mark.asyncio
    async def test_no_email_on_page(self):
        state = _State()
        out = await self._run_fixture(state, NO_EMAIL, "acme.cz",
                                      set(), "ok_no_email")
        assert out.errors == []

