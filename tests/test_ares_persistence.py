"""Tests for ARES enrichment persistence and environment isolation."""

import pytest
import pytest_asyncio
import asyncio
import tempfile
import os
import sys
sys.path.insert(0, "/opt/rflow/apps/rflow")

from rflow.state import StateManager
from rflow.models.company import Company
from rflow.ares import fetch_ares, enrich_company_ares, ARESResult
from unittest.mock import AsyncMock, patch


@pytest_asyncio.fixture
async def isolation_db():
    """Create a test database with demo and production data."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "isolation_test.db")
        
        # Create production StateManager
        prod_sm = StateManager(db_path, environment="test", test_root=tmpdir)
        await prod_sm.init_db()
        
        # Create demo StateManager (same DB, different environment)
        demo_sm = StateManager(db_path, environment="demo")
        await demo_sm.init_db()
        
        yield {"production": prod_sm, "demo": demo_sm}


class TestAresPersistence:
    """Tests for ARES enrichment persistence."""

    @pytest.mark.asyncio
    async def test_add_ares_enrichment_basic(self, isolation_db):
        """Test basic ARES enrichment storage."""
        prod_sm = isolation_db["production"]
        
        # Add company
        company = Company(id="test-co-001", name="Test Company", domain="test.cz")
        await prod_sm.add_company(company)
        
        # Store enrichment
        enrichment_data = {
            "id": "ares-001",
            "company_id": "test-co-001",
            "source": "ares",
            "source_url": "https://ares.gov.cz/ekonomicke-subjekty/12345678",
            "source_ref": "IČO: 12345678",
            "retrieved_at": "2026-11-29T12:00:00+00:00",
            "raw_data_json": {"ico": "12345678"},
            "legal_name": "Test s.r.o.",
            "legal_form": "112",
            "registered_address": "Test 1, 10000 Praha",
            "statutory_representatives_json": [],
            "registration_status": "AKTIVNI",
            "error": None,
            "verified": 1,
        }
        result_id = await prod_sm.add_ares_enrichment(enrichment_data)
        assert result_id == "ares-001"
        
        # Verify stored
        import aiosqlite
        async with aiosqlite.connect(prod_sm.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute("SELECT * FROM ares_enrichments WHERE id = ?", ("ares-001",)) as cursor:
                row = await cursor.fetchone()
                assert row is not None
                assert row["company_id"] == "test-co-001"
                assert row["legal_name"] == "Test s.r.o."
                assert row["verified"] == 1
                assert row["environment"] == "test"

    @pytest.mark.asyncio
    async def test_add_ares_enrichment_idempotency(self, isolation_db):
        """Test that duplicate enrichment for same company updates existing record."""
        prod_sm = isolation_db["production"]
        
        company = Company(id="test-co-001", name="Test Company", domain="test.cz")
        await prod_sm.add_company(company)
        
        # First enrichment
        enrichment_data1 = {
            "id": "ares-001",
            "company_id": "test-co-001",
            "source": "ares",
            "source_url": "https://ares.gov.cz/ekonomicke-subjekty/12345678",
            "source_ref": "IČO: 12345678",
            "retrieved_at": "2026-11-29T12:00:00+00:00",
            "raw_data_json": {"ico": "12345678"},
            "legal_name": "Original s.r.o.",
            "legal_form": "112",
            "registered_address": "Original 1, 10000 Praha",
            "statutory_representatives_json": [],
            "registration_status": "AKTIVNI",
            "error": None,
            "verified": 1,
        }
        await prod_sm.add_ares_enrichment(enrichment_data1)
        
        # Second enrichment with different data (simulating re-enrichment)
        enrichment_data2 = {
            "id": "ares-002",  # Different ID but same company
            "company_id": "test-co-001",
            "source": "ares",
            "source_url": "https://ares.gov.cz/ekonomicke-subjekty/12345678",
            "source_ref": "IČO: 12345678",
            "retrieved_at": "2026-11-30T12:00:00+00:00",
            "raw_data_json": {"ico": "12345678"},
            "legal_name": "Updated s.r.o.",
            "legal_form": "112",
            "registered_address": "Updated 1, 10000 Praha",
            "statutory_representatives_json": [],
            "registration_status": "AKTIVNI",
            "error": None,
            "verified": 1,
        }
        await prod_sm.add_ares_enrichment(enrichment_data2)
        
        # Should have only one record, with updated data
        import aiosqlite
        async with aiosqlite.connect(prod_sm.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute("SELECT * FROM ares_enrichments WHERE company_id = ?", ("test-co-001",)) as cursor:
                rows = await cursor.fetchall()
                assert len(rows) == 1
                assert rows[0]["legal_name"] == "Updated s.r.o."
                assert rows[0]["registered_address"] == "Updated 1, 10000 Praha"
                assert rows[0]["id"] == "ares-001"  # Original ID preserved

    @pytest.mark.asyncio
    async def test_add_ares_enrichment_rejects_invalid_company(self, isolation_db):
        """Test that enrichment for non-existent company is rejected."""
        prod_sm = isolation_db["production"]
        
        enrichment_data = {
            "id": "ares-001",
            "company_id": "non-existent-company",
            "source": "ares",
            "source_url": "https://ares.gov.cz/ekonomicke-subjekty/12345678",
            "source_ref": "IČO: 12345678",
            "retrieved_at": "2026-11-29T12:00:00+00:00",
            "raw_data_json": {},
            "legal_name": "Test s.r.o.",
            "verified": 1,
        }
        
        with pytest.raises(ValueError, match="not found in environment"):
            await prod_sm.add_ares_enrichment(enrichment_data)

    @pytest.mark.asyncio
    async def test_add_ares_enrichment_stores_error(self, isolation_db):
        """Test that failed enrichments are stored with error."""
        prod_sm = isolation_db["production"]
        
        company = Company(id="test-co-001", name="Test Company", domain="test.cz")
        await prod_sm.add_company(company)
        
        enrichment_data = {
            "id": "ares-001",
            "company_id": "test-co-001",
            "source": "ares",
            "source_url": "https://ares.gov.cz/ekonomicke-subjekty/00000000",
            "source_ref": "IČO: 00000000",
            "retrieved_at": "2026-11-29T12:00:00+00:00",
            "raw_data_json": {},
            "legal_name": None,
            "error": "not_found",
            "verified": 0,
        }
        result_id = await prod_sm.add_ares_enrichment(enrichment_data)
        assert result_id == "ares-001"
        
        import aiosqlite
        async with aiosqlite.connect(prod_sm.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute("SELECT * FROM ares_enrichments WHERE id = ?", ("ares-001",)) as cursor:
                row = await cursor.fetchone()
                assert row is not None
                assert row["error"] == "not_found"
                assert row["verified"] == 0
                assert row["legal_name"] is None


class TestAresEnvironmentIsolation:
    """Tests for ARES enrichment environment isolation."""

    @pytest.mark.asyncio
    async def test_ares_isolation_demo_vs_production(self, isolation_db):
        """Test that ARES enrichments are isolated between environments."""
        prod_sm = isolation_db["production"]
        demo_sm = isolation_db["demo"]
        
        # Add companies in both environments
        prod_company = Company(id="prod-co-001", name="Production Company", domain="prod.cz")
        await prod_sm.add_company(prod_company)
        
        demo_company = Company(id="demo-co-001", name="Demo Company", domain="demo.cz")
        await demo_sm.add_company(demo_company)
        
        # Store enrichment in production
        prod_enrichment = {
            "id": "ares-prod-001",
            "company_id": "prod-co-001",
            "source": "ares",
            "source_url": "https://ares.gov.cz/ekonomicke-subjekty/12345678",
            "source_ref": "IČO: 12345678",
            "retrieved_at": "2026-11-29T12:00:00+00:00",
            "raw_data_json": {},
            "legal_name": "Production s.r.o.",
            "verified": 1,
        }
        await prod_sm.add_ares_enrichment(prod_enrichment)
        
        # Store enrichment in demo
        demo_enrichment = {
            "id": "ares-demo-001",
            "company_id": "demo-co-001",
            "source": "ares",
            "source_url": "https://ares.gov.cz/ekonomicke-subjekty/87654321",
            "source_ref": "IČO: 87654321",
            "retrieved_at": "2026-11-29T12:00:00+00:00",
            "raw_data_json": {},
            "legal_name": "Demo s.r.o.",
            "verified": 1,
        }
        await demo_sm.add_ares_enrichment(demo_enrichment)
        
        # Note: Environment isolation is enforced at the StateManager method level
        # (queries add `AND environment = ?`). Direct SQL queries see all rows.
        # We verify isolation by using StateManager methods or by checking the
        # environment column is correctly set on insert.
        
        # Verify production enrichment has correct environment
        import aiosqlite
        async with aiosqlite.connect(prod_sm.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute("SELECT * FROM ares_enrichments WHERE company_id = ?", ("prod-co-001",)) as cursor:
                prod_rows = await cursor.fetchall()
                assert len(prod_rows) == 1
                assert prod_rows[0]["legal_name"] == "Production s.r.o."
                assert prod_rows[0]["environment"] == "test"
            
            async with db.execute("SELECT * FROM ares_enrichments WHERE company_id = ?", ("demo-co-001",)) as cursor:
                demo_rows = await cursor.fetchall()
                assert len(demo_rows) == 1
                assert demo_rows[0]["legal_name"] == "Demo s.r.o."
                assert demo_rows[0]["environment"] == "demo"

    @pytest.mark.asyncio
    async def test_same_ico_different_environments(self, isolation_db):
        """Test that same IČO can exist in different environments."""
        prod_sm = isolation_db["production"]
        demo_sm = isolation_db["demo"]
        
        prod_company = Company(id="prod-co-001", name="Production Company", domain="prod.cz")
        await prod_sm.add_company(prod_company)
        
        demo_company = Company(id="demo-co-001", name="Demo Company", domain="demo.cz")
        await demo_sm.add_company(demo_company)
        
        # Same IČO in both environments
        ico = "12345678"
        prod_enrichment = {
            "id": "ares-prod-001",
            "company_id": "prod-co-001",
            "source": "ares",
            "source_ref": f"IČO: {ico}",
            "retrieved_at": "2026-11-29T12:00:00+00:00",
            "raw_data_json": {},
            "legal_name": "Production s.r.o.",
            "verified": 1,
        }
        await prod_sm.add_ares_enrichment(prod_enrichment)
        
        demo_enrichment = {
            "id": "ares-demo-001",
            "company_id": "demo-co-001",
            "source": "ares",
            "source_ref": f"IČO: {ico}",
            "retrieved_at": "2026-11-29T12:00:00+00:00",
            "raw_data_json": {},
            "legal_name": "Demo s.r.o.",
            "verified": 1,
        }
        await demo_sm.add_ares_enrichment(demo_enrichment)
        
        # Both should exist independently
        import aiosqlite
        async with aiosqlite.connect(prod_sm.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute("SELECT COUNT(*) FROM ares_enrichments WHERE source_ref = ? AND environment = ?", (f"IČO: {ico}", "test")) as cursor:
                count = (await cursor.fetchone())[0]
                assert count == 1
            
            async with db.execute("SELECT COUNT(*) FROM ares_enrichments WHERE source_ref = ? AND environment = ?", (f"IČO: {ico}", "demo")) as cursor:
                count = (await cursor.fetchone())[0]
                assert count == 1


class TestAresIntegration:
    """Tests for ARES integration with mocked HTTP."""

    @pytest.mark.asyncio
    async def test_enrich_company_ares_integration(self, isolation_db):
        """Test the full enrich_company_ares flow with mocked HTTP."""
        prod_sm = isolation_db["production"]
        
        company = Company(id="test-co-001", name="Test Company", domain="test.cz")
        await prod_sm.add_company(company)
        
        mock_data = {
            "ico": "12345678",
            "obchodniJmeno": "Test s.r.o.",
            "sidlo": {"textovaAdresa": "Test 1, 10000 Praha"},
            "pravniForma": "112",
        }
        
        mock_resp = AsyncMock()
        mock_resp.status_code = 200
        mock_resp.json = lambda: mock_data
        
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_resp)
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=None)
        
        with patch("httpx.AsyncClient", return_value=mock_client):
            result = await enrich_company_ares(prod_sm, "test-co-001", "12345678")
            
            assert result["verified"] == 1
            assert result["legal_name"] == "Test s.r.o."
            assert result["registered_address"] == "Test 1, 10000 Praha"
            assert result["company_id"] == "test-co-001"
            assert "storage_error" not in result
        
        # Verify it was persisted
        import aiosqlite
        async with aiosqlite.connect(prod_sm.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute("SELECT * FROM ares_enrichments WHERE company_id = ?", ("test-co-001",)) as cursor:
                row = await cursor.fetchone()
                assert row is not None
                assert row["legal_name"] == "Test s.r.o."

    @pytest.mark.asyncio
    async def test_enrich_company_ares_not_found(self, isolation_db):
        """Test enrich_company_ares with not found IČO."""
        prod_sm = isolation_db["production"]
        
        company = Company(id="test-co-001", name="Test Company", domain="test.cz")
        await prod_sm.add_company(company)
        
        mock_resp = AsyncMock()
        mock_resp.status_code = 404
        
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_resp)
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=None)
        
        with patch("httpx.AsyncClient", return_value=mock_client):
            result = await enrich_company_ares(prod_sm, "test-co-001", "00000000")
            
            assert result["verified"] == 0
            assert result["error"] == "not_found"
            assert result["legal_name"] is None
        
        # Verify error was persisted
        import aiosqlite
        async with aiosqlite.connect(prod_sm.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute("SELECT * FROM ares_enrichments WHERE company_id = ?", ("test-co-001",)) as cursor:
                row = await cursor.fetchone()
                assert row is not None
                assert row["error"] == "not_found"
                assert row["verified"] == 0


if __name__ == "__main__":
    pytest.main([__file__, "-v"])