"""PostgreSQL integration tests for Phase 4.4.2 Phase 3.

These tests verify PostgreSQL schema parity with SQLite for:
- v42: Environment-aware unique constraints
- v43: ARES enrichment persistence
- Environment isolation across all tables
- Migration safety and repeatability
- Concurrent operations
"""

import pytest
import pytest_asyncio
import asyncio
import uuid
import os

from rflow.state import StateManager
from rflow.models.company import Company
from rflow.models.prospect import Prospect
from rflow.storage import register_backend
from rflow.postgres_backend import PostgresBackend


def _configured_test_dsn() -> str:
    if os.environ.get("RFLOW_ENABLE_POSTGRES_TESTS") != "1":
        return ""
    dsn = os.environ.get("RFLOW_TEST_POSTGRES_DSN", "").strip()
    if not dsn:
        raise RuntimeError(
            "RFLOW_ENABLE_POSTGRES_TESTS=1 requires RFLOW_TEST_POSTGRES_DSN"
        )
    from psycopg.conninfo import conninfo_to_dict

    options = conninfo_to_dict(dsn)
    host = options.get("host", "")
    database = options.get("dbname", "")
    if host not in ("", "localhost", "127.0.0.1", "::1"):
        raise RuntimeError("PostgreSQL integration tests require a local disposable database")
    if not (database.startswith("test_") or database.endswith("_test")):
        raise RuntimeError("PostgreSQL integration tests require a test-named database")
    return dsn


PG_DSN = _configured_test_dsn()
PG_LOCATOR = f"pgtest:{PG_DSN}" if PG_DSN else ""


def _pg_available() -> bool:
    if not PG_DSN:
        return False
    try:
        import psycopg
        conn = psycopg.connect(PG_DSN, connect_timeout=2)
        conn.close()
        return True
    except Exception:
        return False


class PostgresBackendForTests(PostgresBackend):
    """Test backend that skips full security contract check."""
    async def check_schema(self, name: str) -> None:
        pass


register_backend('pgtest', PostgresBackendForTests())


@pytest_asyncio.fixture
async def pg_state_managers():
    """Create StateManagers for production and demo environments."""
    prod_sm = StateManager(PG_LOCATOR, environment='production')
    await prod_sm.init_db()
    
    demo_sm = StateManager(PG_LOCATOR, environment='demo')
    await demo_sm.init_db()
    
    # Clean up any existing test data
    import psycopg
    conn = await psycopg.AsyncConnection.connect(PG_DSN, autocommit=True)
    async with conn.cursor() as cur:
        tables = [
            'ares_enrichments', 'prospects', 'company_contacts', 'contacts',
            'companies', 'outreach_email_checks', 'outreach_authorizations',
            'email_verification_history', 'campaigns', 'conversations',
            'autonomous_jobs', 'autonomous_audit', 'autonomous_schedule'
        ]
        for table in tables:
            try:
                await cur.execute(f'DELETE FROM rflow.{table} WHERE id LIKE %s', ('test-%',))
                await cur.execute(f'DELETE FROM rflow.{table} WHERE id LIKE %s', ('demo-%',))
                await cur.execute(f'DELETE FROM rflow.{table} WHERE id LIKE %s', ('prod-%',))
            except Exception:
                pass
    await conn.close()
    
    yield {"production": prod_sm, "demo": demo_sm}


