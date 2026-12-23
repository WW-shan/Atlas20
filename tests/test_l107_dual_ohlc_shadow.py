"""Unit, causality, fail-closed, gate, and live-freeze tests for ``L107-Shadow``."""

from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
from typing import Any

import numpy as np
import pandas as pd
import pytest

from atlas20.config import load_config
from atlas20.derivatives.l107_shadow import (
    ARM_BITGET_1H_PERP_OHLC,
    ARM_CMC_DAILY_OHLCV,
    EXPECTED_FROZEN_LIVE_TRACK_PROFILE,
    GATE_STATUS_ELIGIBLE,
    GATE_STATUS_HOLD,
    L106_LIVE_CONTROL_SPEC_ID,
    L107_CANDIDATE_NAME,
    L107_MINCORE_SPEC,
    L107_SHADOW_SPEC_ID,
    CausalDailyOHLCV,
    L107ShadowSpec,
    _validate_output_dir_pytest_guard,
    aggregate_bitget_1h_daily_ohlc,
    build_bitget_1h_perp_ohlcv,
    build_cmc_daily_ohlcv,
    build_l106_control_targets,
    build_l107_mincore_targets,
    build_latest_targets_comparison_table,
    compute_m23b_quality_multiplier,
    evaluate_l107_promotion_gate,
    extract_strict_panel_volume,
    resolve_target_book_as_of,
    verify_live_track_frozen,
)
from atlas20.derivatives.live_chain import L106_PURELONG_G125_M090_SPEC
from atlas20.strategies.phase_momentum import btc_positive_vol_ramp, top20_breadth
from atlas20.universe.builder import MarketDataBundle, build_rebalance_universe
from scripts.run_l107_dual_ohlc_shadow import build_arg_parser

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _max_schedule_abs_diff(
    left: dict[pd.Timestamp, pd.Series],
    right: dict[pd.Timestamp, pd.Series],
    dates: pd.DatetimeIndex,
) -> float:
    max_diff = 0.0
    for raw_day in dates:
        day_utc = pd.Timestamp(raw_day).tz_localize("UTC") if pd.Timestamp(raw_day).tzinfo is None else pd.Timestamp(raw_day).tz_convert("UTC")
        l_book = resolve_target_book_as_of(left, day_utc)
        r_book = resolve_target_book_as_of(right, day_utc)
        union_idx = l_book.index.union(r_book.index)
        if union_idx.empty:
            continue
        diff = float(
            (l_book.reindex(union_idx, fill_value=0.0) - r_book.reindex(union_idx, fill_value=0.0))
            .abs()
            .max()
        )
        max_diff = max(max_diff, diff)
    return max_diff


