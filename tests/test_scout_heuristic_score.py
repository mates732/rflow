"""Tests for Scout heuristic scoring with generic mailbox penalty and other rules."""

import pytest
from types import SimpleNamespace
from rflow.agents.scout import Scout
from rflow.models.prospect import Prospect


def make_config(icp_titles=None, icp_industries=None, icp_company_size=None):
    """Create a minimal config for testing."""
    return SimpleNamespace(
        icp=SimpleNamespace(
            titles=icp_titles or ["Owner", "Founder", "CEO", "Managing Director"],
            industries=icp_industries or ["Hair and beauty studio", "Barbershop / men's hair salon", "Beauty and wellness studio"],
            company_size=icp_company_size or "1-200 employees",
            geography=["Czech Republic"],
        ),
        channels=SimpleNamespace(linkedin=SimpleNamespace(enabled=False)),
        product=SimpleNamespace(description="Virtual receptionist"),
    )


def make_env():
    return SimpleNamespace()


def make_brain():
    return None


def make_state():
    """Minimal fake state."""
    class FakeState:
        async def prospect_exists(self, **kw):
            return False
        async def get_company_by_domain(self, domain):
            return None
        async def add_observations(self, rows, run_id=""):
            return len(rows)
    return FakeState()


def make_scout(config=None):
    if config is None:
        config = make_config()
    scout = Scout(
        brain=make_brain(),
        state=make_state(),
        config=config,
        env=make_env(),
    )
    return scout