@pytest.mark.skipif(not _pg_available(), reason="PostgreSQL not available")
class TestV42EnvironmentUniqueConstraints:
    """Tests for v42: Environment-aware unique constraints."""
    
    @pytest.mark.asyncio
    async def test_company_domain_unique_per_environment(self, pg_state_managers):
        """Same domain allowed in different environments."""
        prod_sm = pg_state_managers["production"]
        demo_sm = pg_state_managers["demo"]
        
        suffix = uuid.uuid4().hex[:8]
        domain = f'test-{suffix}.cz'
        
        prod_co = Company(id=f'prod-co-{suffix}', name='Production Co', domain=domain)
        await prod_sm.add_company(prod_co)
        
        demo_co = Company(id=f'demo-co-{suffix}', name='Demo Co', domain=domain)
        await demo_sm.add_company(demo_co)
        
        # Verify both exist
        import psycopg
        conn = await psycopg.AsyncConnection.connect(PG_DSN, autocommit=True)
        async with conn.cursor() as cur:
            await cur.execute('SELECT COUNT(*) FROM rflow.companies WHERE domain = %s', (domain,))
            count = (await cur.fetchone())[0]
            assert count == 2, f"Expected 2 companies, got {count}"
        await conn.close()
    
    @pytest.mark.asyncio
    async def test_company_domain_unique_within_environment(self, pg_state_managers):
        """Same domain in same environment returns existing record."""
        prod_sm = pg_state_managers["production"]
        
        suffix = uuid.uuid4().hex[:8]
        domain = f'test-{suffix}.cz'
        
        prod_co1 = Company(id=f'prod-co-{suffix}-1', name='Production Co 1', domain=domain)
        id1 = await prod_sm.add_company(prod_co1)
        
        prod_co2 = Company(id=f'prod-co-{suffix}-2', name='Production Co 2', domain=domain)
        id2 = await prod_sm.add_company(prod_co2)
        
        assert id2 == id1, "Should return existing company ID"
        
        import psycopg
        conn = await psycopg.AsyncConnection.connect(PG_DSN, autocommit=True)
        async with conn.cursor() as cur:
            await cur.execute('SELECT COUNT(*) FROM rflow.companies WHERE domain = %s AND environment = %s', (domain, 'production'))
            count = (await cur.fetchone())[0]
            assert count == 1, f"Expected 1 production company, got {count}"
        await conn.close()
    
    @pytest.mark.asyncio
    async def test_prospect_email_unique_per_environment(self, pg_state_managers):
        """Same email allowed in different environments."""
        prod_sm = pg_state_managers["production"]
        demo_sm = pg_state_managers["demo"]
        
        suffix = uuid.uuid4().hex[:8]
        domain = f'test-{suffix}.cz'
        email = f'john@{domain}'
        
        prod_co = Company(id=f'prod-co-{suffix}', name='Prod Co', domain=domain)
        await prod_sm.add_company(prod_co)
        
        demo_co = Company(id=f'demo-co-{suffix}', name='Demo Co', domain=domain)
        await demo_sm.add_company(demo_co)
        
        prod_pros = Prospect(id=f'prod-pros-{suffix}', company_id=prod_co.id, name='John', email=email)
        await prod_sm.add_prospect(prod_pros)
        
        demo_pros = Prospect(id=f'demo-pros-{suffix}', company_id=demo_co.id, name='John', email=email)
        await demo_sm.add_prospect(demo_pros)
        
        import psycopg
        conn = await psycopg.AsyncConnection.connect(PG_DSN, autocommit=True)
        async with conn.cursor() as cur:
            await cur.execute('SELECT COUNT(*) FROM rflow.prospects WHERE email = %s', (email,))
            count = (await cur.fetchone())[0]
            assert count == 2, f"Expected 2 prospects, got {count}"
        await conn.close()
    
    @pytest.mark.asyncio
    async def test_prospect_email_unique_within_environment(self, pg_state_managers):
        """Same email in same environment returns existing record."""
        prod_sm = pg_state_managers["production"]
        
        suffix = uuid.uuid4().hex[:8]
        domain = f'test-{suffix}.cz'
        email = f'john@{domain}'
        
        prod_co = Company(id=f'prod-co-{suffix}', name='Prod Co', domain=domain)
        await prod_sm.add_company(prod_co)
        
        prod_pros1 = Prospect(id=f'prod-pros-{suffix}-1', company_id=prod_co.id, name='John', email=email)
        id1 = await prod_sm.add_prospect(prod_pros1)
        
        prod_pros2 = Prospect(id=f'prod-pros-{suffix}-2', company_id=prod_co.id, name='Jane', email=email)
        id2 = await prod_sm.add_prospect(prod_pros2)
        
        assert id2 == id1, "Should return existing prospect ID"
        
        import psycopg
        conn = await psycopg.AsyncConnection.connect(PG_DSN, autocommit=True)
        async with conn.cursor() as cur:
            await cur.execute('SELECT COUNT(*) FROM rflow.prospects WHERE email = %s AND environment = %s', (email, 'production'))
            count = (await cur.fetchone())[0]
            assert count == 1, f"Expected 1 production prospect, got {count}"
        await conn.close()
    
    @pytest.mark.asyncio
    async def test_prospect_linkedin_unique_per_environment(self, pg_state_managers):
        """Same LinkedIn URL allowed in different environments."""
        prod_sm = pg_state_managers["production"]
        demo_sm = pg_state_managers["demo"]
        
        suffix = uuid.uuid4().hex[:8]
        linkedin = f'https://linkedin.com/in/test-{suffix}'
        
        prod_co = Company(id=f'prod-co-{suffix}', name='Prod Co', domain=f'prod-{suffix}.cz')
        await prod_sm.add_company(prod_co)
        
        demo_co = Company(id=f'demo-co-{suffix}', name='Demo Co', domain=f'demo-{suffix}.cz')
        await demo_sm.add_company(demo_co)
        
        prod_pros = Prospect(id=f'prod-pros-{suffix}', company_id=prod_co.id, name='Bob', email=f'bob@prod-{suffix}.cz', linkedin_url=linkedin)
        await prod_sm.add_prospect(prod_pros)
        
        demo_pros = Prospect(id=f'demo-pros-{suffix}', company_id=demo_co.id, name='Bob', email=f'bob@demo-{suffix}.cz', linkedin_url=linkedin)
        await demo_sm.add_prospect(demo_pros)
        
        import psycopg
        conn = await psycopg.AsyncConnection.connect(PG_DSN, autocommit=True)
        async with conn.cursor() as cur:
            await cur.execute('SELECT COUNT(*) FROM rflow.prospects WHERE linkedin_url = %s', (linkedin,))
            count = (await cur.fetchone())[0]
            assert count == 2, f"Expected 2 prospects, got {count}"
        await conn.close()
    
    @pytest.mark.asyncio
    async def test_prospect_linkedin_unique_within_environment(self, pg_state_managers):
        """Same LinkedIn URL in same environment returns existing record."""
        prod_sm = pg_state_managers["production"]
        
        suffix = uuid.uuid4().hex[:8]
        linkedin = f'https://linkedin.com/in/test-{suffix}'
        
        prod_co = Company(id=f'prod-co-{suffix}', name='Prod Co', domain=f'prod-{suffix}.cz')
        await prod_sm.add_company(prod_co)
        
        prod_pros1 = Prospect(id=f'prod-pros-{suffix}-1', company_id=prod_co.id, name='Bob', email=f'bob1@prod-{suffix}.cz', linkedin_url=linkedin)
        id1 = await prod_sm.add_prospect(prod_pros1)
        
        prod_pros2 = Prospect(id=f'prod-pros-{suffix}-2', company_id=prod_co.id, name='Alice', email=f'alice@prod-{suffix}.cz', linkedin_url=linkedin)
        id2 = await prod_sm.add_prospect(prod_pros2)
        
        assert id2 == id1, "Should return existing prospect ID"
        
        import psycopg
        conn = await psycopg.AsyncConnection.connect(PG_DSN, autocommit=True)
        async with conn.cursor() as cur:
            await cur.execute('SELECT COUNT(*) FROM rflow.prospects WHERE linkedin_url = %s AND environment = %s', (linkedin, 'production'))
            count = (await cur.fetchone())[0]
            assert count == 1, f"Expected 1 production prospect, got {count}"
        await conn.close()
    
    @pytest.mark.asyncio
    async def test_company_external_id_unique_per_environment(self, pg_state_managers):
        """Same external_id allowed in different environments."""
        prod_sm = pg_state_managers["production"]
        demo_sm = pg_state_managers["demo"]
        
        suffix = uuid.uuid4().hex[:8]
        ext_id = f'EXT-{suffix}'
        
        prod_co = Company(id=f'prod-co-{suffix}', name='Prod Co', domain=f'prod-{suffix}.cz', external_id=ext_id)
        await prod_sm.add_company(prod_co)
        
        demo_co = Company(id=f'demo-co-{suffix}', name='Demo Co', domain=f'demo-{suffix}.cz', external_id=ext_id)
        await demo_sm.add_company(demo_co)
        
        import psycopg
        conn = await psycopg.AsyncConnection.connect(PG_DSN, autocommit=True)
        async with conn.cursor() as cur:
            await cur.execute('SELECT COUNT(*) FROM rflow.companies WHERE external_id = %s', (ext_id,))
            count = (await cur.fetchone())[0]
            assert count == 2, f"Expected 2 companies, got {count}"
        await conn.close()


