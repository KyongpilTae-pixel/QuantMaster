#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
QuantLetter D축 — 단기 RS 모멘텀 지속성 백테스트 엔진 (v1)
대상: KOSPI + KOSDAQ

사용법
    # 1) 환경/엔진 점검 (가짜 데이터로 끝까지 도는지 확인)
    python backtest_rs.py --selftest --outdir out_selftest

    # 2) 실제 데이터 (data_adapter.py 의 load_data() 를 로컬 데이터에 맞게 구현)
    python backtest_rs.py --outdir out

의존성: numpy, pandas (필수) / matplotlib (선택: 없으면 그래프만 건너뜀)

설계 근거는 DESIGN.md 참고. 룩어헤드 차단: 신호는 t 종가로 산출, 보유수익은 t+1부터.
이 코드는 전략 검증용 리서치이며 투자 지시가 아님 · 유사투자자문업.
"""
from __future__ import annotations
import argparse, json, os
from dataclasses import dataclass, field, asdict
import numpy as np
import pandas as pd


# ----------------------------------------------------------------------------
# 설정
# ----------------------------------------------------------------------------
@dataclass
class Config:
    lookbacks: list = field(default_factory=lambda: [1, 3, 5, 10])   # RS 룩백(거래일)
    main_lookback: int = 5                                           # 주력 RS 룩백 = 1주
    fwd_horizons: list = field(default_factory=lambda: [1, 2, 3, 5, 10, 20])
    main_fwd: int = 5                                                # 주력 평가 지평 = 1주
    quantiles: int = 5
    rebalance_days: int = 5
    min_price: float = 1000.0
    min_history_days: int = 60
    liq_top_pct: float = 60.0          # 20일 평균 거래대금 상위 N%
    min_turnover: float = 0.0          # 절대 거래대금 하한(원). 0=미사용
    round_trip_cost: float = 0.003     # 왕복 거래비용(거래세+수수료+슬리피지)
    benchmark: str = "index"           # "index" | "universe_ew"
    ann: int = 252


# ----------------------------------------------------------------------------
# 표준 데이터 컨테이너
# ----------------------------------------------------------------------------
@dataclass
class MarketData:
    close: pd.DataFrame                       # 거래일 x 종목, 수정종가 (필수)
    turnover: pd.DataFrame | None = None      # 거래대금(원)
    market: pd.Series | None = None           # 종목 -> "KOSPI"/"KOSDAQ"
    index: pd.DataFrame | None = None         # 거래일 x [KOSPI, KOSDAQ] 지수종가
    sector: pd.Series | None = None           # 종목 -> 섹터
    market_cap: pd.DataFrame | None = None
    active: pd.DataFrame | None = None         # 거래가능 bool

    def align(self) -> "MarketData":
        """모든 wide 프레임을 close 의 index/columns 에 맞춘다."""
        idx, cols = self.close.index, self.close.columns
        def a(df):
            return None if df is None else df.reindex(index=idx, columns=cols)
        self.turnover = a(self.turnover)
        self.market_cap = a(self.market_cap)
        self.active = a(self.active)
        if self.index is not None:
            self.index = self.index.reindex(idx)
        if self.market is not None:
            self.market = self.market.reindex(cols)
        if self.sector is not None and isinstance(self.sector, pd.Series):
            self.sector = self.sector.reindex(cols)
        return self


# ----------------------------------------------------------------------------
# 핵심 계산
# ----------------------------------------------------------------------------
def daily_returns(close: pd.DataFrame) -> pd.DataFrame:
    return close.pct_change()


def benchmark_levels(md: MarketData, cfg: Config) -> dict:
    """시장별 벤치마크 '레벨' 시계열 dict{market: Series}."""
    levels = {}
    markets = sorted(md.market.dropna().unique()) if md.market is not None else ["ALL"]
    if cfg.benchmark == "index" and md.index is not None:
        for m in markets:
            if m in md.index.columns:
                levels[m] = md.index[m].reindex(md.close.index).ffill()
    if not levels:  # fallback: 유니버스 동일가중 합성지수
        rets = daily_returns(md.close)
        for m in markets:
            cols = (md.close.columns if md.market is None
                    else md.market.index[md.market == m])
            ew = rets[cols].mean(axis=1, skipna=True).fillna(0.0)
            levels[m] = (1.0 + ew).cumprod()
    return levels


def _market_of(md: MarketData, cfg: Config):
    if md.market is not None:
        return md.market
    return pd.Series("ALL", index=md.close.columns)


def rs_lookback(md: MarketData, cfg: Config, L: int) -> pd.DataFrame:
    """RS_L = 종목 L일 수익률 − 소속시장 벤치마크 L일 수익률 (wide)."""
    stock_L = md.close / md.close.shift(L) - 1.0
    levels = benchmark_levels(md, cfg)
    mkt = _market_of(md, cfg)
    bench_L = pd.DataFrame(index=md.close.index, columns=md.close.columns, dtype=float)
    for m, lvl in levels.items():
        bl = lvl / lvl.shift(L) - 1.0
        cols = mkt.index[mkt == m]
        for c in cols:
            bench_L[c] = bl.values
    return stock_L - bench_L


def forward_return(md: MarketData, H: int) -> pd.DataFrame:
    return md.close.shift(-H) / md.close - 1.0


def eligibility(md: MarketData, cfg: Config, L: int) -> pd.DataFrame:
    close = md.close
    elig = close.notna() & close.shift(L).notna()
    elig &= close.shift(cfg.min_history_days).notna()          # 신규상장 제외
    elig &= (close >= cfg.min_price)                           # 동전주 제외
    if md.turnover is not None:                                # 유동성
        t20 = md.turnover.rolling(20, min_periods=10).mean()
        pct = t20.rank(axis=1, pct=True)
        elig &= (pct >= 1.0 - cfg.liq_top_pct / 100.0)
        if cfg.min_turnover > 0:
            elig &= (t20 >= cfg.min_turnover)
    if md.active is not None:
        elig &= md.active.fillna(False).astype(bool)
    return elig


def rebalance_dates(index: pd.DatetimeIndex, cfg: Config) -> pd.DatetimeIndex:
    warm = max(cfg.min_history_days, max(cfg.lookbacks), 20) + 1
    return index[warm::cfg.rebalance_days]


# ----------------------------------------------------------------------------
# 분석 H1: Rank IC
# ----------------------------------------------------------------------------
def _spearman(x: pd.Series, y: pd.Series) -> float:
    d = pd.concat([x, y], axis=1).dropna()
    if len(d) < 20:
        return np.nan
    return d.iloc[:, 0].rank().corr(d.iloc[:, 1].rank())  # 랭크의 피어슨 = 스피어만


def ic_analysis(md: MarketData, cfg: Config) -> pd.DataFrame:
    dates = rebalance_dates(md.close.index, cfg)
    rows = []
    for L in cfg.lookbacks:
        rs = rs_lookback(md, cfg, L)
        elig = eligibility(md, cfg, L)
        for H in cfg.fwd_horizons:
            fwd = forward_return(md, H)
            ics = []
            for t in dates:
                m = elig.loc[t]
                x = rs.loc[t].where(m)
                y = fwd.loc[t].where(m)
                ic = _spearman(x, y)
                if not np.isnan(ic):
                    ics.append(ic)
            ics = np.array(ics)
            if len(ics) == 0:
                continue
            mean, std = ics.mean(), ics.std(ddof=1) if len(ics) > 1 else np.nan
            rows.append(dict(
                L=L, H=H, n_dates=len(ics),
                ic_mean=mean, ic_std=std,
                ic_ir=mean / std if std and std > 0 else np.nan,
                t_stat=mean / (std / np.sqrt(len(ics))) if std and std > 0 else np.nan,
                pct_pos=float((ics > 0).mean()),
            ))
    return pd.DataFrame(rows)


# ----------------------------------------------------------------------------
# 분석 H1: 분위수 포워드수익
# ----------------------------------------------------------------------------
def quantile_forward(md: MarketData, cfg: Config, L: int, H: int) -> pd.DataFrame:
    rs = rs_lookback(md, cfg, L)
    elig = eligibility(md, cfg, L)
    fwd = forward_return(md, H)
    dates = rebalance_dates(md.close.index, cfg)
    Q = cfg.quantiles
    acc = {q: [] for q in range(Q)}
    for t in dates:
        m = elig.loc[t]
        x = rs.loc[t].where(m).dropna()
        y = fwd.loc[t].reindex(x.index)
        if len(x) < Q * 5:
            continue
        try:
            grp = pd.qcut(x.rank(method="first"), Q, labels=False)
        except ValueError:
            continue
        for q in range(Q):
            vals = y[grp == q].dropna()
            if len(vals):
                acc[q].append(vals.mean())
    out = []
    for q in range(Q):
        arr = np.array(acc[q])
        out.append(dict(quantile=q + 1, n=len(arr),
                        mean_fwd=arr.mean() if len(arr) else np.nan,
                        std_fwd=arr.std(ddof=1) if len(arr) > 1 else np.nan))
    df = pd.DataFrame(out)
    return df


# ----------------------------------------------------------------------------
# 분석 H2: 모멘텀 decay (상위분위 포워드수익 vs 지평)
# ----------------------------------------------------------------------------
def decay_curve(md: MarketData, cfg: Config, L: int) -> pd.DataFrame:
    rs = rs_lookback(md, cfg, L)
    elig = eligibility(md, cfg, L)
    dates = rebalance_dates(md.close.index, cfg)
    Q = cfg.quantiles
    rows = []
    fwds = {H: forward_return(md, H) for H in cfg.fwd_horizons}
    for H in cfg.fwd_horizons:
        tops, alls = [], []
        for t in dates:
            m = elig.loc[t]
            x = rs.loc[t].where(m).dropna()
            if len(x) < Q * 5:
                continue
            grp = pd.qcut(x.rank(method="first"), Q, labels=False)
            y = fwds[H].loc[t].reindex(x.index)
            top = y[grp == Q - 1].dropna()
            if len(top):
                tops.append(top.mean())
                alls.append(y.dropna().mean())
        tops, alls = np.array(tops), np.array(alls)
        rows.append(dict(H=H,
                         top_fwd=tops.mean() if len(tops) else np.nan,
                         excess_vs_univ=(tops.mean() - alls.mean()) if len(tops) else np.nan,
                         per_day_excess=((tops.mean() - alls.mean()) / H) if len(tops) else np.nan))
    return pd.DataFrame(rows)


# ----------------------------------------------------------------------------
# 분석 H1/H4: 롱온리 상위분위 포트폴리오 (일별 equity, 비용, 선택적 국면게이트)
# ----------------------------------------------------------------------------
def regime_gate(md: MarketData, cfg: Config) -> pd.DataFrame | None:
    """시장별 게이트: 지수>20일선 AND 종가>=직전 63일 최고(3개월 전고점 돌파)."""
    if md.index is None:
        return None
    g = pd.DataFrame(index=md.index.index)
    for m in md.index.columns:
        s = md.index[m]
        g[m] = (s > s.rolling(20, min_periods=20).mean()) & \
               (s >= s.rolling(63, min_periods=63).max())
    return g


def portfolio(md: MarketData, cfg: Config, L: int, gated: bool = False) -> dict:
    rs = rs_lookback(md, cfg, L)
    elig = eligibility(md, cfg, L)
    rets = daily_returns(md.close)
    dates = rebalance_dates(md.close.index, cfg)
    Q = cfg.quantiles
    gate = regime_gate(md, cfg) if gated else None
    mkt = _market_of(md, cfg)

    target = pd.DataFrame(0.0, index=md.close.index, columns=md.close.columns)
    held_rows = {}
    for t in dates:
        m = elig.loc[t]
        x = rs.loc[t].where(m).dropna()
        if len(x) < Q * 5:
            held_rows[t] = pd.Series(0.0, index=md.close.columns)
            continue
        grp = pd.qcut(x.rank(method="first"), Q, labels=False)
        sel = x.index[grp == Q - 1]
        if gate is not None:
            keep = [c for c in sel
                    if mkt.get(c, "ALL") in gate.columns and bool(gate.loc[t, mkt.get(c, "ALL")])]
            sel = pd.Index(keep)
        w = pd.Series(0.0, index=md.close.columns)
        if len(sel):
            w[sel] = 1.0 / len(sel)
        held_rows[t] = w

    held = pd.DataFrame(held_rows).T.reindex(md.close.index).ffill().fillna(0.0)
    eff = held.shift(1).fillna(0.0)                       # t+1 부터 보유수익 반영
    port_ret = (eff * rets).sum(axis=1)
    turn = (held - held.shift(1)).abs().sum(axis=1) * 0.5  # 편도 회전율
    cost = turn * cfg.round_trip_cost
    net = port_ret - cost
    net = net.loc[dates[0]:].fillna(0.0)
    equity = (1.0 + net).cumprod()
    return dict(equity=equity, net=net, turnover=turn.loc[net.index],
                held=held.loc[net.index])


# ----------------------------------------------------------------------------
# 성과지표
# ----------------------------------------------------------------------------
def perf_stats(net: pd.Series, cfg: Config) -> dict:
    net = net.dropna()
    if len(net) < 2:
        return {}
    eq = (1 + net).cumprod()
    n = len(net)
    cagr = eq.iloc[-1] ** (cfg.ann / n) - 1
    vol = net.std(ddof=1) * np.sqrt(cfg.ann)
    sharpe = net.mean() / net.std(ddof=1) * np.sqrt(cfg.ann) if net.std(ddof=1) > 0 else np.nan
    downside = net[net < 0].std(ddof=1)
    sortino = net.mean() / downside * np.sqrt(cfg.ann) if downside and downside > 0 else np.nan
    mdd = (eq / eq.cummax() - 1).min()
    return dict(cagr=float(cagr), vol=float(vol), sharpe=float(sharpe),
                sortino=float(sortino), mdd=float(mdd),
                calmar=float(cagr / abs(mdd)) if mdd < 0 else np.nan,
                hit=float((net > 0).mean()), n_days=int(n))


def benchmark_net(md: MarketData, cfg: Config, on_index: pd.DatetimeIndex) -> pd.Series:
    levels = benchmark_levels(md, cfg)
    # 대표 벤치마크: 시장 비중 동일 평균
    df = pd.DataFrame({m: lvl.pct_change() for m, lvl in levels.items()})
    return df.mean(axis=1).reindex(on_index).fillna(0.0)


# ----------------------------------------------------------------------------
# 러너
# ----------------------------------------------------------------------------
def run(md: MarketData, cfg: Config, outdir: str, make_plots: bool = True):
    os.makedirs(outdir, exist_ok=True)
    md.align()
    summary = dict(config=asdict(cfg),
                   n_dates=int(md.close.shape[0]), n_tickers=int(md.close.shape[1]),
                   date_start=str(md.close.index[0].date()), date_end=str(md.close.index[-1].date()),
                   has_index=md.index is not None, has_turnover=md.turnover is not None,
                   has_sector=md.sector is not None)

    print("[1/4] Rank IC ...")
    ic = ic_analysis(md, cfg); ic.to_csv(f"{outdir}/ic_by_L_H.csv", index=False)
    main = ic[(ic.L == cfg.main_lookback) & (ic.H == cfg.main_fwd)]
    if len(main):
        summary["main_ic"] = main.iloc[0][["ic_mean", "ic_ir", "t_stat", "pct_pos"]].to_dict()

    print("[2/4] Quantile forward ...")
    qf = quantile_forward(md, cfg, cfg.main_lookback, cfg.main_fwd)
    qf.to_csv(f"{outdir}/quantile_fwd.csv", index=False)
    if len(qf) >= 2 and qf["mean_fwd"].notna().any():
        summary["q_top_minus_bottom"] = float(qf["mean_fwd"].iloc[-1] - qf["mean_fwd"].iloc[0])

    print("[3/4] Decay ...")
    dc = decay_curve(md, cfg, cfg.main_lookback); dc.to_csv(f"{outdir}/decay.csv", index=False)

    print("[4/4] Portfolio ...")
    pf = portfolio(md, cfg, cfg.main_lookback, gated=False)
    pf["equity"].to_frame("equity").assign(net=pf["net"], turnover=pf["turnover"]) \
        .to_csv(f"{outdir}/portfolio_daily.csv")
    bench = benchmark_net(md, cfg, pf["net"].index)
    summary["portfolio_longonly"] = perf_stats(pf["net"], cfg)
    summary["benchmark"] = perf_stats(bench, cfg)
    summary["avg_turnover_per_rebal"] = float(pf["turnover"][pf["turnover"] > 0].mean())

    gated = None
    if md.index is not None:
        pfg = portfolio(md, cfg, cfg.main_lookback, gated=True)
        summary["portfolio_gated(H4)"] = perf_stats(pfg["net"], cfg)
        gated = pfg

    with open(f"{outdir}/summary.json", "w") as f:
        json.dump(summary, f, indent=2, ensure_ascii=False, default=str)

    if make_plots:
        _plots(outdir, ic, qf, dc, pf, bench, gated, cfg)

    print("\n=== SUMMARY ===")
    print(json.dumps(summary, indent=2, ensure_ascii=False, default=str))
    print(f"\n산출물: {outdir}/  (summary.json, *.csv, *.png)")
    return summary


def _plots(outdir, ic, qf, dc, pf, bench, gated, cfg):
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except Exception as e:
        print(f"[plot skipped] matplotlib 없음: {e}")
        return
    # 분위수 막대
    if qf["mean_fwd"].notna().any():
        plt.figure(figsize=(6, 4))
        plt.bar(qf["quantile"], qf["mean_fwd"] * 100)
        plt.axhline(0, color="k", lw=.8)
        plt.xlabel(f"RS(L={cfg.main_lookback}) 분위 (5=최강)")
        plt.ylabel(f"평균 {cfg.main_fwd}일 포워드수익(%)")
        plt.title("분위수 포워드수익 (모멘텀=우상향)")
        plt.tight_layout(); plt.savefig(f"{outdir}/quantile_fwd.png", dpi=120); plt.close()
    # decay
    if dc["top_fwd"].notna().any():
        plt.figure(figsize=(6, 4))
        plt.plot(dc["H"], dc["excess_vs_univ"] * 100, "o-")
        plt.axhline(0, color="k", lw=.8)
        plt.xlabel("보유지평 H(일)"); plt.ylabel("상위분위 초과수익(%)")
        plt.title("모멘텀 decay (반감기 탐색)")
        plt.tight_layout(); plt.savefig(f"{outdir}/decay.png", dpi=120); plt.close()
    # equity
    plt.figure(figsize=(7, 4))
    plt.plot(pf["equity"].index, pf["equity"].values, label="RS 롱온리")
    plt.plot(bench.index, (1 + bench).cumprod().values, label="벤치마크", alpha=.7)
    if gated is not None:
        plt.plot(gated["equity"].index, gated["equity"].values, label="RS+국면게이트(H4)", alpha=.8)
    plt.legend(); plt.ylabel("누적(초기=1)"); plt.title("상위분위 롱온리 equity curve")
    plt.tight_layout(); plt.savefig(f"{outdir}/equity.png", dpi=120); plt.close()
    # IC heat (L x H)
    if len(ic):
        piv = ic.pivot(index="L", columns="H", values="ic_mean")
        plt.figure(figsize=(6, 4))
        plt.imshow(piv.values, aspect="auto", cmap="RdBu_r",
                   vmin=-abs(np.nanmax(np.abs(piv.values))), vmax=abs(np.nanmax(np.abs(piv.values))))
        plt.colorbar(label="mean Rank IC")
        plt.xticks(range(len(piv.columns)), piv.columns); plt.yticks(range(len(piv.index)), piv.index)
        plt.xlabel("fwd H"); plt.ylabel("RS L"); plt.title("평균 Rank IC (L×H)")
        plt.tight_layout(); plt.savefig(f"{outdir}/ic_heatmap.png", dpi=120); plt.close()


# ----------------------------------------------------------------------------
# 셀프테스트용 합성 데이터 (약한 모멘텀을 심어둠 → 엔진이 잡아내는지 확인)
# ----------------------------------------------------------------------------
def generate_synthetic(n_days=900, n_stocks=400, seed=7) -> MarketData:
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2022-01-03", periods=n_days)
    mkt_ret = rng.normal(0.0004, 0.011, n_days)              # 시장 공통
    rets = np.zeros((n_days, n_stocks))
    mom = np.zeros(n_stocks)
    for d in range(n_days):
        idio = rng.normal(0, 0.018, n_stocks)
        beta = rng.uniform(0.7, 1.3, n_stocks)
        r = beta * mkt_ret[d] + idio + 0.15 * mom           # 약한 모멘텀 심기
        rets[d] = r
        mom = 0.9 * mom + 0.1 * (r - mkt_ret[d])            # 누적 상대강도
    # 시작가를 현실적 KR 가격대로 분산 → min_price 필터가 유니버스를 붕괴시키지 않음
    p0 = rng.uniform(5000, 80000, n_stocks)
    close = pd.DataFrame(p0 * np.cumprod(1 + rets, axis=0), index=dates,
                         columns=[f"S{i:04d}" for i in range(n_stocks)])
    turnover = pd.DataFrame(rng.lognormal(22, 1.0, (n_days, n_stocks)),
                            index=dates, columns=close.columns)
    market = pd.Series(np.where(np.arange(n_stocks) % 2 == 0, "KOSPI", "KOSDAQ"),
                       index=close.columns)
    idx = pd.DataFrame({"KOSPI": 2500 * np.cumprod(1 + mkt_ret),
                        "KOSDAQ": 800 * np.cumprod(1 + mkt_ret + rng.normal(0, 0.002, n_days))},
                       index=dates)
    sector = pd.Series(rng.integers(0, 10, n_stocks), index=close.columns).map(lambda k: f"SEC{k}")
    return MarketData(close=close, turnover=turnover, market=market, index=idx, sector=sector)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--selftest", action="store_true", help="합성 데이터로 엔진 점검")
    ap.add_argument("--outdir", default="out")
    ap.add_argument("--no-plots", action="store_true")
    args = ap.parse_args()
    cfg = Config()
    if args.selftest:
        print("[selftest] 합성 데이터 생성 (약한 모멘텀 내장)")
        md = generate_synthetic()
    else:
        from data_adapter import load_data       # 로컬이 구현
        md = load_data()
    run(md, cfg, args.outdir, make_plots=not args.no_plots)


if __name__ == "__main__":
    main()