def _build_synthetic_fixture(
    tmp_path: Path,
    *,
    n_days: int = 210,
    seed: int = 20261222,
) -> dict[str, Any]:
    """Create a realistic multi-asset PIT fixture with CMC JSON history & Bitget 1h candles."""
    rng = np.random.default_rng(seed)
    dates = pd.date_range("2024-01-01", periods=n_days, freq="D")
    coins = ["bitcoin", "ethereum", "solana", "zcash", "avalanche-2", "dogecoin"]
    cmc_ids = {
        "bitcoin": 1,
        "ethereum": 1027,
        "solana": 5426,
        "zcash": 1437,
        "avalanche-2": 5805,
        "dogecoin": 74,
    }

    price_cols: dict[str, np.ndarray] = {}
    for idx_c, coin in enumerate(coins):
        drift = 0.004 + 0.0015 * idx_c
        rets = drift + rng.normal(0.0, 0.018 + 0.002 * idx_c, size=n_days)
        # Inject regime variation so leadership and gates exercise full state machine
        rets[90:120] -= 0.012
        price_cols[coin] = (100.0 + 25.0 * idx_c) * np.cumprod(1.0 + rets)

    prices = pd.DataFrame(price_cols, index=dates, dtype=float)
    returns = prices.pct_change(fill_method=None)
    volumes = pd.DataFrame(
        {c: (50_000_000.0 + 10_000_000.0 * i) * rng.uniform(0.7, 1.5, size=n_days) for i, c in enumerate(coins)},
        index=dates,
        dtype=float,
    )
    mcaps = prices * 10_000_000.0
    market = MarketDataBundle(
        raw_price=prices.copy(),
        price=prices.copy(),
        returns=returns,
        market_cap=mcaps,
        volume=volumes.copy(),
        history_count=prices.notna().cumsum(),
        metadata=pd.DataFrame(index=coins),
    )

    panel_rows: list[dict[str, object]] = []
    for d_i, d_ts in enumerate(dates):
        for coin in coins:
            panel_rows.append(
                {
                    "date": str(d_ts.date()),
                    "coin_id": coin,
                    "price": float(prices.iloc[d_i][coin]),
                    "volume_usd": float(volumes.iloc[d_i][coin]),
                    "market_cap": float(mcaps.iloc[d_i][coin]),
                }
            )
    panel = pd.DataFrame(panel_rows)

    univ_rows = [
        {"rebalance_date": d_ts, "coin_id": coin, "universe_rank": r_i + 1}
        for d_ts in dates
        for r_i, coin in enumerate(coins)
    ]
    universe = pd.DataFrame(univ_rows)

    # Write fetch-ordered CMC history JSONs (an older stale window + a newer revised window)
    cmc_hist_dir = tmp_path / "raw" / "coinmarketcap" / "history"
    cmc_hist_dir.mkdir(parents=True, exist_ok=True)
    for coin, cid in cmc_ids.items():
        stale_rows = []
        fresh_rows = []
        for d_i, d_ts in enumerate(dates):
            cl = float(prices.iloc[d_i][coin])
            op = cl * float(rng.uniform(0.97, 1.02))
            hi = max(op, cl) * float(rng.uniform(1.005, 1.04))
            lo = min(op, cl) * float(rng.uniform(0.96, 0.995))
            vol_v = float(volumes.iloc[d_i][coin])
            mc_v = float(mcaps.iloc[d_i][coin])
            stale_rows.append(
                {
                    "timeOpen": f"{d_ts.date()}T00:00:00.000Z",
                    "quote": {
                        "open": op * 0.90,
                        "high": hi * 1.15,
                        "low": lo * 0.85,
                        "close": cl,
                        "volume": vol_v,
                        "marketCap": mc_v,
                    },
                }
            )
            fresh_rows.append(
                {
                    "timeOpen": f"{d_ts.date()}T00:00:00.000Z",
                    "quote": {
                        "open": op,
                        "high": hi,
                        "low": lo,
                        "close": cl,
                        "volume": vol_v,
                        "marketCap": mc_v,
                    },
                }
            )
        p_old = cmc_hist_dir / f"{cid}_early.json"
        p_new = cmc_hist_dir / f"{cid}_latest.json"
        p_old.write_text(json.dumps(stale_rows), encoding="utf-8")
        p_new.write_text(json.dumps(fresh_rows), encoding="utf-8")
        os.utime(p_old, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
        os.utime(p_new, ns=(1_700_000_100_000_000_000, 1_700_000_100_000_000_000))

    # Build 24h UTC Bitget 1h market & mark candles per day
    hourly_index = pd.date_range("2024-01-01 00:00:00+00:00", periods=n_days * 24, freq="h")
    market_candles: dict[str, pd.DataFrame] = {}
    mark_candles: dict[str, pd.DataFrame] = {}
    for coin in coins:
        day_c = prices[coin].to_numpy(dtype=float)
        h_close = np.repeat(day_c, 24) * rng.uniform(0.99, 1.01, size=n_days * 24)
        # Anchor 23:00 UTC hourly close near daily close
        h_close[23::24] = day_c * rng.uniform(0.998, 1.002, size=n_days)
        h_open = h_close * rng.uniform(0.995, 1.005, size=n_days * 24)
        h_high = np.maximum(h_open, h_close) * rng.uniform(1.001, 1.015, size=n_days * 24)
        h_low = np.minimum(h_open, h_close) * rng.uniform(0.985, 0.999, size=n_days * 24)
        candle_df = pd.DataFrame(
            {"open": h_open, "high": h_high, "low": h_low, "close": h_close,
             "quote_volume": np.repeat(volumes[coin].to_numpy() / 24, 24)},
            index=hourly_index,
        )
        market_candles[coin] = candle_df
        mark_candles[coin] = candle_df.copy()

    return {
        "raw_dir": tmp_path / "raw",
        "cmc_ids": cmc_ids,
        "dates": dates,
        "coins": coins,
        "market": market,
        "panel": panel,
        "universe": universe,
        "market_candles": market_candles,
        "mark_candles": mark_candles,
        "available": set(coins),
    }


def test_a_truncation_and_adversarial_future_shock_causality_both_arms(tmp_path: Path) -> None:
    """(a) Truncation + +400%/-75% adversarial future shock yields 0.000000000000 pre-cutoff diff."""
    fx = _build_synthetic_fixture(tmp_path, n_days=210)
    dates: pd.DatetimeIndex = fx["dates"]
    market: MarketDataBundle = fx["market"]
    panel: pd.DataFrame = fx["panel"]
    universe: pd.DataFrame = fx["universe"]
    market_candles: dict[str, pd.DataFrame] = fx["market_candles"]
    mark_candles: dict[str, pd.DataFrame] = fx["mark_candles"]
    available: set[str] = fx["available"]

    full_cmc = build_cmc_daily_ohlcv(
        market,
        panel,
        raw_dir=fx["raw_dir"],
        cmc_ids=fx["cmc_ids"],
        index=dates,
    )
    full_bg = build_bitget_1h_perp_ohlcv(
        market,
        market_candles,
        panel=panel,
        index=dates,
        min_bars_per_day=20,
    )

    full_cmc_targets, _, _ = build_l107_mincore_targets(
        market,
        universe,
        dates,
        full_cmc,
        available=available,
        mark_candles=mark_candles,
    )
    full_bg_targets, _, _ = build_l107_mincore_targets(
        market,
        universe,
        dates,
        full_bg,
        available=available,
        mark_candles=mark_candles,
    )
    assert full_cmc_targets and full_bg_targets

    for cut_str in ("2024-04-15", "2024-06-10"):
        cut_naive = pd.Timestamp(cut_str)
        cut_dates = dates[dates <= cut_naive]
        cut_candle_end = pd.Timestamp(cut_str, tz="UTC") + pd.Timedelta(hours=23)

        # 1. Hard future truncation check
        trunc_market = MarketDataBundle(
            raw_price=market.raw_price.loc[market.raw_price.index <= cut_naive].copy(),
            price=market.price.loc[market.price.index <= cut_naive].copy(),
            returns=market.returns.loc[market.returns.index <= cut_naive].copy(),
            market_cap=market.market_cap.loc[market.market_cap.index <= cut_naive].copy(),
            volume=market.volume.loc[market.volume.index <= cut_naive].copy(),
            history_count=market.history_count.loc[market.history_count.index <= cut_naive].copy(),
            metadata=market.metadata,
        )
        trunc_panel = panel.loc[pd.to_datetime(panel["date"]) <= cut_naive].copy()
        trunc_univ = universe.loc[pd.to_datetime(universe["rebalance_date"]) <= cut_naive].copy()
        trunc_mc = {k: df.loc[df.index <= cut_candle_end].copy() for k, df in market_candles.items()}
        trunc_mk = {k: df.loc[df.index <= cut_candle_end].copy() for k, df in mark_candles.items()}

        trunc_cmc = build_cmc_daily_ohlcv(
            trunc_market,
            trunc_panel,
            raw_dir=fx["raw_dir"],
            cmc_ids=fx["cmc_ids"],
            index=cut_dates,
        )
        trunc_bg = build_bitget_1h_perp_ohlcv(
            trunc_market,
            trunc_mc,
            panel=trunc_panel,
            index=cut_dates,
            min_bars_per_day=20,
        )
        trunc_cmc_targets, _, _ = build_l107_mincore_targets(
            trunc_market,
            trunc_univ,
            cut_dates,
            trunc_cmc,
            available=available,
            mark_candles=trunc_mk,
        )
        trunc_bg_targets, _, _ = build_l107_mincore_targets(
            trunc_market,
            trunc_univ,
            cut_dates,
            trunc_bg,
            available=available,
            mark_candles=trunc_mk,
        )
        assert _max_schedule_abs_diff(full_cmc_targets, trunc_cmc_targets, cut_dates) == 0.0
        assert _max_schedule_abs_diff(full_bg_targets, trunc_bg_targets, cut_dates) == 0.0

        # 2. Adversarial +400% / -75% future price + wick + volume shock after cut_naive
        # (including T+1 00:00 and 01:00 UTC hourly bars right after signal close!)
        rng_shk = np.random.default_rng(999)
        fut_mask = dates > cut_naive
        n_fut = int(np.sum(fut_mask))
        mult = rng_shk.choice([0.25, 5.0], size=(n_fut, len(fx["coins"])))

        shk_price = market.price.copy()
        shk_price.loc[fut_mask] = shk_price.loc[fut_mask].to_numpy(dtype=float) * mult
        shk_vol = market.volume.copy()
        shk_vol.loc[fut_mask] = shk_vol.loc[fut_mask].to_numpy(dtype=float) * 10.0
        shk_market = MarketDataBundle(
            raw_price=shk_price.copy(),
            price=shk_price,
            returns=shk_price.pct_change(fill_method=None),
            market_cap=market.market_cap.copy(),
            volume=shk_vol,
            history_count=market.history_count.copy(),
            metadata=market.metadata,
        )
        shk_panel = panel.copy()
        p_fut = pd.to_datetime(shk_panel["date"]) > cut_naive
        shk_panel.loc[p_fut, "price"] = shk_panel.loc[p_fut, "price"].astype(float) * 5.0
        shk_panel.loc[p_fut, "volume_usd"] = shk_panel.loc[p_fut, "volume_usd"].astype(float) * 20.0

        keep_mask_2d = pd.DataFrame(
            np.broadcast_to((~fut_mask)[:, None], full_cmc.open.shape),
            index=dates,
            columns=full_cmc.open.columns,
        )
        shk_cmc = CausalDailyOHLCV(
            source=ARM_CMC_DAILY_OHLCV,
            open=full_cmc.open.where(keep_mask_2d, full_cmc.open * 0.25),
            high=full_cmc.high.where(keep_mask_2d, full_cmc.high * 5.0),
            low=full_cmc.low.where(keep_mask_2d, full_cmc.low * 0.25),
            close=shk_price,
            volume=shk_vol,
        )
        # Also shock 1h candles starting at T+1 00:00 UTC (> cut_candle_end)
        shk_mc: dict[str, pd.DataFrame] = {}
        for coin, df in market_candles.items():
            cp = df.copy()
            c_fut = cp.index > cut_candle_end
            cp.loc[c_fut, ["open", "close", "low"]] *= 0.25
            cp.loc[c_fut, "high"] *= 5.0
            shk_mc[coin] = cp
        shk_bg = build_bitget_1h_perp_ohlcv(
            shk_market,
            shk_mc,
            panel=shk_panel,
            index=dates,
            min_bars_per_day=20,
        )

        shk_cmc_targets, _, _ = build_l107_mincore_targets(
            shk_market,
            universe,
            dates,
            shk_cmc,
            available=available,
            mark_candles=mark_candles,
        )
        shk_bg_targets, _, _ = build_l107_mincore_targets(
            shk_market,
            universe,
            dates,
            shk_bg,
            available=available,
            mark_candles=mark_candles,
        )
        assert _max_schedule_abs_diff(full_cmc_targets, shk_cmc_targets, cut_dates) == 0.0
        assert _max_schedule_abs_diff(full_bg_targets, shk_bg_targets, cut_dates) == 0.0


def test_b_nan_fail_closed_and_high_equals_low_degeneracy_safety(tmp_path: Path) -> None:
    """(b) Zero silent NaN->0 gifts; <20 1h bars -> NaN; High == Low -> neutral CLV=0.5 / CMF=0.0."""
    fx = _build_synthetic_fixture(tmp_path, n_days=160)
    dates: pd.DatetimeIndex = fx["dates"]
    cols: list[str] = fx["coins"]

    # 1. High == Low > 0 flat-bar degeneracy must yield neutral clv_mult=1.0, cmf_mult=1.0, combined=1.0
    flat_price = pd.DataFrame(100.0, index=dates, columns=cols, dtype=float)
    flat_vol = pd.DataFrame(10_000_000.0, index=dates, columns=cols, dtype=float)
    flat_ohlcv = CausalDailyOHLCV(
        source="synthetic_flat",
        open=flat_price.copy(),
        high=flat_price.copy(),
        low=flat_price.copy(),
        close=flat_price.copy(),
        volume=flat_vol,
    )
    diag_flat = compute_m23b_quality_multiplier(flat_ohlcv, dates, cols)
    warm_slice = dates[30:]
    assert np.allclose(diag_flat.clv_multiplier.loc[warm_slice].to_numpy(), 1.0, atol=1e-12)
    assert np.allclose(diag_flat.cmf_multiplier.loc[warm_slice].to_numpy(), 1.0, atol=1e-12)
    assert np.allclose(diag_flat.combined_multiplier.loc[warm_slice].to_numpy(), 1.0, atol=1e-12)

    # 2. Missing volume beyond carry limit or zero volume stays NaN in extract_strict_panel_volume
    p_mod = fx["panel"].copy()
    poison_days = set(str(d.date()) for d in dates[110:116])
    p_mod.loc[
        (p_mod["coin_id"] == "solana") & (p_mod["date"].isin(poison_days)),
        "volume_usd",
    ] = 0.0
    strict_v = extract_strict_panel_volume(p_mod, dates, cols, carry_limit_days=3)
    # After 3 carried days, days 113..115 MUST be NaN (never 0.0!)
    assert bool(strict_v.loc[dates[114], "solana"] != strict_v.loc[dates[114], "solana"])  # NaN

    # 3. < 20 hourly bars in Bitget-1H (e.g. 19 bars on day 120 for zcash) -> NaN OHLC -> fail-closed 0 weight
    mc_sparse = {k: v.copy() for k, v in fx["market_candles"].items()}
    day_120 = dates[120]
    d120_start = pd.Timestamp(day_120, tz="UTC")
    # Drop 5 hourly bars on day_120 so only 19 (< 20) remain
    drop_hours = pd.date_range(d120_start, periods=5, freq="h")
    mc_sparse["zcash"] = mc_sparse["zcash"].drop(index=drop_hours)

    agg_1h = aggregate_bitget_1h_daily_ohlc(mc_sparse, dates, cols, min_bars_per_day=20)
    assert int(agg_1h["n_bars"].loc[day_120, "zcash"]) == 19
    assert np.isnan(float(agg_1h["close"].loc[day_120, "zcash"]))
    assert np.isnan(float(agg_1h["high"].loc[day_120, "zcash"]))

    bg_sparse = build_bitget_1h_perp_ohlcv(
        fx["market"],
        mc_sparse,
        panel=fx["panel"],
        index=dates,
        min_bars_per_day=20,
    )
    diag_sparse = compute_m23b_quality_multiplier(bg_sparse, dates, cols)
    # Day 120 through Day 120+27 (28D window) MUST all fail closed to NaN for zcash!
    for check_i in range(120, 148):
        assert np.isnan(float(diag_sparse.combined_multiplier.iloc[check_i]["zcash"]))
    # Once 28 valid days have elapsed (day 148), zcash recovers cleanly
    assert np.isfinite(float(diag_sparse.combined_multiplier.iloc[148]["zcash"]))

    # Verify fail-closed in full target builder: even if zcash has massive +300% Uni5 score on day 125,
    # a single NaN in its OHLCV window forces zcash weight to 0.0 (never a NaN -> 0 tilt gift!)
    boosted_prices = fx["market"].price.copy()
    boosted_prices.loc[dates[115:130], "zcash"] *= 4.0
    boosted_market = replace(
        fx["market"],
        raw_price=boosted_prices.copy(),
        price=boosted_prices,
        returns=boosted_prices.pct_change(fill_method=None),
    )
    sparse_targets, _, _ = build_l107_mincore_targets(
        boosted_market,
        fx["universe"],
        dates,
        bg_sparse,
        available=fx["available"],
        mark_candles=fx["mark_candles"],
    )
    book_125 = resolve_target_book_as_of(sparse_targets, pd.Timestamp(dates[125], tz="UTC"))
    assert float(book_125.get("zcash", 0.0)) == 0.0


def test_c_r4d_btc_only_decoupling_when_b2_zero_vs_altcoins_zero() -> None:
    """(c) When B2 == 0 while G4p > 0, R4d decouples BTC > 0 while altcoin legs remain 0.0."""
    n_days = 160
    dates = pd.date_range("2024-01-01", periods=n_days, freq="D")
    alts = [f"alt_{k}" for k in range(1, 10)]
    cols = ["bitcoin", *alts]

    # BTC rallies steadily (+0.7%/day -> G4p > 0, Uni5 > 0, fast_agree == 1.0)
    btc_p = 100.0 * np.cumprod(1.0 + np.full(n_days, 0.007))
    price_map: dict[str, np.ndarray] = {"bitcoin": btc_p}
    # All 9 altcoins trend downward (-0.6%/day) -> 9/10 = 90% below {40,50,60}D SMA -> breadth = 0.10 < 0.40 -> B2 == 0.0!
    for idx_a, alt in enumerate(alts):
        price_map[alt] = (50.0 + idx_a) * np.cumprod(1.0 + np.full(n_days, -0.006))

    prices = pd.DataFrame(price_map, index=dates, dtype=float)
    volumes = pd.DataFrame(50_000_000.0, index=dates, columns=cols, dtype=float)
    market = MarketDataBundle(
        raw_price=prices.copy(),
        price=prices.copy(),
        returns=prices.pct_change(fill_method=None),
        market_cap=prices * 10_000_000.0,
        volume=volumes,
        history_count=prices.notna().cumsum(),
        metadata=pd.DataFrame(index=cols),
    )
    universe = pd.DataFrame(
        [
            {"rebalance_date": d_ts, "coin_id": c, "universe_rank": r_i + 1}
            for d_ts in dates
            for r_i, c in enumerate(cols)
        ]
    )
    neutral_ohlcv = CausalDailyOHLCV(
        source="neutral",
        open=prices.copy(),
        high=prices * 1.01,
        low=prices * 0.99,
        close=prices.copy(),
        volume=volumes.copy(),
    )

    last_day = dates[-1]
    last_utc = pd.Timestamp(last_day, tz="UTC")
    g4p_val = float(btc_positive_vol_ramp(prices, dates).iloc[-1])
    br50_val = float(top20_breadth(market, universe, dates, ma_window=50).iloc[-1])
    assert g4p_val > 0.50
    assert br50_val < 0.40  # Guarantees B2 breadth ramp == 0.0!

    # Case 1: Pure B2-gated book (breadth_book_a_share=0.0) when BTC leads
    spec_no_decouple = L107ShadowSpec(breadth_book_a_share=0.0, btc_self_decouple=False)
    spec_r4d = L107ShadowSpec(breadth_book_a_share=0.0, btc_self_decouple=True)

    t_frozen, _, _ = build_l107_mincore_targets(market, universe, dates, neutral_ohlcv, spec=spec_no_decouple)
    t_r4d, _, _ = build_l107_mincore_targets(market, universe, dates, neutral_ohlcv, spec=spec_r4d)

    book_frozen = resolve_target_book_as_of(t_frozen, last_utc)
    book_r4d = resolve_target_book_as_of(t_r4d, last_utc)
    assert book_frozen.empty  # Choked to 0.0 by B2 == 0
    assert float(book_r4d.get("bitcoin", 0.0)) > 0.50  # Decoupled via G4p * max(0, self_fast_agree).
    for alt in alts:
        assert float(book_r4d.get(alt, 0.0)) == 0.0

    # Also verify on default 2-book L107_MINCORE_SPEC (share=0.50): R4d strictly increases BTC weight vs non-decoupled, capped <= 1.25
    t_2book_base, _, _ = build_l107_mincore_targets(
        market,
        universe,
        dates,
        neutral_ohlcv,
        spec=replace(L107_MINCORE_SPEC, btc_self_decouple=False),
    )
    t_2book_r4d, _, _ = build_l107_mincore_targets(
        market,
        universe,
        dates,
        neutral_ohlcv,
        spec=L107_MINCORE_SPEC,
    )
    w_btc_base = float(resolve_target_book_as_of(t_2book_base, last_utc).get("bitcoin", 0.0))
    w_btc_r4d = float(resolve_target_book_as_of(t_2book_r4d, last_utc).get("bitcoin", 0.0))
    assert w_btc_r4d > w_btc_base > 0.0
    assert w_btc_r4d <= 1.25 + 1e-12

    # Case 2: One altcoin surges (+2.0%/day -> #1 leader > BTC + hurdle) while the other 8/10 stay down so B2 == 0.0!
    # Under pure B2 == 0.0 (breadth_book_a_share=0.0), altcoin MUST remain 0.0 (never decoupled)!
    prices_alt1 = prices.copy()
    prices_alt1["alt_1"] = 50.0 * np.cumprod(1.0 + np.full(n_days, 0.020))
    # 2/10 = 0.20 < 0.40 -> B2 is STILL 0.0!
    market_alt1 = replace(
        market,
        raw_price=prices_alt1.copy(),
        price=prices_alt1,
        returns=prices_alt1.pct_change(fill_method=None),
    )
    ohlcv_alt1 = replace(
        neutral_ohlcv,
        open=prices_alt1.copy(),
        high=prices_alt1 * 1.01,
        low=prices_alt1 * 0.99,
        close=prices_alt1.copy(),
    )
    assert float(top20_breadth(market_alt1, universe, dates, ma_window=50).iloc[-1]) <= 0.20
    t_alt1_b2zero, _, _ = build_l107_mincore_targets(
        market_alt1,
        universe,
        dates,
        ohlcv_alt1,
        spec=spec_r4d,
    )
    book_alt1 = resolve_target_book_as_of(t_alt1_b2zero, last_utc)
    assert float(book_alt1.get("alt_1", 0.0)) == 0.0
    assert book_alt1.empty


def test_d_2027_promotion_gate_evaluator_conditions() -> None:
    """(d) 2027 gate returns HOLD_IN_SHADOW on <180d, wick sign-flip, or trailing control."""
    # 1. Pre-2027 dates only (0 prospective days) -> HOLD_IN_SHADOW
    idx_2026 = pd.date_range("2026-09-22", "2026-12-21", freq="D", tz="UTC")
    s_pos = pd.Series(0.002, index=idx_2026)
    g0 = evaluate_l107_promotion_gate(s_pos, s_pos, s_pos * 0.5)
    assert g0.status == GATE_STATUS_HOLD
    assert g0.observed_prospective_days == 0
    assert not g0.sufficient_prospective_days

    # 2. 179 prospective days in 2027 (< 180 required) -> HOLD_IN_SHADOW even with strong OOS
    idx_179 = pd.date_range("2027-01-01", periods=179, freq="D", tz="UTC")
    rng = np.random.default_rng(7)
    r_ctrl_179 = pd.Series(0.0010 + rng.normal(0.0, 0.008, 179), index=idx_179)
    r_arm_179 = r_ctrl_179 + 0.0004
    g179 = evaluate_l107_promotion_gate(r_arm_179, r_arm_179, r_ctrl_179)
    assert g179.status == GATE_STATUS_HOLD
    assert g179.observed_prospective_days == 179
    assert any("insufficient_prospective_days" in r for r in g179.blocking_reasons)

    # 3. >= 180 prospective days (200d), CMC > 1.00x while Bitget-1H < 1.00x (venue wick sign-flip) -> HOLD_IN_SHADOW
    idx_200 = pd.date_range("2027-01-01", periods=200, freq="D", tz="UTC")
    noise_200 = rng.normal(0.0, 0.002, 200)
    r_ctrl_200 = pd.Series(0.0001 + noise_200, index=idx_200)
    r_cmc_flip = pd.Series(0.0006 + noise_200, index=idx_200)
    r_bg_flip = pd.Series(-0.0005 + noise_200, index=idx_200)
    g_flip = evaluate_l107_promotion_gate(r_cmc_flip, r_bg_flip, r_ctrl_200)
    assert g_flip.status == GATE_STATUS_HOLD
    assert g_flip.venue_wick_sign_flip_detected
    assert any("sign_flip" in r or "below_1x" in r for r in g_flip.blocking_reasons)

    # 4. >= 180 prospective days, both > 1.00x, but excess-return sign flip / trailing L106-Smooth -> HOLD_IN_SHADOW
    r_ctrl_strong = pd.Series(0.0015 + rng.normal(0.0, 0.005, 200), index=idx_200)
    r_cmc_above = r_ctrl_strong + 0.0003
    r_bg_below = r_ctrl_strong - 0.0004
    g_trail = evaluate_l107_promotion_gate(r_cmc_above, r_bg_below, r_ctrl_strong)
    assert g_trail.status == GATE_STATUS_HOLD
    assert g_trail.venue_wick_sign_flip_detected
    assert not g_trail.both_arms_beat_or_match_control

    # 5. >= 180 prospective days, both >= 1.00x, beating L106-Smooth, converged without sign-flip -> ELIGIBLE_FOR_OWNER_REVIEW
    r_cmc_pass = r_ctrl_strong + 0.00025
    r_bg_pass = r_ctrl_strong + 0.00022
    g_pass = evaluate_l107_promotion_gate(r_cmc_pass, r_bg_pass, r_ctrl_strong)
    assert g_pass.status == GATE_STATUS_ELIGIBLE
    assert g_pass.observed_prospective_days == 200
    assert g_pass.both_arms_non_losing
    assert g_pass.both_arms_beat_or_match_control
    assert not g_pass.venue_wick_sign_flip_detected
    assert g_pass.arms_converged
    assert g_pass.blocking_reasons == ()


def test_e_live_freeze_guard_pytest_workspace_protection_and_control_equivalence(
    tmp_path: Path,
) -> None:
    """(e) Assert config/track.env remains l106-purelong-g125-m090 and workspace reports/ is protected."""
    assert verify_live_track_frozen(PROJECT_ROOT) == EXPECTED_FROZEN_LIVE_TRACK_PROFILE
    assert EXPECTED_FROZEN_LIVE_TRACK_PROFILE == "l106-purelong-g125-m090"
    assert L106_PURELONG_G125_M090_SPEC == L106_LIVE_CONTROL_SPEC_ID
    assert L107_SHADOW_SPEC_ID == "PR2026-12-L107-PURELONG-MINCORE-DUALOHLC-SHADOW"
    assert L107_CANDIDATE_NAME == "Syn_MinCore_M23b_R4d"
    assert ARM_CMC_DAILY_OHLCV == "cmc_daily_ohlcv"
    assert ARM_BITGET_1H_PERP_OHLC == "bitget_1h_perp_ohlc"
    assert L107_MINCORE_SPEC.extra_dof == 0
    cli_args = build_arg_parser().parse_args([])
    assert cli_args.prospective_start == "2027-01-01"
    assert cli_args.min_prospective_days == 180
    assert cli_args.gross_guard_schedule == "execution_hour_only"
    assert build_arg_parser().parse_args(["--gross-guard-schedule", "hourly"]).gross_guard_schedule == "hourly"
    make_dry = subprocess.check_output(
        ["make", "-n", "shadow-l107-mincore"],
        cwd=PROJECT_ROOT,
        text=True,
    )
    assert "scripts/run_l107_dual_ohlc_shadow.py" in make_dry
    assert "reports/l107_shadow_mincore" in make_dry

    # PYTEST_CURRENT_TEST is set during pytest: None returns None (no disk write) and workspace reports/ raises!
    assert "PYTEST_CURRENT_TEST" in os.environ
    assert _validate_output_dir_pytest_guard(None, project_root=PROJECT_ROOT) is None
    with pytest.raises(RuntimeError, match="PYTEST_CURRENT_TEST"):
        _validate_output_dir_pytest_guard(
            PROJECT_ROOT / "reports" / "l107_shadow_mincore",
            project_root=PROJECT_ROOT,
        )
    safe_tmp = tmp_path / "shadow_out"
    assert _validate_output_dir_pytest_guard(safe_tmp, project_root=PROJECT_ROOT) == safe_tmp.resolve()

    # Verify degenerate zero-tilt + non-decoupled L107 reproduces frozen L106-Smooth bit-identically (0.0 diff)
    fx = _build_synthetic_fixture(tmp_path / "eq", n_days=180)
    cmc_ohlcv = build_cmc_daily_ohlcv(
        fx["market"],
        fx["panel"],
        raw_dir=fx["raw_dir"],
        cmc_ids=fx["cmc_ids"],
        index=fx["dates"],
    )
    ctrl_targets, _ = build_l106_control_targets(
        fx["market"],
        fx["universe"],
        fx["dates"],
        available=fx["available"],
        mark_candles=fx["mark_candles"],
    )
    zero_tilt_spec = L107ShadowSpec(
        clv_tilt_scale=0.0,
        cmf_tilt_scale=0.0,
        btc_self_decouple=False,
    )
    l107_deg_targets, _, _ = build_l107_mincore_targets(
        fx["market"],
        fx["universe"],
        fx["dates"],
        cmc_ohlcv,
        spec=zero_tilt_spec,
        available=fx["available"],
        mark_candles=fx["mark_candles"],
    )
    assert _max_schedule_abs_diff(ctrl_targets, l107_deg_targets, fx["dates"]) == 0.0

    # Verify latest_targets_comparison_table formats 100% cash cleanly
    cash_tbl = build_latest_targets_comparison_table(
        signal_date=pd.Timestamp("2026-12-21"),
        control_targets={},
        cmc_targets={},
        bitget_1h_targets={},
    )
    assert len(cash_tbl) == 3
    assert bool(cash_tbl["is_100pct_cash"].all())
    assert set(cash_tbl["asset"]) == {"__cash__"}


def test_shadow_no_write_remains_in_memory_outside_pytest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    assert _validate_output_dir_pytest_guard(None, project_root=tmp_path) is None
    destination = tmp_path / "reports" / "l107_shadow_mincore"
    assert _validate_output_dir_pytest_guard(destination, project_root=tmp_path) == destination.resolve()


@pytest.mark.parametrize(
    "relative",
    ["reports/l106_live_g125", "reports/l106_live_g125_live/state", "reports/ls45_live_g175",
     "reports/ls45_live_g125_live", "data/l106_g125_execution_state.json"],
)
def test_shadow_never_writes_inside_live_tracks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, relative: str
) -> None:
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    output = tmp_path / relative
    output.mkdir(parents=True)
    alias = tmp_path / "shadow"
    alias.symlink_to(output, target_is_directory=True)
    with pytest.raises(RuntimeError, match="live"):
        _validate_output_dir_pytest_guard(alias, project_root=tmp_path)