@pytest.mark.skipif(not _pg_available(), reason="PostgreSQL not available")
class TestV43AresEnrichmentPersistence:
    """Tests for v43: ARES enrichment persistence."""
    
    @pytest.mark.asyncio
    async def test_ares_basic_persistence(self, pg_state_managers):
        """Basic ARES enrichment storage and retrieval."""
        prod_sm = pg_state_managers["production"]
        
        suffix = uuid.uuid4().hex[:8]
        prod_co = Company(id=f'prod-co-{suffix}', name='Test Company', domain=f'test-{suffix}.cz')
        await prod_sm.add_company(prod_co)
        
        enrichment_data = {
            'id': f'ares-{suffix}',
            'company_id': prod_co.id,
            'source': 'ares',
            'source_url': 'https://ares.gov.cz/ekonomicke-subjekty/12345678',
            'source_ref': 'IČO: 12345678',
            'retrieved_at': '2026-11-29T12:00:00+00:00',
            'raw_data_json': {'ico': '12345678'},
            'legal_name': 'Test s.r.o.',
            'legal_form': '112',
            'registered_address': 'Test 1, 10000 Praha',
            'statutory_representatives_json': [],
            'registration_status': 'AKTIVNI',
            'error': None,
            'verified': 1,
        }
        result_id = await prod_sm.add_ares_enrichment(enrichment_data)
        assert result_id == f'ares-{suffix}'
        
        import psycopg
        conn = await psycopg.AsyncConnection.connect(PG_DSN, autocommit=True)
        async with conn.cursor() as cur:
            await cur.execute('SELECT id, company_id, legal_name, verified, environment FROM rflow.ares_enrichments WHERE id = %s', (f'ares-{suffix}',))
            row = await cur.fetchone()
            assert row is not None
            assert row[0] == f'ares-{suffix}'  # id
            assert row[1] == prod_co.id  # company_id
            assert row[2] == 'Test s.r.o.'  # legal_name
            assert row[3] == 1  # verified
            assert row[4] == 'production'  # environment
        await conn.close()
    
    @pytest.mark.asyncio
    async def test_ares_idempotency_update(self, pg_state_managers):
        """Repeated enrichment for same company/environment updates existing record."""
        prod_sm = pg_state_managers["production"]
        
        suffix = uuid.uuid4().hex[:8]
        prod_co = Company(id=f'prod-co-{suffix}', name='Test Company', domain=f'test-{suffix}.cz')
        await prod_sm.add_company(prod_co)
        
        enrichment_data1 = {
            'id': f'ares-{suffix}-1',
            'company_id': prod_co.id,
            'source': 'ares',
            'source_ref': 'IČO: 12345678',
            'retrieved_at': '2026-11-29T12:00:00+00:00',
            'raw_data_json': {},
            'legal_name': 'Original s.r.o.',
            'verified': 1,
        }
        await prod_sm.add_ares_enrichment(enrichment_data1)
        
        # Second enrichment with different ID but same company
        enrichment_data2 = {
            'id': f'ares-{suffix}-2',
            'company_id': prod_co.id,
            'source': 'ares',
            'source_ref': 'IČO: 12345678',
            'retrieved_at': '2026-11-30T12:00:00+00:00',
            'raw_data_json': {},
            'legal_name': 'Updated s.r.o.',
            'verified': 1,
        }
        await prod_sm.add_ares_enrichment(enrichment_data2)
        
        import psycopg
        conn = await psycopg.AsyncConnection.connect(PG_DSN, autocommit=True)
        async with conn.cursor() as cur:
            await cur.execute('SELECT COUNT(*) FROM rflow.ares_enrichments WHERE company_id = %s AND environment = %s', (prod_co.id, 'production'))
            count = (await cur.fetchone())[0]
            assert count == 1, f"Expected 1 record, got {count}"
            
            await cur.execute('SELECT legal_name FROM rflow.ares_enrichments WHERE company_id = %s AND environment = %s', (prod_co.id, 'production'))
            row = await cur.fetchone()
            assert row[0] == 'Updated s.r.o.', f"Expected updated name, got {row[0]}"
        await conn.close()
    
    @pytest.mark.asyncio
    async def test_ares_rejects_invalid_company(self, pg_state_managers):
        """Enrichment for non-existent company in environment is rejected."""
        prod_sm = pg_state_managers["production"]
        
        enrichment_data = {
            'id': f'ares-invalid-{uuid.uuid4().hex[:8]}',
            'company_id': 'non-existent-company',
            'source': 'ares',
            'source_ref': 'IČO: 00000000',
            'retrieved_at': '2026-11-29T12:00:00+00:00',
            'raw_data_json': {},
            'legal_name': 'Test s.r.o.',
            'verified': 1,
        }
        
        with pytest.raises(ValueError, match="not found in environment"):
            await prod_sm.add_ares_enrichment(enrichment_data)
    
    @pytest.mark.asyncio
    async def test_ares_stores_error_state(self, pg_state_managers):
        """Failed enrichments are stored with error field."""
        prod_sm = pg_state_managers["production"]
        
        suffix = uuid.uuid4().hex[:8]
        prod_co = Company(id=f'prod-co-{suffix}', name='Test Company', domain=f'test-{suffix}.cz')
        await prod_sm.add_company(prod_co)
        
        enrichment_data = {
            'id': f'ares-error-{suffix}',
            'company_id': prod_co.id,
            'source': 'ares',
            'source_ref': 'IČO: 00000000',
            'retrieved_at': '2026-11-29T12:00:00+00:00',
            'raw_data_json': {},
            'legal_name': None,
            'error': 'not_found',
            'verified': 0,
        }
        result_id = await prod_sm.add_ares_enrichment(enrichment_data)
        assert result_id == f'ares-error-{suffix}'
        
        import psycopg
        conn = await psycopg.AsyncConnection.connect(PG_DSN, autocommit=True)
        async with conn.cursor() as cur:
            await cur.execute('SELECT error, verified, legal_name FROM rflow.ares_enrichments WHERE id = %s', (f'ares-error-{suffix}',))
            row = await cur.fetchone()
            assert row[0] == 'not_found'
            assert row[1] == 0
            assert row[2] is None
        await conn.close()
    
    @pytest.mark.asyncio
    async def test_ares_environment_isolation(self, pg_state_managers):
        """ARES enrichments are isolated between environments."""
        prod_sm = pg_state_managers["production"]
        demo_sm = pg_state_managers["demo"]
        
        suffix = uuid.uuid4().hex[:8]
        prod_co = Company(id=f'prod-co-{suffix}', name='Prod Co', domain=f'prod-{suffix}.cz')
        await prod_sm.add_company(prod_co)
        
        demo_co = Company(id=f'demo-co-{suffix}', name='Demo Co', domain=f'demo-{suffix}.cz')
        await demo_sm.add_company(demo_co)
        
        ico = f'IČO: {suffix[:8]}'
        
        prod_enrichment = {
            'id': f'ares-prod-{suffix}',
            'company_id': prod_co.id,
            'source': 'ares',
            'source_ref': ico,
            'retrieved_at': '2026-11-29T12:00:00+00:00',
            'raw_data_json': {},
            'legal_name': 'Production s.r.o.',
            'verified': 1,
        }
        await prod_sm.add_ares_enrichment(prod_enrichment)
        
        demo_enrichment = {
            'id': f'ares-demo-{suffix}',
            'company_id': demo_co.id,
            'source': 'ares',
            'source_ref': ico,
            'retrieved_at': '2026-11-29T12:00:00+00:00',
            'raw_data_json': {},
            'legal_name': 'Demo s.r.o.',
            'verified': 1,
        }
        await demo_sm.add_ares_enrichment(demo_enrichment)
        
        import psycopg
        conn = await psycopg.AsyncConnection.connect(PG_DSN, autocommit=True)
        async with conn.cursor() as cur:
            await cur.execute('SELECT COUNT(*) FROM rflow.ares_enrichments WHERE source_ref = %s', (ico,))
            count = (await cur.fetchone())[0]
            assert count == 2, f"Expected 2 enrichments, got {count}"
            
            await cur.execute('SELECT legal_name, environment FROM rflow.ares_enrichments WHERE source_ref = %s ORDER BY environment', (ico,))
            rows = await cur.fetchall()
            assert len(rows) == 2
            assert rows[0][0] == 'Demo s.r.o.' and rows[0][1] == 'demo'
            assert rows[1][0] == 'Production s.r.o.' and rows[1][1] == 'production'
        await conn.close()


