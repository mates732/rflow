"""Tests for ARES integration."""

import pytest
from unittest.mock import AsyncMock, patch
from rflow.ares import (
    fetch_ares,
    _parse_ares_response,
    _validate_ico,
    ARESResult,
)


class TestValidateICO:
    """Tests for IČO validation."""

    def test_valid_ico(self):
        assert _validate_ico("22408240") is True
        assert _validate_ico("06753621") is True
        assert _validate_ico("12345678") is True

    def test_invalid_ico(self):
        assert _validate_ico("") is False
        assert _validate_ico("1234567") is False  # 7 digits
        assert _validate_ico("123456789") is False  # 9 digits
        assert _validate_ico("abcdefgh") is False
        assert _validate_ico("1234567a") is False


class TestParseARESResponse:
    """Tests for ARES response parsing."""

    def test_parse_beauty_central(self):
        """Parse the known Fictional Company 154 response."""
        data = {
            "ico": "22408240",
            "obchodniJmeno": "Diamond Fictional Company 154 s.r.o.",
            "sidlo": {
                "textovaAdresa": "Kaprova 42/14, Staré Město, 11000 Praha 1",
                "ulice": "Kaprova",
                "cisloDomovni": 42,
                "cisloOrientacni": 14,
                "nazevObce": "Praha",
                "psc": 11000,
            },
            "pravniForma": "112",
            "seznamRegistraci": {
                "stavZdrojeRos": "AKTIVNI",
                "stavZdrojeVr": "AKTIVNI",
            }
        }
        result = _parse_ares_response(data, "22408240")
        
        assert result.ico == "22408240"
        assert result.legal_name == "Diamond Fictional Company 154 s.r.o."
        assert result.legal_form == "112"
        assert result.registered_address == "Kaprova 42/14, Staré Město, 11000 Praha 1"
        assert "stavZdrojeRos: AKTIVNI" in result.registration_status
        assert "stavZdrojeVr: AKTIVNI" in result.registration_status
        assert result.statutory_representatives == []
        assert result.error is None

    def test_parse_pepes_barbershop(self):
        """Parse the known Fictional Company 122 response."""
        data = {
            "ico": "06753621",
            "obchodniJmeno": "Pepes & Co. s.r.o.",
            "sidlo": {
                "textovaAdresa": "Na Maninách 796/9, Holešovice, 17000 Praha 7",
            },
            "pravniForma": "112",
            "seznamRegistraci": {
                "stavZdrojeRos": "AKTIVNI",
            }
        }
        result = _parse_ares_response(data, "06753621")
        
        assert result.legal_name == "Pepes & Co. s.r.o."
        assert result.registered_address == "Na Maninách 796/9, Holešovice, 17000 Praha 7"
        assert "stavZdrojeRos: AKTIVNI" in result.registration_status

    def test_parse_missing_address_fallback(self):
        """Test fallback address building when textovaAdresa missing."""
        data = {
            "ico": "12345678",
            "obchodniJmeno": "Test s.r.o.",
            "sidlo": {
                "ulice": "Testova",
                "cisloDomovni": 123,
                "cisloOrientacni": 45,
                "nazevObce": "Praha",
                "psc": 10000,
            },
            "pravniForma": "112",
        }
        result = _parse_ares_response(data, "12345678")
        
        assert "Testova" in result.registered_address
        assert "123" in result.registered_address
        assert "45" in result.registered_address
        assert "Praha" in result.registered_address
        assert "10000" in result.registered_address

    def test_parse_empty_response(self):
        """Test parsing minimal/empty response."""
        data = {}
        result = _parse_ares_response(data, "12345678")
        
        assert result.legal_name is None
        assert result.registered_address is None
        assert result.error is None  # No error for empty, just missing data

    def test_parse_with_statutory_reps_field(self):
        """Test that statutory_representatives field is handled (empty list)."""
        data = {
            "obchodniJmeno": "Test s.r.o.",
            "sidlo": {"textovaAdresa": "Test 1, 10000 Praha"},
            "pravniForma": "112",
        }
        result = _parse_ares_response(data, "12345678")
        assert result.statutory_representatives == []


class TestFetchARES:
    """Tests for fetch_ares function (mocked)."""

    @pytest.mark.asyncio
    async def test_fetch_valid_ico(self):
        """Test successful fetch with mocked HTTP."""
        mock_data = {
            "ico": "22408240",
            "obchodniJmeno": "Diamond Fictional Company 154 s.r.o.",
            "sidlo": {"textovaAdresa": "Kaprova 42/14, 11000 Praha 1"},
            "pravniForma": "112",
        }
        
        # Mock the entire async context manager chain
        mock_resp = AsyncMock()
        mock_resp.status_code = 200
        mock_resp.json = lambda: mock_data  # Regular function, not async
        
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_resp)
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=None)
        
        with patch("httpx.AsyncClient", return_value=mock_client):
            result = await fetch_ares("22408240")
            
            assert result.legal_name == "Diamond Fictional Company 154 s.r.o."
            assert result.error is None
            assert result.source_url == "https://ares.gov.cz/ekonomicke-subjekty-v-be/rest/ekonomicke-subjekty/22408240"

    @pytest.mark.asyncio
    async def test_fetch_not_found(self):
        """Test 404 response for invalid IČO."""
        with patch("httpx.AsyncClient.get") as mock_get:
            mock_resp = AsyncMock()
            mock_resp.status_code = 404
            mock_get.return_value = mock_resp
            
            result = await fetch_ares("00000000")
            
            assert result.error == "not_found"
            assert result.legal_name is None

    @pytest.mark.asyncio
    async def test_fetch_invalid_ico_format(self):
        """Test that invalid IČO format returns error without HTTP call."""
        result = await fetch_ares("abc")
        
        assert result.error == "invalid_ico_format: must be 8 digits"
        assert result.legal_name is None

    @pytest.mark.asyncio
    async def test_fetch_transport_error(self):
        """Test handling of transport errors."""
        with patch("httpx.AsyncClient.get") as mock_get:
            import httpx
            mock_get.side_effect = httpx.TransportError("Connection failed")
            
            result = await fetch_ares("22408240")
            
            assert result.error == "fetch_failed"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])