def test_bitget_arm_uses_only_perp_quote_volume_and_never_splices_cmc_gaps(tmp_path: Path) -> None:
    fx = _build_synthetic_fixture(tmp_path, n_days=5)
    spot = build_cmc_daily_ohlcv(fx["market"], fx["panel"], raw_dir=fx["raw_dir"], cmc_ids=fx["cmc_ids"])
    candles = fx["market_candles"]["bitcoin"].copy()
    candles["quote_volume"] = 12.5
    candles = candles.drop(candles.index[25:30]).drop(candles.index[71])
    candles.loc[candles.index[-1], "quote_volume"] = np.nan
    perp = build_bitget_1h_perp_ohlcv(
        fx["market"], {"bitcoin": candles}, panel=fx["panel"], pre_listing_ohlc_fallback=spot
    )
    assert perp.volume["bitcoin"].iloc[0] == 300.0
    assert perp.close["bitcoin"].iloc[0] == candles["close"].iloc[23]
    assert perp.close["bitcoin"].iloc[1:3].isna().all()
    assert perp.volume["bitcoin"].iloc[1:3].isna().all()
    assert np.isnan(perp.volume["bitcoin"].iloc[-1])
    assert perp.close["ethereum"].isna().all()


def test_cmc_arm_does_not_mix_panel_close_or_forward_fill_missing_raw_day(tmp_path: Path) -> None:
    fx = _build_synthetic_fixture(tmp_path, n_days=35)
    hist = fx["raw_dir"] / "coinmarketcap" / "history"
    for path in hist.glob("1_*.json"):
        data = json.loads(path.read_text(encoding="utf-8"))
        data.pop(4)
        path.write_text(json.dumps(data), encoding="utf-8")
    raw_close = fx["market"].price["bitcoin"].iloc[-1]
    fx["market"].price.loc[fx["dates"][-1], "bitcoin"] = 1.0
    spot = build_cmc_daily_ohlcv(fx["market"], fx["panel"], raw_dir=fx["raw_dir"], cmc_ids=fx["cmc_ids"])
    assert spot.close["bitcoin"].iloc[-1] == pytest.approx(raw_close)
    for frame in spot.as_dict().values():
        assert np.isnan(frame["bitcoin"].iloc[4])
    quality = compute_m23b_quality_multiplier(spot, fx["dates"], ["bitcoin"])
    assert np.isnan(quality.combined_multiplier["bitcoin"].iloc[31])
    assert np.isfinite(quality.combined_multiplier["bitcoin"].iloc[32])