class TestHeuristicScore:
    """Tests for _heuristic_score method."""

    def test_generic_mailbox_capped_at_20(self):
        """Generic mailboxes (company_inbox source) must be capped at 20."""
        scout = make_scout()
        contact = Prospect(
            email="info@firma13.cz",
            email_status="verified",
            title="Reception / General inbox",
            company="Fictional Company 170",
            industry="Beauty salon / hairdressing",
            source="company_inbox",
            is_company_inbox=True,
        )
        score = scout._heuristic_score(contact)
        assert 1 <= score <= 20, f"Generic mailbox score {score} should be 1-20"

    def test_generic_mailbox_with_verified_email_still_capped(self):
        """Even with verified email, generic mailbox stays at 1-20."""
        scout = make_scout()
        contact = Prospect(
            email="info@firma13.cz",
            email_status="verified",
            title="General inbox",
            company="Fictional Company 170",
            industry="Beauty salon / hairdressing",
            source="company_inbox",
        )
        score = scout._heuristic_score(contact)
        assert 1 <= score <= 20

    def test_generic_mailbox_with_industry_match_still_capped(self):
        """Industry match doesn't lift generic mailbox above 20."""
        scout = make_scout()
        contact = Prospect(
            email="info@firma13.cz",
            email_status="verified",
            title="General inbox",
            company="Fictional Company 170",
            industry="Beauty salon / hairdressing",
            source="company_inbox",
        )
        score = scout._heuristic_score(contact)
        assert 1 <= score <= 20

    def test_named_owner_with_verified_email_gets_full_score(self):
        """Named decision-maker with verified email gets full scoring."""
        scout = make_scout()
        contact = Prospect(
            first_name="Jan",
            last_name="Novak",
            email="jan.novak@firma13.cz",
            email_status="verified",
            title="Owner",
            seniority="c_suite",
            company="Fictional Company 170",
            industry="Beauty salon / hairdressing",
            company_size="11-50 employees",
            source="website",
        )
        score = scout._heuristic_score(contact)
        # base 40 + title_match 25 + seniority 20 + industry 10 + size_match 10 + verified 8 = 113 -> capped at 100
        assert score == 100, f"Named owner score {score} should be 100"

    def test_named_manager_gets_seniority_bonus(self):
        """Managing Director title gets seniority bonus (matches ICP)."""
        scout = make_scout()
        contact = Prospect(
            first_name="Petra",
            last_name="Svobodova",
            email="petra@firma80.cz",
            email_status="verified",
            title="Managing Director",
            seniority="director",
            company="Fictional Company 177",
            industry="Hair and beauty studio",
            company_size="1-10 employees",
            source="website",
        )
        score = scout._heuristic_score(contact)
        # base 40 + title_match 25 + seniority 10 + industry 10 + size_match 10 + verified 8 = 103 -> capped at 100
        assert score == 100, f"Managing Director score {score} should be 100"

    def test_unknown_company_size_no_bonus(self):
        """Unknown company size gives no bonus, not negative."""
        scout = make_scout()
        contact = Prospect(
            first_name="Jan",
            last_name="Novak",
            email="jan@firma33.cz",
            email_status="verified",
            title="Owner",
            seniority="c_suite",
            company="Fictional Company 146",
            industry="Barbershop / men's hair salon",
            company_size="",  # Unknown
            source="website",
        )
        score = scout._heuristic_score(contact)
        # base 40 + title_match 25 + seniority 20 + industry 10 + size 0 + verified 8 = 103 -> capped at 100
        assert score == 100, f"Unknown size score {score} should be 100 (no size bonus, no penalty)"

    def test_missing_purchase_intent_no_penalty(self):
        """Missing purchase intent signals don't reduce score."""
        scout = make_scout()
        contact = Prospect(
            first_name="Jan",
            last_name="Novak",
            email="jan@firma60.cz",
            email_status="verified",
            title="Owner",
            seniority="c_suite",
            company="Fictional Company 122",
            industry="Barbershop / men's hair salon",
            company_size="1-5 employees",
            source="website",
            personalization_notes="",  # No hiring signal
        )
        score = scout._heuristic_score(contact)
        # base 40 + title_match 25 + seniority 20 + industry 10 + size_match 10 + verified 8 = 113 -> 100
        assert score == 100

    def test_hiring_signal_bonus(self):
        """Verified hiring signal adds bonus."""
        scout = make_scout()
        contact = Prospect(
            first_name="Jan",
            last_name="Novak",
            email="jan@firma12.cz",
            email_status="verified",
            title="Owner",
            seniority="c_suite",
            company="Fictional Company 154",
            industry="Beauty and wellness studio",
            company_size="1-10 employees",
            source="website",
            personalization_notes="Signal: hiring for receptionist",
        )
        score = scout._heuristic_score(contact)
        # base 40 + title_match 25 + seniority 20 + industry 10 + size_match 10 + verified 8 + hiring 10 = 123 -> 100
        assert score == 100

    def test_public_phone_not_direct_contact(self):
        """A public company phone without named contact doesn't make it a named prospect."""
        scout = make_scout()
        contact = Prospect(
            email="info@firma12.cz",
            email_status="verified",
            phone="+420 773 274 649",
            phone_verified=True,
            title="General inbox",
            company="Fictional Company 154",
            industry="Beauty and wellness studio",
            company_size="1-10 employees",
            source="company_inbox",
        )
        score = scout._heuristic_score(contact)
        # Still a company inbox -> capped at 20
        assert 1 <= score <= 20, f"Public phone shouldn't lift generic mailbox: {score}"

    def test_verified_email_not_decision_maker(self):
        """Verified email on generic mailbox doesn't make it a decision-maker contact."""
        scout = make_scout()
        contact = Prospect(
            email="beauty@firma80.cz",
            email_status="verified",
            title="Reception / General inbox",
            company="Fictional Company 177",
            industry="Hair and beauty studio",
            company_size="1-10 employees",
            source="company_inbox",
        )
        score = scout._heuristic_score(contact)
        assert 1 <= score <= 20

    def test_low_score_filter_in_score_contacts(self):
        """_score_contacts filters out prospects below 30."""
        # This tests the integration: heuristic scores capped at 20 for inbox
        # means they get filtered out by the >= 30 filter
        scout = make_scout()

        # Create inbox prospect (score will be <= 20)
        inbox = Prospect(
            email="info@test.cz",
            email_status="verified",
            title="General inbox",
            company="Test",
            industry="Hair and beauty studio",
            source="company_inbox",
        )

        # Create named prospect (score will be > 30)
        named = Prospect(
            first_name="Jan",
            last_name="Novak",
            email="jan@test.cz",
            email_status="verified",
            title="Owner",
            seniority="c_suite",
            company="Test",
            industry="Hair and beauty studio",
            company_size="1-10 employees",
            source="website",
        )

        inbox_score = scout._heuristic_score(inbox)
        named_score = scout._heuristic_score(named)

        # Assign scores to contacts (simulating what _score_contacts does)
        inbox.score = inbox_score
        named.score = named_score

        assert inbox_score <= 20
        assert named_score >= 30

        # In _score_contacts, contacts with score < 30 are filtered out
        contacts = [inbox, named]
        contacts = [c for c in contacts if c.score >= 30]
        assert len(contacts) == 1
        assert contacts[0].first_name == "Jan"


class TestSizeMatching:
    """Tests for _size_matches_icp helper."""

    def test_exact_match(self):
        scout = make_scout()
        assert scout._size_matches_icp("1-10 employees") is True

    def test_overlap_match(self):
        scout = make_scout()
        # ICP: 1-200, Company: 11-50 -> overlaps
        assert scout._size_matches_icp("11-50 employees") is True

    def test_no_overlap(self):
        scout = make_scout()
        # ICP: 1-200, Company: 500+ -> no overlap
        assert scout._size_matches_icp("500+ employees") is False

    def test_unknown_size(self):
        scout = make_scout()
        assert scout._size_matches_icp("") is False
        assert scout._size_matches_icp(None) is False

    def test_string_containment_fallback(self):
        scout = make_scout(make_config(icp_company_size="small"))
        assert scout._size_matches_icp("small business") is True
        assert scout._size_matches_icp("medium business") is False


if __name__ == "__main__":
    pytest.main([__file__, "-v"])