@pytest.mark.skipif(not _pg_available(), reason="PostgreSQL not available")
class TestDecisionMakerAndObservationParity:
    """Tests for decision-maker and observation environment parity."""
    
    @pytest.mark.asyncio
    async def test_decision_maker_environment_isolation(self, pg_state_managers):
        """Decision makers are isolated by company environment."""
        prod_sm = pg_state_managers["production"]
        demo_sm = pg_state_managers["demo"]
        
        suffix = uuid.uuid4().hex[:8]
        prod_co = Company(id=f'prod-co-{suffix}', name='Prod Co', domain=f'prod-{suffix}.cz')
        await prod_sm.add_company(prod_co)
        
        demo_co = Company(id=f'demo-co-{suffix}', name='Demo Co', domain=f'demo-{suffix}.cz')
        await demo_sm.add_company(demo_co)
        
        # Add decision maker in production using the model
        from rflow.models.decision_maker import DecisionMaker, DecisionMakerRole, VerificationState, EvidenceSource, DecisionMakerEvidence
        from datetime import datetime, timezone
        
        prod_dm = DecisionMaker(
            id=f'dm-prod-{suffix}',
            company_id=prod_co.id,
            full_name='Jan Novak',
            role=DecisionMakerRole.OWNER,
            verification_state=VerificationState.VERIFIED,
            is_decision_maker=True,
            is_primary=True,
            confidence=0.9,
            evidence=[
                DecisionMakerEvidence(
                    source_type=EvidenceSource.WEBSITE,
                    source_url='https://example.com',
                    source_excerpt='Founder info',
                    retrieved_at=datetime.now(timezone.utc),
                    confidence=0.9,
                )
            ],
        )
        await prod_sm.add_decision_maker(prod_dm)
        
        # Add decision maker in demo
        demo_dm = DecisionMaker(
            id=f'dm-demo-{suffix}',
            company_id=demo_co.id,
            full_name='Jan Novak',
            role=DecisionMakerRole.OWNER,
            verification_state=VerificationState.VERIFIED,
            is_decision_maker=True,
            is_primary=True,
            confidence=0.9,
            evidence=[
                DecisionMakerEvidence(
                    source_type=EvidenceSource.WEBSITE,
                    source_url='https://example.com',
                    source_excerpt='Founder info',
                    retrieved_at=datetime.now(timezone.utc),
                    confidence=0.9,
                )
            ],
        )
        await demo_sm.add_decision_maker(demo_dm)
        
        # Verify isolation
        import psycopg
        conn = await psycopg.AsyncConnection.connect(PG_DSN, autocommit=True)
        async with conn.cursor() as cur:
            await cur.execute('SELECT COUNT(*) FROM rflow.contacts WHERE company_id = %s AND is_decision_maker = 1', (prod_co.id,))
            prod_count = (await cur.fetchone())[0]
            await cur.execute('SELECT COUNT(*) FROM rflow.contacts WHERE company_id = %s AND is_decision_maker = 1', (demo_co.id,))
            demo_count = (await cur.fetchone())[0]
            assert prod_count == 1
            assert demo_count == 1
        await conn.close()
    
    @pytest.mark.asyncio
    async def test_observation_environment_isolation(self, pg_state_managers):
        """Observations are isolated by company environment."""
        prod_sm = pg_state_managers["production"]
        demo_sm = pg_state_managers["demo"]
        
        suffix = uuid.uuid4().hex[:8]
        prod_co = Company(id=f'prod-co-{suffix}', name='Prod Co', domain=f'prod-{suffix}.cz')
        await prod_sm.add_company(prod_co)
        
        demo_co = Company(id=f'demo-co-{suffix}', name='Demo Co', domain=f'demo-{suffix}.cz')
        await demo_sm.add_company(demo_co)
        
        # First, register a signal code (required by trigger)
        import psycopg
        conn = await psycopg.AsyncConnection.connect(PG_DSN, autocommit=True)
        async with conn.cursor() as cur:
            await cur.execute('''
                INSERT INTO rflow.signal_codes (code, label, description, category, value_type, collector, cost_note, confidence_floor, status)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT(code) DO NOTHING
            ''', ('company_website', 'Company Website', 'Company has a website', 'presence', 'boolean', 'profile', '', 0.5, 'confirmed'))
        await conn.close()
        
        # Add observations using keyword arguments
        await prod_sm.add_observation(
            signal_code='company_website',
            company_id=prod_co.id,
            collector='profile',
            confidence=0.9,
            value_text='https://prod.cz',
        )
        
        await demo_sm.add_observation(
            signal_code='company_website',
            company_id=demo_co.id,
            collector='profile',
            confidence=0.9,
            value_text='https://demo.cz',
        )
        
        conn = await psycopg.AsyncConnection.connect(PG_DSN, autocommit=True)
        async with conn.cursor() as cur:
            await cur.execute('SELECT COUNT(*) FROM rflow.observations WHERE company_id = %s', (prod_co.id,))
            prod_count = (await cur.fetchone())[0]
            await cur.execute('SELECT COUNT(*) FROM rflow.observations WHERE company_id = %s', (demo_co.id,))
            demo_count = (await cur.fetchone())[0]
            assert prod_count == 1
            assert demo_count == 1
        await conn.close()