def test_m23b_adds_half_clv_half_cmf_and_rejects_impossible_ohlc_and_daily_gaps() -> None:
    dates = pd.date_range("2027-01-01", periods=32)
    high = pd.DataFrame(120.0, index=dates, columns=["bitcoin"])
    low = high - 20.0
    bars = CausalDailyOHLCV("spot", low.copy(), high, low, high.copy(), high.copy())
    diag = compute_m23b_quality_multiplier(bars, dates, ["bitcoin"])
    assert diag.combined_multiplier.iloc[-1, 0] == pytest.approx(1.50)
    bars.close.iloc[-1, 0] = 125.0
    invalid = compute_m23b_quality_multiplier(bars, dates, ["bitcoin"])
    assert np.isnan(invalid.combined_multiplier.iloc[-1, 0])
    gapped = CausalDailyOHLCV("spot", **{k: v.drop(dates[9]) for k, v in bars.as_dict().items()})
    missing = compute_m23b_quality_multiplier(gapped, dates, ["bitcoin"])
    assert np.isnan(missing.combined_multiplier.iloc[-2, 0])


@pytest.mark.parametrize("ratios,share", [((0.8, 0.95, 1.0), 1.0), ((0.8, 0.95, 1.1), 2 / 3)])
def test_btc_self_gate_uses_fast_agreement_when_macro_is_partial(ratios, share) -> None:
    dates = pd.date_range("2027-01-01", periods=140)
    price = pd.DataFrame(index=dates, data={
        "bitcoin": [100.0 + ((i % 5) - 2) * 0.6 for i in range(len(dates))],
        "alt1": np.linspace(300.0, 100.0, len(dates)),
        "alt2": np.linspace(200.0, 100.0, len(dates)),
    })
    price.loc[dates[-1], "bitcoin"] = 101.5
    volume = price * 1000
    market = MarketDataBundle(price, price, price.pct_change(fill_method=None), price * 1e6,
                              volume, price.notna().cumsum(), pd.DataFrame(index=price.columns))
    u = pd.MultiIndex.from_product([dates, price.columns], names=["rebalance_date", "coin_id"]).to_frame(index=False)
    bars = CausalDailyOHLCV("spot", price, price, price, price, volume)
    macro = float(btc_positive_vol_ramp(price, dates).iloc[-1])
    assert 0 < macro < 1
    targets, _, _ = build_l107_mincore_targets(
        market, u, dates, bars, spec=L107ShadowSpec(
            breadth_book_a_share=0.0, weight_tolerance=0.0, top3_mean_ratios=ratios,
        ),
    )
    # BTC is the only eligible incumbent. Its score equals the frontier, so
    # rho=1.10 exits. The remaining sleeves each apply the partial macro once.
    assert resolve_target_book_as_of(targets, dates[-1]).to_dict() == pytest.approx({"bitcoin": 1.25 * macro * share})


