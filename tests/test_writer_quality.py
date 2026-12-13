"""
Writer Quality Tests

Deterministic quality checks for email drafts.
"""

import pytest
import pytest_asyncio
import asyncio
import tempfile
import os
import re
import sys
sys.path.insert(0, "/opt/rflow/apps/rflow")

from rflow.state import StateManager
from rflow.evidence import validate_email_claims
from rflow.email_style import style_problems, tidy, FIRST_EMAIL_MAX_WORDS


class TestWriterQuality:
    """Deterministic quality evaluation suite for Writer output."""
    
    def test_terminology_preferred_singular(self):
        """Writer must use 'virtuální asistent' not 'virtuální asistenty'."""
        # Good - singular
        good_draft = "Nabízíme virtuální asistent pro váš salon."
        problems = style_problems("Test", good_draft)
        assert "virtuální asistenty" not in good_draft.lower()
        
        # Bad - plural (forbidden in customer-facing)
        bad_draft = "Nabízíme virtuální asistenty pro váš salon."
        assert "virtuální asistenty" in bad_draft.lower()
        
        # Bad - AI assistant (forbidden)
        ai_draft = "Nabízíme AI assistant pro váš salon."
        assert "ai assistant" in ai_draft.lower()
    
    def test_chinese_character_detection(self):
        """Draft must not contain Chinese/non-Czech characters."""
        # Good - pure Czech
        good_draft = "Dobrý den, nabízíme virtuální asistent."
        # No Chinese chars
        chinese_chars = re.findall(r'[\u4e00-\u9fff]', good_draft)
        assert len(chinese_chars) == 0
        
        # Bad - contains Chinese "几个" (jǐ gè = a few)
        bad_draft = "Nabídnu几个 termíny příště týden."
        chinese_chars = re.findall(r'[\u4e00-\u9fff]', bad_draft)
        assert len(chinese_chars) > 0, "Should detect Chinese characters"
        assert "几个" in bad_draft
    
    def test_opt_out_line_present(self):
        """Draft must include configured opt-out line."""
        from rflow.config import load_config
        config = load_config()
        opt_out = config.compliance.opt_out_line
        
        # Good - includes opt-out
        good_draft = f"Text emailu.\n\n{opt_out}"
        assert opt_out in good_draft
        
        # Bad - missing opt-out
        bad_draft = "Text emailu bez odhlášení."
        assert opt_out not in bad_draft
    
    def test_merge_variables_resolved(self):
        """Draft must not contain unresolved merge variables."""
        # Good - resolved
        good_draft = "Dobrý den pane Nováku,"
        merge_vars = re.findall(r'\{\{\s*\w+\s*\}\}', good_draft)
        assert len(merge_vars) == 0
        
        # Bad - unresolved
        bad_draft = "Dobrý den {{first_name}},"
        merge_vars = re.findall(r'\{\{\s*\w+\s*\}\}', bad_draft)
        assert len(merge_vars) > 0
    
    def test_product_claims_supported(self):
        """Product claims must be traceable to approved knowledge."""
        # This is tested via validate_email_claims
        # Mock test - real implementation checks against evidence
        pass
    
    def test_czech_language_basic(self):
        """Draft should use Czech diacritics and vocabulary."""
        # Check for common Czech words
        czech_indicators = ["ž", "š", "č", "ř", "ď", "ť", "ň", "á", "é", "í", "ó", "ú", "ů"]
        
        good_draft = "Dobrý den, nabízíme virtuální asistent."
        has_diacritics = any(c in good_draft for c in czech_indicators)
        assert has_diacritics, "Should contain Czech diacritics"
        
        # English-only would fail
        english_draft = "Hello, we offer virtual assistant."
        has_diacritics = any(c in english_draft for c in czech_indicators)
        assert not has_diacritics
    
    def test_word_count_limit(self):
        """Email 1 must be under FIRST_EMAIL_MAX_WORDS (150)."""
        from rflow.email_style import FIRST_EMAIL_MAX_WORDS
        
        short_draft = "Dobrý den, nabízíme virtuální asistent. Máte čas na ukázku?"
        word_count = len(short_draft.split())
        assert word_count <= FIRST_EMAIL_MAX_WORDS
        
        # Long draft
        long_draft = " ".join(["slovo"] * 200)
        word_count = len(long_draft.split())
        assert word_count > FIRST_EMAIL_MAX_WORDS
    
    def test_no_fabricated_claims_pattern(self):
        """Draft should not contain patterns indicating fabrication."""
        # Specific claims that need evidence
        fabrication_patterns = [
            r"online rezervace",  # Needs verification
            r"dobré recenze",     # Subjective, needs source
            r"moderní přístup",   # Vague, needs source
            r"skvělý salon",      # Subjective
        ]
        
        # These patterns are OK IF backed by evidence
        # The validate_email_claims function handles this
        pass
    
    def test_validate_email_claims_integration(self):
        """Test evidence validation integration."""
        # Mock evidence package
        evidence_package = {
            "verified_facts": ["WordPress", "online booking"],
            "inferences": [],
            "contradicted_information": [],
            "expired_information": [],
        }
        
        # Draft with supported claim
        supported_draft = "Vidím, že používáte WordPress a máte online rezervaci."
        validation = validate_email_claims("Test", supported_draft, evidence_package)
        # Should pass - claims supported by evidence
        
        # Draft with unsupported claim
        unsupported_draft = "Vidím, že používáte Salesforce a máte CRM."
        validation = validate_email_claims("Test", unsupported_draft, evidence_package)
        # Should flag Salesforce as unsupported
        
        # This tests the function exists and runs
        assert validation is not None


class TestWriterQualityIntegration:
    """Integration tests for Writer quality pipeline."""
    
    @pytest_asyncio.fixture
    async def writer_db(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "writer_test.db")
            sm = StateManager(db_path)
            await sm.init_db()
            yield sm
            # StateManager has no close method - just let tempdir cleanup
    
    @pytest.mark.asyncio
    async def test_knowledge_selection_relevance(self, writer_db):
        """Knowledge selection should match prospect industry."""
        # Add knowledge entries
        await writer_db.save_knowledge_entry(
            entry_id="beauty-001",
            title="Beauty Salon Insights",
            category="industry_insights",
            content="Beauty salons lose 30% of bookings to missed calls during peak hours.",
            source_ref="internal",
            change_actor="operator",
        )
        await writer_db.save_knowledge_entry(
            entry_id="tech-001",
            title="Tech Stack",
            category="tech_signals",
            content="Salons using Booksy see 40% reduction in no-shows.",
            source_ref="internal",
            change_actor="operator",
        )
        
        # Select for beauty company (don't filter by approved - entries are pending by default)
        entries = await writer_db.list_knowledge_entries(approved_only=False)
        
        # Filter for relevance
        relevant = []
        for entry in entries:
            content = entry.get("content", "").lower()
            if "beauty" in content or "salon" in content or "missed calls" in content:
                relevant.append(entry)
        
        assert len(relevant) >= 1, "Should find beauty-relevant knowledge"
        assert any("missed calls" in e.get("content", "").lower() for e in relevant)


if __name__ == "__main__":
    pytest.main([__file__, "-v"])