@pytest.mark.skipif(not _pg_available(), reason="PostgreSQL not available")
class TestMigrationSafety:
    """Tests for migration safety and repeatability."""
    
    @pytest.mark.asyncio
    async def test_fresh_database_migrations(self, pg_state_managers):
        """Fresh database migrations reach version 43."""
        prod_sm = pg_state_managers["production"]
        
        import psycopg
        conn = await psycopg.AsyncConnection.connect(PG_DSN, autocommit=True)
        async with conn.cursor() as cur:
            await cur.execute('SELECT version FROM rflow.schema_status WHERE singleton')
            row = await cur.fetchone()
            assert row[0] == 43, f"Expected version 43, got {row[0]}"
            
            # Check all required tables exist
            await cur.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = 'rflow'")
            tables = {r[0] for r in await cur.fetchall()}
            required = {'companies', 'prospects', 'contacts', 'ares_enrichments', 'autonomous_jobs', 'autonomous_audit', 'autonomous_schedule'}
            for table in required:
                assert table in tables, f"Missing table: {table}"
            
            # Check environment-aware unique indexes
            await cur.execute("SELECT indexname FROM pg_indexes WHERE schemaname = 'rflow' AND indexname LIKE 'uq_%_env'")
            indexes = {r[0] for r in await cur.fetchall()}
            required_indexes = {'uq_companies_domain_env', 'uq_prospects_email_env', 'uq_prospects_linkedin_env', 'uq_companies_external_env', 'uq_ares_company_env'}
            for idx in required_indexes:
                assert idx in indexes, f"Missing index: {idx}"
        await conn.close()
    
    @pytest.mark.asyncio
    async def test_migration_repeatability(self, pg_state_managers):
        """Running migrations again is safe (idempotent)."""
        # The init_db already runs migrations; calling again should not fail
        prod_sm = pg_state_managers["production"]
        await prod_sm.init_db()  # Should not raise
        
        import psycopg
        conn = await psycopg.AsyncConnection.connect(PG_DSN, autocommit=True)
        async with conn.cursor() as cur:
            await cur.execute('SELECT version FROM rflow.schema_status WHERE singleton')
            row = await cur.fetchone()
            assert row[0] == 43
        await conn.close()