@pytest.mark.parametrize("failure", ["hourly", "gap", "invalid", "stress_missing", "stress_partial", "stress_sharpe", "stress_gap"])
def test_gate_rejects_incomplete_or_inconsistent_daily_evidence(failure: str) -> None:
    index = pd.date_range("2027-01-01", periods=200, freq="h" if failure == "hourly" else "D", tz="UTC")
    returns = pd.Series(np.tile([0.003, -0.001], 100), index=index)
    control = returns - 0.0005
    stress = [returns.copy(), returns.copy(), control.copy()]
    if failure == "gap":
        returns = returns.drop(index[50])
    if failure == "invalid":
        returns.iloc[-1] = np.inf
    if failure == "stress_missing":
        stress[1] = stress[1].iloc[:-1]
    if failure == "stress_partial":
        stress[1] = None
    if failure == "stress_sharpe":
        stress[1] = pd.Series(np.tile([0.021, -0.018], 100), index=index)
    if failure == "stress_gap":
        stress[0] += 0.001
    result = evaluate_l107_promotion_gate(
        returns, returns, control,
        stressed_cmc_returns=stress[0], stressed_bitget_1h_returns=stress[1],
        stressed_control_returns=stress[2],
    )
    assert result.status == GATE_STATUS_HOLD
    if failure == "hourly":
        assert result.observed_prospective_days <= 9


