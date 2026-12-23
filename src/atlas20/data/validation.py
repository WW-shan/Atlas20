"""Data sufficiency checks for the CoinMarketCap primary data chain.

CoinMarketCap remains the primary source for every normal panel row.  The only
splice allowed is a short, explicitly recorded provider-gap repair: an exchange
close may fill a missing day, with market cap derived from that close and the
latest real CMC circulating supply.  No synthetic supply is invented; an asset
without real supply history remains unrankable.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

from atlas20.config import DataQualityConfig


@dataclass
class ValidationResult:
    """Outcome of the data sufficiency check for one asset."""

    passed: bool
    summary: dict[str, Any]
    history: pd.DataFrame


def utc_days(values: pd.Series) -> pd.Series:
    """Convert mixed provider instants to timezone-naive UTC calendar days."""
    return pd.to_datetime(values, errors="coerce", utc=True, format="mixed").dt.tz_convert(None).dt.normalize()


def summarize_market_history(
    coin_id: str,
    symbol: str,
    name: str,
    history: pd.DataFrame,
    quality_config: DataQualityConfig,
) -> ValidationResult:
    """Normalize a CMC history frame and report how much of it is usable.

    ``history`` is expected to carry ``date``, ``price``, ``volume_usd`` and
    ``market_cap``; anything missing is treated as unavailable rather than
    filled in.
    """
    frame = history.copy() if history is not None else pd.DataFrame()
    for column in ("price", "volume_usd", "market_cap"):
        if column not in frame.columns:
            frame[column] = np.nan
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    if "date" not in frame.columns:
        frame["date"] = pd.NaT
    frame["date"] = utc_days(frame["date"])

    frame = frame.dropna(subset=["date"])
    frame = frame[frame["price"] > 0]
    frame = frame.sort_values("date", kind="mergesort").drop_duplicates("date", keep="last").reset_index(drop=True)

    price_days = int(frame["price"].notna().sum())
    market_cap_days = int((frame["market_cap"] > 0).sum())

    passed = True
    reason = "ok"
    if price_days == 0:
        passed, reason = False, "no_price_history"
    elif price_days < quality_config.min_price_days:
        passed, reason = False, "insufficient_price_history"
    elif market_cap_days < quality_config.min_market_cap_days:
        # Without real supply the asset can never hold a genuine Top-N rank,
        # so it is kept out of the panel entirely.
        passed, reason = False, "insufficient_market_cap_history"

    with_market_cap = frame.loc[frame["market_cap"] > 0, "date"]
    latest_market_cap_date = with_market_cap.max() if not with_market_cap.empty else pd.NaT

    summary = {
        "coin_id": coin_id,
        "symbol": symbol,
        "name": name,
        "price_days": price_days,
        "market_cap_days": market_cap_days,
        "history_days": price_days,
        "first_date": frame["date"].min(),
        "latest_date": frame["date"].max(),
        # The newest day with a real market cap - the last day the asset can
        # be ranked. (It used to be published as ``latest_overlap_date``,
        # which the processor now reports from the cross-check instead, along
        # with the independent-source gaps and correlation.)
        "latest_market_cap_date": latest_market_cap_date,
        "validation_passed": passed,
        "validation_reason": reason,
        "direct_market_cap_days": market_cap_days,
        "direct_price_days": price_days,
    }
    return ValidationResult(passed=passed, summary=summary, history=frame)