@pytest.mark.skipif(not _pg_available(), reason="PostgreSQL not available")
class TestConcurrency:
    """Tests for concurrent operations on PostgreSQL."""
    
    @pytest.mark.asyncio
    async def test_concurrent_ares_upsert(self, pg_state_managers):
        """Concurrent ARES enrichment UPSERTs don't create duplicates."""
        prod_sm = pg_state_managers["production"]
        
        suffix = uuid.uuid4().hex[:8]
        prod_co = Company(id=f'prod-co-{suffix}', name='Test Company', domain=f'test-{suffix}.cz')
        await prod_sm.add_company(prod_co)
        
        async def add_enrichment(enrichment_id):
            data = {
                'id': enrichment_id,
                'company_id': prod_co.id,
                'source': 'ares',
                'source_ref': f'IČO: {suffix[:8]}',
                'retrieved_at': '2026-11-29T12:00:00+00:00',
                'raw_data_json': {},
                'legal_name': f'Company {enrichment_id}',
                'verified': 1,
            }
            return await prod_sm.add_ares_enrichment(data)
        
        # Run 5 concurrent enrichments
        tasks = [add_enrichment(f'ares-concurrent-{suffix}-{i}') for i in range(5)]
        results = await asyncio.gather(*tasks)
        
        import psycopg
        conn = await psycopg.AsyncConnection.connect(PG_DSN, autocommit=True)
        async with conn.cursor() as cur:
            await cur.execute('SELECT COUNT(*) FROM rflow.ares_enrichments WHERE company_id = %s AND environment = %s', (prod_co.id, 'production'))
            count = (await cur.fetchone())[0]
            assert count == 1, f"Expected 1 record after concurrent UPSERTs, got {count}"
        await conn.close()
    
    @pytest.mark.asyncio
    async def test_concurrent_company_insert(self, pg_state_managers):
        """Concurrent company inserts with same domain return same ID."""
        prod_sm = pg_state_managers["production"]
        
        suffix = uuid.uuid4().hex[:8]
        domain = f'concurrent-{suffix}.cz'
        
        async def add_company(company_id):
            co = Company(id=company_id, name=f'Company {company_id}', domain=domain)
            return await prod_sm.add_company(co)
        
        tasks = [add_company(f'prod-co-{suffix}-{i}') for i in range(5)]
        results = await asyncio.gather(*tasks)
        
        # All should return the same ID (first one created)
        assert len(set(results)) == 1, f"All should return same ID, got {results}"
        
        import psycopg
        conn = await psycopg.AsyncConnection.connect(PG_DSN, autocommit=True)
        async with conn.cursor() as cur:
            await cur.execute('SELECT COUNT(*) FROM rflow.companies WHERE domain = %s AND environment = %s', (domain, 'production'))
            count = (await cur.fetchone())[0]
            assert count == 1, f"Expected 1 company, got {count}"
        await conn.close()
    
    @pytest.mark.asyncio
    async def test_cross_environment_concurrency(self, pg_state_managers):
        """Concurrent operations in different environments don't interfere."""
        prod_sm = pg_state_managers["production"]
        demo_sm = pg_state_managers["demo"]
        
        suffix = uuid.uuid4().hex[:8]
        domain = f'cross-{suffix}.cz'
        
        async def add_prod():
            co = Company(id=f'prod-co-{suffix}', name='Prod', domain=domain)
            await prod_sm.add_company(co)
            pros = Prospect(id=f'prod-pros-{suffix}', company_id=co.id, name='John', email=f'john@{domain}')
            return await prod_sm.add_prospect(pros)
        
        async def add_demo():
            co = Company(id=f'demo-co-{suffix}', name='Demo', domain=domain)
            await demo_sm.add_company(co)
            pros = Prospect(id=f'demo-pros-{suffix}', company_id=co.id, name='John', email=f'john@{domain}')
            return await demo_sm.add_prospect(pros)
        
        await asyncio.gather(add_prod(), add_demo())
        
        import psycopg
        conn = await psycopg.AsyncConnection.connect(PG_DSN, autocommit=True)
        async with conn.cursor() as cur:
            await cur.execute('SELECT COUNT(*) FROM rflow.companies WHERE domain = %s', (domain,))
            count = (await cur.fetchone())[0]
            assert count == 2, f"Expected 2 companies, got {count}"
            
            await cur.execute('SELECT COUNT(*) FROM rflow.prospects WHERE email LIKE %s', (f'john@{domain}',))
            count = (await cur.fetchone())[0]
            assert count == 2, f"Expected 2 prospects, got {count}"
        await conn.close()