def test_prospective_record_backfills_only_three_missed_days(tmp_path: Path) -> None:
    from atlas20.derivatives.l107_shadow import _record_prospective_returns

    index = pd.date_range("2027-01-01", periods=200, tz="UTC")
    returns = pd.DataFrame({"control": np.arange(200) * 1e-5}, index=index)
    now = index[-1] + pd.Timedelta(days=1, minutes=18)
    recorded = _record_prospective_returns(returns, directory=tmp_path, now=now)
    assert recorded.index.tolist() == index[-4:].tolist()
    for day in index[-4:]:
        payload = json.loads((tmp_path / f"prospective_{day.date()}.json").read_text())
        assert bool(payload.get("late_observed")) == (day != index[-1])
    # A rerun with revised historical values must not rewrite observed returns.
    updated = _record_prospective_returns(returns * 2.0, directory=tmp_path, now=now)
    pd.testing.assert_frame_equal(recorded, updated)
    assert _record_prospective_returns(returns, directory=None, now=now).empty
    older = _record_prospective_returns(returns.iloc[:-1], directory=tmp_path, now=now)
    pd.testing.assert_frame_equal(older, recorded)


def test_daily_evidence_uses_strict_oos_path_and_freezes_2026_metrics() -> None:
    from atlas20.derivatives.execution import ContractSpec
    from atlas20.derivatives.l107_shadow import _evaluate_arm_backtests

    idx = pd.date_range("2026-09-22", "2027-01-01 23:00", freq="h", tz="UTC")
    prices = pd.Series(np.where(idx.year < 2027, 100.0, 105.0), index=idx)
    bars = {"bitcoin": pd.DataFrame({k: prices for k in ("open", "high", "low", "close")})}
    # Only the strict OOS funding stream charges 0.1% on the last day.
    # Supplying a last-day target must not move an order back into Jan 1.
    metrics, returns = _evaluate_arm_backtests(
        {pd.Timestamp("2026-12-30", tz="UTC"): pd.Series({"bitcoin": 1.0}),
         pd.Timestamp("2027-01-01", tz="UTC"): pd.Series(dtype=float)},
        marks_full=bars, fills_full=bars, marks_oos=bars, fills_oos=bars,
        funding_spliced=pd.DataFrame(),
        funding_bitget=pd.DataFrame({"bitcoin": [0.001]}, index=idx[-1:]),
        funding_intervals={}, contract_specs={"bitcoin": ContractSpec("BTCUSDT")},
        last_mark=idx[-1], end_ts=idx[-1].normalize(), cost_tiers_bps=(3.5,),
    )
    assert metrics["oos_500_2026"]["3.5bp"]["days"] == 101
    assert metrics["oos_500_2026"]["3.5bp"]["trades_count"] == 1
    assert returns[3.5].iloc[-1] == pytest.approx((25 - 0.525) / (500 - 0.175))


