"""Unit tests for RS helper functions in utils/data_loader.py.

No network access required — requests.get is mocked throughout.
"""

import pytest
from unittest.mock import patch, MagicMock

from utils.data_loader import _fetch_index_change_pct, _fill_rs_defaults


# ---------------------------------------------------------------------------
# _fetch_index_change_pct
# ---------------------------------------------------------------------------

class TestFetchIndexChangePct:
    def _make_response(self, change_rate):
        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "result": {
                "areas": [{"datas": [{"changeRate": change_rate}]}]
            }
        }
        mock_resp.raise_for_status.return_value = None
        return mock_resp

    def test_non_kr_market_returns_zero(self):
        for market in ("US_NYSE", "NASDAQ", "SP500", "", "unknown"):
            assert _fetch_index_change_pct(market) == 0.0

    def test_kospi_returns_change_rate(self):
        with patch("utils.data_loader.requests.get") as mock_get:
            mock_get.return_value = self._make_response(1.23)
            result = _fetch_index_change_pct("KOSPI")
        assert result == 1.23
        called_url = mock_get.call_args[0][0]
        assert "KOSPI" in called_url

    def test_kosdaq_returns_change_rate(self):
        with patch("utils.data_loader.requests.get") as mock_get:
            mock_get.return_value = self._make_response(-0.75)
            result = _fetch_index_change_pct("KOSDAQ")
        assert result == -0.75
        called_url = mock_get.call_args[0][0]
        assert "KOSDAQ" in called_url

    def test_http_error_returns_zero(self):
        with patch("utils.data_loader.requests.get") as mock_get:
            mock_get.return_value.raise_for_status.side_effect = Exception("503")
            result = _fetch_index_change_pct("KOSPI")
        assert result == 0.0

    def test_connection_error_returns_zero(self):
        with patch("utils.data_loader.requests.get", side_effect=ConnectionError):
            result = _fetch_index_change_pct("KOSPI")
        assert result == 0.0

    def test_malformed_json_returns_zero(self):
        with patch("utils.data_loader.requests.get") as mock_get:
            mock_get.return_value.raise_for_status.return_value = None
            mock_get.return_value.json.return_value = {}
            result = _fetch_index_change_pct("KOSPI")
        assert result == 0.0

    def test_null_change_rate_returns_zero(self):
        with patch("utils.data_loader.requests.get") as mock_get:
            mock_get.return_value = self._make_response(None)
            result = _fetch_index_change_pct("KOSPI")
        assert result == 0.0

    def test_uses_market_directly_as_code(self):
        """market value is passed directly in the URL — no aliasing."""
        with patch("utils.data_loader.requests.get") as mock_get:
            mock_get.return_value = self._make_response(0.5)
            _fetch_index_change_pct("KOSDAQ")
        url = mock_get.call_args[0][0]
        assert url.endswith("/KOSDAQ")


# ---------------------------------------------------------------------------
# _fill_rs_defaults
# ---------------------------------------------------------------------------

class TestFillRsDefaults:
    def test_adds_fields_to_items_without_rs(self):
        items = [{"code": "005930", "name": "Samsung"}]
        _fill_rs_defaults(items)
        assert items[0]["rs_1d"] == 0.0
        assert items[0]["rs_1d_str"] == "-"
        assert items[0]["rs_1d_positive"] is True

    def test_does_not_overwrite_existing_rs(self):
        items = [{"code": "005930", "rs_1d": 1.5, "rs_1d_str": "+1.50%", "rs_1d_positive": True}]
        _fill_rs_defaults(items)
        assert items[0]["rs_1d"] == 1.5
        assert items[0]["rs_1d_str"] == "+1.50%"

    def test_mixed_items(self):
        items = [
            {"code": "A"},
            {"code": "B", "rs_1d": -0.3, "rs_1d_str": "-0.30%", "rs_1d_positive": False},
        ]
        _fill_rs_defaults(items)
        assert items[0]["rs_1d"] == 0.0
        assert items[1]["rs_1d"] == -0.3

    def test_empty_list(self):
        items = []
        _fill_rs_defaults(items)
        assert items == []

    def test_mutates_in_place(self):
        item = {"code": "X"}
        items = [item]
        _fill_rs_defaults(items)
        assert item["rs_1d"] == 0.0