@pytest.mark.skipif(not _pg_available(), reason="PostgreSQL not available")
class TestTransactionRollback:
    """Tests for transaction rollback behavior."""
    
    @pytest.mark.asyncio
    async def test_ares_company_fk_rollback(self, pg_state_managers):
        """Failed ARES enrichment due to FK violation rolls back cleanly."""
        prod_sm = pg_state_managers["production"]
        
        # Try to add enrichment for non-existent company
        enrichment_data = {
            'id': f'ares-fk-{uuid.uuid4().hex[:8]}',
            'company_id': 'non-existent-company-id',
            'source': 'ares',
            'source_ref': 'IČO: 12345678',
            'retrieved_at': '2026-11-29T12:00:00+00:00',
            'raw_data_json': {},
            'verified': 1,
        }
        
        with pytest.raises(ValueError, match="not found in environment"):
            await prod_sm.add_ares_enrichment(enrichment_data)
        
        # Verify no partial data was inserted
        import psycopg
        conn = await psycopg.AsyncConnection.connect(PG_DSN, autocommit=True)
        async with conn.cursor() as cur:
            await cur.execute('SELECT COUNT(*) FROM rflow.ares_enrichments WHERE id LIKE %s', ('ares-fk-%',))
            count = (await cur.fetchone())[0]
            assert count == 0, f"Expected 0 records after FK violation, got {count}"
        await conn.close()


if __name__ == "__main__":
    pytest.main([__file__, "-v"])