def test_promotion_cannot_omit_first_registered_month():
    index = pd.date_range("2027-02-01", periods=200, tz="UTC")
    r = pd.Series(np.tile([0.003, -0.001], 100), index=index)
    assert evaluate_l107_promotion_gate(r, r, r - 0.0005).status == GATE_STATUS_HOLD
    assert evaluate_l107_promotion_gate(r, r, r - 0.0005, prospective_start="2027-02-01").status == GATE_STATUS_ELIGIBLE


def test_missing_btc_quality_or_raw_print_cannot_authorize_alt():
    dates = pd.date_range("2027-01-01", periods=150)
    x = np.arange(150)
    p = pd.DataFrame({"bitcoin": np.cumprod(1.004 + .002 * np.cos(x)),
                      "alt": np.cumprod(1.014 + .001 * np.cos(x))}, index=dates)
    raw = p.copy()
    m = MarketDataBundle(raw, p, p.pct_change(fill_method=None), p * 1e9, p * 1e8,
                         p.notna().cumsum(), pd.DataFrame(index=p.columns))
    u = pd.MultiIndex.from_product([dates, p.columns], names=["rebalance_date", "coin_id"]).to_frame(index=False)
    high = p * 1.01
    bars = CausalDailyOHLCV("spot", p, high, p * .99, p, p * 1000)
    assert "alt" in resolve_target_book_as_of(build_l107_mincore_targets(m, u, dates, bars)[0], dates[-1])
    high.loc[dates[-1], "bitcoin"] = np.nan
    assert resolve_target_book_as_of(build_l107_mincore_targets(m, u, dates, bars)[0], dates[-1]).empty
    raw.loc[dates[-1], "bitcoin"] = np.nan
    with pytest.raises(ValueError, match="BTC"):
        build_l107_mincore_targets(m, u, dates, bars)


def test_hourly_diagnostic_cannot_consume_or_create_prospective_evidence(tmp_path: Path) -> None:
    from atlas20.derivatives.l107_shadow import _record_prospective_returns

    index = pd.date_range('2027-01-01', periods=2, tz='UTC')
    returns = pd.DataFrame({'arm': [0.001, 0.002]}, index=index)
    _record_prospective_returns(returns, directory=tmp_path, now=index[-1])
    result = _record_prospective_returns(returns, directory=tmp_path,
                                         now=index[-1] + pd.Timedelta(days=1), gross_guard_schedule='hourly')
    assert result.empty
    assert sorted(p.name for p in tmp_path.iterdir()) == ['prospective_2027-01-01.json']


@pytest.mark.parametrize('invalid', [None, True, '0.2', -1.001, float('inf')])
def test_invalid_frozen_prospective_value_is_never_coerced_or_rewritten(tmp_path: Path, invalid: object) -> None:
    from atlas20.derivatives.l107_shadow import _record_prospective_returns

    day = pd.Timestamp('2027-01-01', tz='UTC')
    returns = pd.DataFrame({'arm': [0.001]}, index=[day])
    now = day + pd.Timedelta(days=1)
    _record_prospective_returns(returns, directory=tmp_path, now=now)
    path = tmp_path / 'prospective_2027-01-01.json'
    record = json.loads(path.read_text())
    record['returns']['arm'] = invalid
    path.write_text(json.dumps(record))
    with pytest.raises(ValueError, match='invalid prospective daily record'):
        _record_prospective_returns(returns, directory=tmp_path, now=now)
    assert path.read_text() == json.dumps(record)


def _shadow_inputs(prices: pd.DataFrame) -> tuple[MarketDataBundle, CausalDailyOHLCV]:
    volumes = pd.DataFrame(1e9, index=prices.index, columns=prices.columns)
    market = MarketDataBundle(
        prices, prices, prices.pct_change(fill_method=None), prices * 1e9,
        volumes, prices.notna().cumsum(), pd.DataFrame(index=prices.columns),
    )
    bars = CausalDailyOHLCV("spot", prices, prices * 1.01, prices * 0.99, prices, volumes)
    return market, bars


@pytest.mark.parametrize("explicit_config", [True, False])
def test_l107_dispersion_rebuilds_only_missing_prior_snapshots(explicit_config: bool) -> None:
    dates = pd.date_range("2021-01-01", periods=465)
    x = np.arange(len(dates))
    prices = pd.DataFrame({
        "bitcoin": np.cumprod(1.003 + 0.001 * np.cos(x)),
        **{f"asset{k}": np.cumprod(1.002 + 0.001 * k + 0.001 * np.sin(x)) for k in range(7)},
    }, index=dates)
    prices.loc[dates[-5]:, "asset6"] *= 1.6  # large increase in dispersion
    market, bars = _shadow_inputs(prices)
    cfg = load_config(PROJECT_ROOT / "config/base.yaml")
    universe = build_rebalance_universe(market, list(dates[100:]), cfg)
    spec = replace(L107_MINCORE_SPEC, weight_tolerance=0.0)
    short = dates[-5:]
    sliced = universe[universe["rebalance_date"] >= short[0]]
    reference = build_l107_mincore_targets(market, universe, dates[100:], bars, spec=spec)[0]
    rebuilt = build_l107_mincore_targets(
        market, sliced, short, bars, spec=spec, config=cfg if explicit_config else None,
    )[0]
    assert _max_schedule_abs_diff(reference, rebuilt, short) == 0.0
    assert 0 < resolve_target_book_as_of(rebuilt, short[0])["asset6"] < 0.5

    # Authoritative historical snapshots with <5 usable names yield no D1 scalar.
    supplied = universe[(universe["universe_rank"] <= 4) | (universe["rebalance_date"] >= short[0])].copy()
    supplied["rebalance_date"] = supplied["rebalance_date"].dt.tz_localize("UTC")
    preserved = build_l107_mincore_targets(market, supplied, short, bars, spec=spec, config=cfg)[0]
    assert resolve_target_book_as_of(preserved, short[0])["asset6"] > 0.5


