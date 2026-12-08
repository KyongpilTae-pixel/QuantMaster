"""Unit tests for pullback_v3 exit_policy presets.

cloud-068 correction: engine implements base/trail15/trail20/trail25 only;
scaleout is documentation-reference only (not implemented).
"""
import pytest

import pullback_v3 as pv3


def test_exit_policies_set():
    assert pv3.EXIT_POLICIES == ("base", "trail15", "trail20", "trail25")
    assert "scaleout" not in pv3.EXIT_POLICIES


def test_trail_pct_map():
    assert pv3._TRAIL_PCT == dict(trail15=0.15, trail20=0.20, trail25=0.25)


def test_base_stop_loss():
    etype, pnl = pv3._check_exit(89.0, None, dict(entry_price=100.0), 10, "base")
    assert etype == "stop_loss"
    assert pnl == pytest.approx(-0.11)


def test_base_hold_12m_on_cap():
    etype, pnl = pv3._check_exit(130.0, None, dict(entry_price=100.0), 400, "base")
    assert etype == "hold_12m"
    assert pnl == pytest.approx(0.30)


def test_base_no_exit_in_window():
    etype, _ = pv3._check_exit(95.0, None, dict(entry_price=100.0), 10, "base")
    assert etype is None


def test_trail20_trips_from_peak():
    pos = dict(entry_price=100.0, peak=120.0)
    etype, _ = pv3._check_exit(95.0, None, pos, 10, "trail20")  # 95 <= 120*0.8
    assert etype == "trail_stop"


def test_trail20_updates_peak_then_holds():
    pos = dict(entry_price=100.0, peak=120.0)
    etype, _ = pv3._check_exit(130.0, None, pos, 10, "trail20")  # new high
    assert etype is None
    assert pos["peak"] == 130.0


def test_trail25_cap_exit():
    pos = dict(entry_price=100.0, peak=110.0)
    etype, _ = pv3._check_exit(108.0, None, pos, 400, "trail25")
    assert etype == "hold_12m"


def test_run_backtest_rejects_scaleout():
    with pytest.raises(ValueError):
        pv3.run_backtest(dict(), exit_policy="scaleout")


def test_run_backtest_accepts_all_presets_empty_data():
    for pol in pv3.EXIT_POLICIES:
        out = pv3.run_backtest(dict(), exit_policy=pol)
        assert out["exit_policy"] == pol
        assert out["touch"] == []
        assert out["reclaim"] == []
