# -*- coding: utf-8 -*-
"""
Local KR data adapter for backtest_rs.py.

Data source: cache/pullback_v3/*.KS.parquet  (92 KOSPI large-caps, yfinance)
Index:       quantletter/d_kospi.csv          (KOSPI index since 1996)

Known limitations (disclosed in REPLY cloud-069):
  1. Survival bias:   only currently-listed stocks; delisted not included
  2. Point-in-time:   universe = current KOSPI large-cap composition (look-ahead)
  3. adj_close:       split-adjusted (yfinance) but NOT dividend-adjusted
  4. KOSDAQ:          no KOSDAQ stocks or index in local cache; KOSPI only
"""
import glob
import os
import pandas as pd
from backtest_rs import MarketData


def load_data() -> MarketData:
    cache_dir = os.path.join(os.path.dirname(__file__), "cache", "pullback_v3")
    pfiles = sorted(glob.glob(os.path.join(cache_dir, "*.KS.parquet")))
    if not pfiles:
        raise FileNotFoundError(f"No .KS.parquet files found in {cache_dir}")

    closes = {}
    turnovers = {}
    for fp in pfiles:
        code = os.path.splitext(os.path.basename(fp))[0]  # e.g. "005930.KS"
        try:
            df = pd.read_parquet(fp)
            # yfinance parquet: DatetimeIndex, columns title-cased
            if "Close" not in df.columns:
                continue
            closes[code] = df["Close"]
            if "Volume" in df.columns:
                # approximate turnover = volume * close (KRW)
                turnovers[code] = df["Volume"] * df["Close"]
        except Exception:
            continue

    close = pd.DataFrame(closes).sort_index()
    close.index = pd.to_datetime(close.index).tz_localize(None)

    turnover_df = pd.DataFrame(turnovers).reindex(close.index) if turnovers else None

    # all stocks are KOSPI
    market = pd.Series("KOSPI", index=close.columns)

    # KOSPI index
    kospi_path = os.path.join(os.path.dirname(__file__), "quantletter", "d_kospi.csv")
    idx = None
    if os.path.exists(kospi_path):
        ki = pd.read_csv(kospi_path, parse_dates=["date"]).set_index("date").sort_index()
        ki.index = pd.to_datetime(ki.index).tz_localize(None)
        idx = ki.rename(columns={"kospi": "KOSPI"})[["KOSPI"]].reindex(close.index).ffill()

    print(f"[data_adapter] Loaded {len(close.columns)} KOSPI stocks  "
          f"({close.index[0].date()} ~ {close.index[-1].date()})")
    print(f"[data_adapter] turnover={'yes' if turnover_df is not None else 'no'}  "
          f"index={'yes' if idx is not None else 'no'}")

    return MarketData(
        close=close,
        turnover=turnover_df,
        market=market,
        index=idx,
        sector=None,       # no sector mapping available
        market_cap=None,
        active=None,
    )