@pytest.mark.parametrize("leaders", [("zeta", "alpha"), ("alpha", "zeta")])
def test_l107_equal_score_leaders_use_canonical_id(leaders: tuple[str, str]) -> None:
    dates = pd.date_range("2024-01-01", periods=180)
    x = np.arange(len(dates))
    leader = np.cumprod(1.01 + 0.001 * np.cos(x))
    prices = pd.DataFrame({"bitcoin": np.cumprod(1.003 + 0.001 * np.sin(x)),
                           **dict.fromkeys(leaders, leader)}, index=dates)
    market, bars = _shadow_inputs(prices)
    universe = pd.MultiIndex.from_product(
        [dates, prices.columns], names=["rebalance_date", "coin_id"],
    ).to_frame(index=False)
    targets = build_l107_mincore_targets(market, universe, dates, bars)[0]
    assert resolve_target_book_as_of(targets, dates[-1]).index.tolist() == ["alpha"]


def test_l107_btc_incumbent_must_clear_frontier_when_book_b_breadth_closes() -> None:
    dates = pd.date_range("2024-01-01", periods=180)
    x = np.arange(len(dates))
    prices = pd.DataFrame({
        "bitcoin": np.cumprod(1.005 + 0.001 * np.cos(x)),
        **{f"alt{k}": np.cumprod(1.002 + 0.001 * np.sin(x)) for k in range(10)},
    }, index=dates)
    prices.loc[dates[-1], "alt0":"alt2"] *= 1.5
    prices.loc[dates[-1], "alt3":] *= 0.8
    market, bars = _shadow_inputs(prices)
    universe = pd.MultiIndex.from_product(
        [dates, prices.columns], names=["rebalance_date", "coin_id"],
    ).to_frame(index=False)
    spec = replace(L107_MINCORE_SPEC, breadth_book_a_share=0.0, top3_mean_ratios=(0.8,))
    targets = build_l107_mincore_targets(market, universe, dates, bars, spec=spec)[0]
    assert resolve_target_book_as_of(targets, dates[-2])["bitcoin"] > 0.0
    assert resolve_target_book_as_of(targets, dates[-1]).empty
    retained = build_l107_mincore_targets(
        market, universe, dates, bars, spec=replace(spec, top3_mean_ratios=(0.1,)),
    )[0]
    assert resolve_target_book_as_of(retained, dates[-1])["bitcoin"] > 0.0


@pytest.mark.parametrize("rho,keep", [(1.0, True), (1.10, False)])
def test_book_b_btc_incumbent_must_clear_threshold_even_as_sole_leader(rho, keep) -> None:
    dates = pd.date_range("2024-01-01", periods=180)
    x = np.arange(len(dates))
    prices = pd.DataFrame({
        "bitcoin": np.cumprod(1.005 + 0.001 * np.cos(x)),
        **{f"alt{k}": np.cumprod(1.002 + 0.001 * np.sin(x)) for k in range(10)},
    }, index=dates)
    prices.loc[dates[-1], "alt0":] *= 0.8
    market, bars = _shadow_inputs(prices)
    universe = pd.MultiIndex.from_product(
        [dates, prices.columns], names=["rebalance_date", "coin_id"],
    ).to_frame(index=False)
    spec = replace(L107_MINCORE_SPEC, breadth_book_a_share=0.0, top3_mean_ratios=(rho,))
    targets = build_l107_mincore_targets(market, universe, dates, bars, spec=spec)[0]
    assert resolve_target_book_as_of(targets, dates[-2])["bitcoin"] > 0.0
    assert ("bitcoin" in resolve_target_book_as_of(targets, dates[-1])) == keep


def test_gate_checks_tail_through_expected_utc_day() -> None:
    index = pd.date_range("2027-01-01", periods=180, tz="UTC")
    arm = pd.Series(np.linspace(0.001, 0.002, 180), index=index)
    reason = "incomplete_prospective_daily_coverage"
    result = evaluate_l107_promotion_gate(arm, arm, arm, expected_end="2027-07-01")
    assert result.status == GATE_STATUS_HOLD
    assert reason in result.blocking_reasons
    exact = evaluate_l107_promotion_gate(arm, arm, arm, expected_end="2027-06-30T02:00:00+08:00")
    assert reason not in exact.blocking_reasons
    empty = arm.iloc[:0]
    for day, missing in [("2026-12-31", False), ("2027-01-01", True)]:
        gate = evaluate_l107_promotion_gate(empty, empty, empty, expected_end=day)
        assert (reason in gate.blocking_reasons) == missing


def test_prospective_fingerprint_is_checked_before_appending(tmp_path: Path) -> None:
    from atlas20.derivatives.l107_shadow import _record_prospective_returns

    days = pd.date_range("2027-01-01", periods=3, tz="UTC")
    frame = pd.DataFrame({"arm": [0.01, 0.02, 0.03]}, index=days)
    _record_prospective_returns(frame, directory=tmp_path, now=days[1], strategy_fingerprint="a")
    with pytest.raises(ValueError, match="strategy_fingerprint"):
        _record_prospective_returns(frame, directory=tmp_path, now=days[2], strategy_fingerprint="b")
    assert [p.name for p in tmp_path.iterdir()] == ["prospective_2027-01-01.json"]


def test_prospective_atomic_publish(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from atlas20.derivatives.l107_shadow import _record_prospective_returns

    days = pd.date_range("2027-01-01", periods=2, tz="UTC")
    frame = pd.DataFrame({"arm": [0.01, 0.02]}, index=days)

    def interrupted(source: Path, target: Path) -> None:
        assert not target.exists()
        assert json.loads(source.read_text())["returns"] == {"arm": 0.01}
        raise OSError("interrupted")

    monkeypatch.setattr(os, "link", interrupted)
    with pytest.raises(OSError, match="interrupted"):
        _record_prospective_returns(frame, directory=tmp_path, now=days[1])
    assert not list(tmp_path.iterdir())


def test_hourly_cli_separates_explicit_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from scripts import run_l107_dual_ohlc_shadow as cli

    monkeypatch.setattr(cli, "run_l107_dual_ohlc_shadow", lambda **kwargs: kwargs["output_dir"])
    args = ["--project-root", str(tmp_path), "--quiet", "--gross-guard-schedule", "hourly"]
    default = tmp_path / cli.DEFAULT_OUTPUT_DIR
    assert cli.run_from_args([*args, "--output-dir", str(default)]) == default / "hourly"
    assert cli.run_from_args([*args, "--output-dir", "custom"]) == tmp_path / "custom"
