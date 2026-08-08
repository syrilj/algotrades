#!/usr/bin/env python3
"""Empirical falsification study for the liquidity + positioning event hypothesis.

This study intentionally does NOT claim to observe predatory trading, true OFI, or dealer
inventory. With public OHLCV it tests a lower-resolution proxy hypothesis:

    abnormal directional pressure + unusually high price impact near a pre-declared
    structural barrier -> stronger next-bar continuation than matched shocks away from
    barriers, followed by elevated post-cascade reversion/fade.

The script downloads point-in-time intraday OHLCV from yfinance, constructs causal features,
executes at the next bar open, applies explicit round-trip costs, matches controls, cluster-
bootstraps uncertainty, and writes JSON + Markdown reports.

A positive result is evidence for the *bar-level proxy*. It is not sufficient to promote the
full microstructure strategy to live capital; TAQ/NBBO or L2 is required for that gate.
"""
from __future__ import annotations

import argparse
import json
import math
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

import numpy as np
import pandas as pd
from scipy.stats import norm

EPS = 1e-12
SEED = 17

DEFAULT_SYMBOLS = [
    "MU", "SNDK", "WDC", "STX", "NVDA", "AMD", "SMCI", "ARM", "AVGO", "MRVL",
    "TSLA", "PLTR", "IONQ", "APLD", "COIN", "MSTR", "RKLB", "INFQ", "SPCX",
    "QQQ", "SMH", "SOXX",
]
EVENT_SYMBOLS_EXCLUDE = {"QQQ", "SMH", "SOXX"}


@dataclass(frozen=True)
class StudyConfig:
    interval: str
    period: str
    pressure_z: float
    impact_z: float
    persistence: float
    barrier_atr: float
    far_barrier_atr: float
    cooldown_bars: int
    horizon_bars: tuple[int, ...]
    cascade_horizon: int
    cascade_target_atr: float
    cascade_stop_atr: float
    fade_horizon: int
    fade_target_atr: float
    round_trip_cost_bps: float


CONFIGS = {
    "5m": StudyConfig(
        interval="5m", period="60d", pressure_z=2.5, impact_z=1.0,
        persistence=0.50, barrier_atr=0.50, far_barrier_atr=1.25,
        cooldown_bars=6, horizon_bars=(1, 3, 6), cascade_horizon=6,
        cascade_target_atr=0.50, cascade_stop_atr=0.30,
        fade_horizon=6, fade_target_atr=0.40, round_trip_cost_bps=10.0,
    ),
    "1h": StudyConfig(
        interval="1h", period="2y", pressure_z=2.5, impact_z=1.0,
        persistence=0.50, barrier_atr=0.50, far_barrier_atr=1.25,
        cooldown_bars=2, horizon_bars=(1, 2, 4), cascade_horizon=4,
        cascade_target_atr=0.60, cascade_stop_atr=0.35,
        fade_horizon=4, fade_target_atr=0.45, round_trip_cost_bps=10.0,
    ),
}


def _flatten_symbol(raw: pd.DataFrame, ticker: str) -> pd.DataFrame | None:
    if raw is None or raw.empty:
        return None
    if isinstance(raw.columns, pd.MultiIndex):
        lv0 = set(map(str, raw.columns.get_level_values(0)))
        lv1 = set(map(str, raw.columns.get_level_values(1)))
        if ticker in lv0:
            df = raw[ticker].copy()
        elif ticker in lv1:
            df = raw.xs(ticker, axis=1, level=1).copy()
        else:
            return None
    else:
        df = raw.copy()
    df.columns = [str(c).lower().replace(" ", "_") for c in df.columns]
    need = ["open", "high", "low", "close", "volume"]
    if not set(need).issubset(df.columns):
        return None
    df = df[need].apply(pd.to_numeric, errors="coerce").dropna()
    if df.empty:
        return None
    idx = pd.DatetimeIndex(df.index)
    if idx.tz is None:
        idx = idx.tz_localize("America/New_York", ambiguous="NaT", nonexistent="shift_forward")
    else:
        idx = idx.tz_convert("America/New_York")
    df.index = idx
    df = df[~df.index.isna()]
    # Regular session only. This keeps barrier/session construction stable and comparable.
    df = df.between_time("09:30", "15:59", inclusive="both")
    df = df[~df.index.duplicated(keep="last")].sort_index()
    return df if len(df) >= 150 else None


def download_intraday(symbols: list[str], period: str, interval: str, retries: int = 3) -> tuple[dict[str, pd.DataFrame], list[str]]:
    import yfinance as yf

    last_error: Exception | None = None
    for attempt in range(retries):
        try:
            raw = yf.download(
                tickers=" ".join(symbols), period=period, interval=interval,
                group_by="ticker", auto_adjust=True, progress=False,
                threads=True, prepost=False,
            )
            out: dict[str, pd.DataFrame] = {}
            missing: list[str] = []
            for ticker in symbols:
                df = _flatten_symbol(raw, ticker)
                if df is None:
                    missing.append(ticker)
                else:
                    out[ticker] = df
            return out, missing
        except Exception as exc:  # pragma: no cover - network dependent
            last_error = exc
            time.sleep(2 ** attempt)
    raise RuntimeError(f"yfinance download failed after {retries} attempts: {last_error}")


def _slot_key(index: pd.DatetimeIndex) -> pd.Series:
    # Minutes from 09:30; robust to 5m and 1h bars.
    mins = (index.hour * 60 + index.minute) - (9 * 60 + 30)
    return pd.Series(mins, index=index, dtype=float)


def causal_slot_stats(series: pd.Series, slots: pd.Series, window: int = 20, min_periods: int = 8) -> tuple[pd.Series, pd.Series, pd.Series]:
    """Causal same-time-of-day mean/std/median using prior observations only."""
    mean = pd.Series(index=series.index, dtype=float)
    std = pd.Series(index=series.index, dtype=float)
    median = pd.Series(index=series.index, dtype=float)
    for slot in sorted(pd.unique(slots.dropna())):
        mask = slots == slot
        s = series.loc[mask]
        mean.loc[mask] = s.rolling(window, min_periods=min_periods).mean().shift(1)
        std.loc[mask] = s.rolling(window, min_periods=min_periods).std(ddof=1).shift(1)
        median.loc[mask] = s.rolling(window, min_periods=min_periods).median().shift(1)
    return mean, std.replace(0.0, np.nan), median


def _daily_levels(df: pd.DataFrame) -> pd.DataFrame:
    tmp = df.copy()
    tmp["session"] = pd.Index(tmp.index.date)
    typical = (tmp["high"] + tmp["low"] + tmp["close"]) / 3.0
    tmp["pv"] = typical * tmp["volume"]
    daily = tmp.groupby("session", sort=True).agg(
        day_high=("high", "max"), day_low=("low", "min"), day_close=("close", "last"),
        day_volume=("volume", "sum"), pv=("pv", "sum"),
    )
    daily["day_vwap"] = daily["pv"] / daily["day_volume"].replace(0, np.nan)
    daily["prev_high"] = daily["day_high"].shift(1)
    daily["prev_low"] = daily["day_low"].shift(1)
    daily["prev_close"] = daily["day_close"].shift(1)
    daily["prev_vwap"] = daily["day_vwap"].shift(1)
    daily["high_5d"] = daily["day_high"].rolling(5, min_periods=3).max().shift(1)
    daily["low_5d"] = daily["day_low"].rolling(5, min_periods=3).min().shift(1)
    daily["high_20d"] = daily["day_high"].rolling(20, min_periods=8).max().shift(1)
    daily["low_20d"] = daily["day_low"].rolling(20, min_periods=8).min().shift(1)
    return daily


def _row_barrier_geometry(row: pd.Series) -> tuple[float, float, float]:
    """Return support distance ATR, resistance distance ATR, and directional air-pocket ATR."""
    close = float(row["close"])
    atr = float(row["atr"]) if pd.notna(row["atr"]) else math.nan
    if not np.isfinite(atr) or atr <= 0:
        return math.nan, math.nan, math.nan

    supports = [row.get("prev_low"), row.get("low_5d"), row.get("low_20d"), row.get("prev_vwap")]
    resistances = [row.get("prev_high"), row.get("high_5d"), row.get("high_20d"), row.get("prev_vwap")]
    supports = sorted({float(x) for x in supports if pd.notna(x) and np.isfinite(float(x))}, reverse=True)
    resistances = sorted({float(x) for x in resistances if pd.notna(x) and np.isfinite(float(x))})
    sdist = min((abs(close - x) / atr for x in supports), default=math.nan)
    rdist = min((abs(close - x) / atr for x in resistances), default=math.nan)

    direction = float(row.get("direction", 0.0))
    levels = supports if direction < 0 else resistances
    if not levels:
        return sdist, rdist, math.nan
    nearest = min(levels, key=lambda x: abs(close - x))
    if direction < 0:
        beyond = [x for x in levels if x < nearest - 1e-9]
        next_level = max(beyond) if beyond else None
        gap = (nearest - next_level) / atr if next_level is not None else math.nan
    else:
        beyond = [x for x in levels if x > nearest + 1e-9]
        next_level = min(beyond) if beyond else None
        gap = (next_level - nearest) / atr if next_level is not None else math.nan
    return sdist, rdist, gap


def build_features(ticker: str, df: pd.DataFrame, factor_returns: pd.Series | None = None) -> pd.DataFrame:
    x = df.copy()
    x["ticker"] = ticker
    x["session"] = pd.Index(x.index.date)
    x["slot"] = _slot_key(x.index).values
    prev_close = x["close"].shift(1)
    x["ret"] = np.log(x["close"] / prev_close)
    tr = pd.concat([
        x["high"] - x["low"],
        (x["high"] - prev_close).abs(),
        (x["low"] - prev_close).abs(),
    ], axis=1).max(axis=1)
    x["atr"] = tr.rolling(14, min_periods=10).mean().shift(1)
    x["atr_pct"] = x["atr"] / prev_close

    bar_range = (x["high"] - x["low"]).replace(0, np.nan)
    body = ((x["close"] - x["open"]) / bar_range).clip(-1, 1).fillna(0.0)
    clv = ((2.0 * x["close"] - x["high"] - x["low"]) / bar_range).clip(-1, 1).fillna(0.0)
    x["directional_intensity"] = (0.5 * body + 0.5 * clv).clip(-1, 1)
    x["dollar_volume"] = x["close"] * x["volume"]
    x["pressure"] = x["directional_intensity"] * x["dollar_volume"]
    x["direction"] = np.sign(x["pressure"])

    pmean, pstd, _ = causal_slot_stats(x["pressure"], x["slot"])
    x["z_pressure"] = (x["pressure"] - pmean) / pstd
    _, _, dvmed = causal_slot_stats(x["dollar_volume"], x["slot"])
    x["rel_dollar_volume"] = x["dollar_volume"] / dvmed.replace(0, np.nan)

    # Bar-level impact/fragility proxy: absolute return per unit of normalised dollar volume.
    # True OFI/depth impact requires TAQ/NBBO and is explicitly outside this proxy test.
    x["impact_raw"] = x["ret"].abs() / (x["rel_dollar_volume"].abs() + 0.05)
    imean, istd, _ = causal_slot_stats(np.log1p(x["impact_raw"] * 1e4), x["slot"])
    x["z_impact"] = (np.log1p(x["impact_raw"] * 1e4) - imean) / istd

    signed_abs = x["pressure"].abs()
    x["persistence"] = (
        x["direction"] * x["pressure"].rolling(3, min_periods=2).sum()
        / (signed_abs.rolling(3, min_periods=2).sum() + EPS)
    ).clip(-1, 1)
    x["ret_3"] = np.log(x["close"] / x["close"].shift(3))

    daily = _daily_levels(x)
    for col in ["prev_high", "prev_low", "prev_close", "prev_vwap", "high_5d", "low_5d", "high_20d", "low_20d"]:
        mp = daily[col].to_dict()
        x[col] = x["session"].map(mp)

    geom = x.apply(_row_barrier_geometry, axis=1, result_type="expand")
    geom.columns = ["support_dist_atr", "resistance_dist_atr", "air_pocket_atr"]
    x = pd.concat([x, geom], axis=1)
    x["barrier_dist_atr"] = np.where(x["direction"] < 0, x["support_dist_atr"], x["resistance_dist_atr"])

    if factor_returns is not None and not factor_returns.empty:
        q = factor_returns.reindex(x.index)
        cov = x["ret"].rolling(200, min_periods=80).cov(q).shift(1)
        var = q.rolling(200, min_periods=80).var().shift(1)
        beta = cov / var.replace(0, np.nan)
        q3 = q.rolling(3, min_periods=3).sum()
        x["factor_beta"] = beta
        x["residual_ret_3"] = x["ret_3"] - beta * q3
    else:
        x["factor_beta"] = np.nan
        x["residual_ret_3"] = np.nan

    return x


def _cooldown_select(mask: pd.Series, cooldown: int) -> list[int]:
    positions = np.flatnonzero(mask.fillna(False).to_numpy())
    out: list[int] = []
    last = -10**9
    for p in positions:
        if p - last > cooldown:
            out.append(int(p))
            last = int(p)
    return out


def _first_barrier_hit(x: pd.DataFrame, pos: int, direction: int, cfg: StudyConfig) -> tuple[int | None, str]:
    if pos + 1 >= len(x):
        return None, "timeout"
    entry = float(x["open"].iloc[pos + 1])
    atr = float(x["atr"].iloc[pos])
    if not np.isfinite(entry) or not np.isfinite(atr) or atr <= 0:
        return None, "timeout"
    tgt = cfg.cascade_target_atr * atr
    stop = cfg.cascade_stop_atr * atr
    end = min(len(x), pos + 1 + cfg.cascade_horizon)
    for j in range(pos + 1, end):
        hi = float(x["high"].iloc[j]); lo = float(x["low"].iloc[j])
        if direction > 0:
            fav = hi - entry >= tgt
            adv = entry - lo >= stop
        else:
            fav = entry - lo >= tgt
            adv = hi - entry >= stop
        if fav and adv:
            return None, "ambiguous"
        if fav:
            return j, "target"
        if adv:
            return j, "stop"
    return None, "timeout"


def _fade_after_hit(x: pd.DataFrame, hit_pos: int, direction: int, atr: float, cfg: StudyConfig) -> tuple[float | None, int | None]:
    anchor = float(x["close"].iloc[hit_pos])
    if not np.isfinite(anchor) or not np.isfinite(atr) or atr <= 0:
        return None, None
    end = min(len(x), hit_pos + 1 + cfg.fade_horizon)
    target = cfg.fade_target_atr * atr
    hit = 0
    for j in range(hit_pos + 1, end):
        if direction < 0 and float(x["high"].iloc[j]) - anchor >= target:
            hit = 1; break
        if direction > 0 and anchor - float(x["low"].iloc[j]) >= target:
            hit = 1; break
    final_pos = min(len(x) - 1, hit_pos + cfg.fade_horizon)
    # Positive means reversal opposite the original cascade direction.
    fade_ret = -direction * (float(x["close"].iloc[final_pos]) / anchor - 1.0)
    return fade_ret, hit


def extract_events(ticker: str, x: pd.DataFrame, cfg: StudyConfig) -> pd.DataFrame:
    valid = (
        x["z_pressure"].notna() & x["z_impact"].notna() & x["barrier_dist_atr"].notna()
        & x["atr"].notna() & (x["direction"] != 0)
    )
    shock = valid & (x["z_pressure"].abs() >= cfg.pressure_z) & (x["z_impact"] >= cfg.impact_z) & (x["persistence"] >= cfg.persistence)
    near = x["barrier_dist_atr"] <= cfg.barrier_atr
    far = x["barrier_dist_atr"] >= cfg.far_barrier_atr
    masks = {
        "A_shock_near_barrier": shock & near,
        "B_shock_far_barrier": shock & far,
        "C_barrier_low_pressure": valid & near & (x["z_pressure"].abs() < 1.0),
        "D_pressure_only": valid & (x["z_pressure"].abs() >= cfg.pressure_z) & (x["z_impact"] < 0.5),
    }
    records: list[dict[str, Any]] = []
    for group, mask in masks.items():
        for pos in _cooldown_select(mask, cfg.cooldown_bars):
            direction = int(np.sign(x["direction"].iloc[pos]))
            if direction == 0:
                continue
            rec: dict[str, Any] = {
                "ticker": ticker, "group": group, "pos": pos,
                "timestamp": x.index[pos].isoformat(), "session": str(x["session"].iloc[pos]),
                "direction": direction,
                "z_pressure": float(x["z_pressure"].iloc[pos]),
                "z_impact": float(x["z_impact"].iloc[pos]),
                "persistence": float(x["persistence"].iloc[pos]),
                "barrier_dist_atr": float(x["barrier_dist_atr"].iloc[pos]),
                "air_pocket_atr": float(x["air_pocket_atr"].iloc[pos]) if pd.notna(x["air_pocket_atr"].iloc[pos]) else None,
                "ret_3": float(x["ret_3"].iloc[pos]) if pd.notna(x["ret_3"].iloc[pos]) else None,
                "residual_ret_3": float(x["residual_ret_3"].iloc[pos]) if pd.notna(x["residual_ret_3"].iloc[pos]) else None,
                "atr": float(x["atr"].iloc[pos]),
                "close_event": float(x["close"].iloc[pos]),
                "slot": float(x["slot"].iloc[pos]),
            }
            for h in cfg.horizon_bars:
                exit_pos = pos + h
                if pos + 1 < len(x) and exit_pos < len(x):
                    entry = float(x["open"].iloc[pos + 1])
                    exit_px = float(x["close"].iloc[exit_pos])
                    gross = direction * (exit_px / entry - 1.0)
                    rec[f"gross_h{h}"] = gross
                    rec[f"net_h{h}"] = gross - cfg.round_trip_cost_bps / 10000.0
                    rec[f"net2x_h{h}"] = gross - 2.0 * cfg.round_trip_cost_bps / 10000.0
                else:
                    rec[f"gross_h{h}"] = rec[f"net_h{h}"] = rec[f"net2x_h{h}"] = None
                # One additional bar of decision latency, preserving the same holding length.
                if pos + 2 < len(x) and pos + h + 1 < len(x):
                    entry_lag = float(x["open"].iloc[pos + 2])
                    exit_lag = float(x["close"].iloc[pos + h + 1])
                    rec[f"net_lag1_h{h}"] = direction * (exit_lag / entry_lag - 1.0) - cfg.round_trip_cost_bps / 10000.0
                else:
                    rec[f"net_lag1_h{h}"] = None

            hit_pos, status = _first_barrier_hit(x, pos, direction, cfg)
            rec["cascade_status"] = status
            rec["cascade_hit"] = 1 if status == "target" else (0 if status == "stop" else None)
            if status == "target" and hit_pos is not None:
                fade_ret, fade_hit = _fade_after_hit(x, hit_pos, direction, float(x["atr"].iloc[pos]), cfg)
                rec["fade_return"] = fade_ret
                rec["fade_hit"] = fade_hit
            else:
                rec["fade_return"] = None
                rec["fade_hit"] = None
            records.append(rec)
    return pd.DataFrame(records)


def greedy_match(events: pd.DataFrame, horizon: int) -> pd.DataFrame:
    a = events[events["group"] == "A_shock_near_barrier"].copy()
    b = events[events["group"] == "B_shock_far_barrier"].copy()
    if a.empty or b.empty:
        return pd.DataFrame()
    used: set[int] = set()
    pairs: list[dict[str, Any]] = []
    for ai, row in a.sort_values("timestamp").iterrows():
        pool = b[(b["direction"] == row["direction"]) & (b["session"] != row["session"])].copy()
        same = pool[pool["ticker"] == row["ticker"]]
        if len(same) >= 2:
            pool = same
        pool = pool[~pool.index.isin(used)]
        if pool.empty:
            continue
        # Match on shock magnitude, impact, persistence, recent return and time-of-day.
        ret0 = 0.0 if row["ret_3"] is None or pd.isna(row["ret_3"]) else float(row["ret_3"])
        dist = (
            (pool["z_pressure"].abs() - abs(float(row["z_pressure"]))) ** 2
            + (pool["z_impact"] - float(row["z_impact"])) ** 2
            + 2.0 * (pool["persistence"] - float(row["persistence"])) ** 2
            + 4000.0 * (pool["ret_3"].fillna(0.0) - ret0) ** 2
            + 0.0004 * (pool["slot"] - float(row["slot"])) ** 2
        )
        bi = int(dist.idxmin())
        used.add(bi)
        ctrl = b.loc[bi]
        av = row.get(f"net_h{horizon}"); bv = ctrl.get(f"net_h{horizon}")
        if pd.isna(av) or pd.isna(bv):
            continue
        pairs.append({
            "a_index": int(ai), "b_index": bi, "ticker": row["ticker"],
            "session": row["session"], "direction": int(row["direction"]),
            "a_net": float(av), "b_net": float(bv), "diff": float(av - bv),
        })
    return pd.DataFrame(pairs)


def cluster_bootstrap(values: np.ndarray, clusters: np.ndarray, n_boot: int = 2500, seed: int = SEED) -> dict[str, float | None]:
    values = np.asarray(values, dtype=float)
    clusters = np.asarray(clusters, dtype=object)
    mask = np.isfinite(values)
    values = values[mask]; clusters = clusters[mask]
    if len(values) < 8:
        return {"mean": float(np.nanmean(values)) if len(values) else None, "ci_low": None, "ci_high": None, "p_one_sided": None}
    keys = np.unique(clusters)
    rng = np.random.default_rng(seed)
    draws = np.empty(n_boot, dtype=float)
    locs = {k: np.flatnonzero(clusters == k) for k in keys}
    for i in range(n_boot):
        sampled = rng.choice(keys, size=len(keys), replace=True)
        idx = np.concatenate([locs[k] for k in sampled])
        draws[i] = np.mean(values[idx])
    return {
        "mean": float(np.mean(values)),
        "ci_low": float(np.quantile(draws, 0.025)),
        "ci_high": float(np.quantile(draws, 0.975)),
        "p_one_sided": float((np.sum(draws <= 0.0) + 1) / (len(draws) + 1)),
    }


def wilson(successes: int, n: int, z: float = 1.96) -> tuple[float | None, float | None]:
    if n <= 0:
        return None, None
    p = successes / n
    den = 1 + z * z / n
    center = (p + z * z / (2*n)) / den
    half = z * math.sqrt((p*(1-p)/n) + z*z/(4*n*n)) / den
    return center - half, center + half


def summarise_group(events: pd.DataFrame, group: str, cfg: StudyConfig) -> dict[str, Any]:
    g = events[events["group"] == group].copy()
    out: dict[str, Any] = {"n": int(len(g)), "tickers": int(g["ticker"].nunique()) if not g.empty else 0}
    if g.empty:
        return out
    out["downside_n"] = int((g["direction"] < 0).sum())
    for h in cfg.horizon_bars:
        vals = g[f"net_h{h}"].dropna().astype(float)
        out[f"net_h{h}_mean"] = float(vals.mean()) if len(vals) else None
        out[f"net_h{h}_win_rate"] = float((vals > 0).mean()) if len(vals) else None
        out[f"net2x_h{h}_mean"] = float(g[f"net2x_h{h}"].dropna().astype(float).mean()) if g[f"net2x_h{h}"].notna().any() else None
        out[f"net_lag1_h{h}_mean"] = float(g[f"net_lag1_h{h}"].dropna().astype(float).mean()) if g[f"net_lag1_h{h}"].notna().any() else None
    resolved = g[g["cascade_hit"].notna()]
    if len(resolved):
        succ = int(resolved["cascade_hit"].sum())
        lo, hi = wilson(succ, len(resolved))
        out["cascade_resolved_n"] = int(len(resolved))
        out["cascade_hit_rate"] = float(succ / len(resolved))
        out["cascade_hit_ci_low"] = lo; out["cascade_hit_ci_high"] = hi
    fades = g[g["fade_hit"].notna()]
    if len(fades):
        fsucc = int(fades["fade_hit"].sum())
        lo, hi = wilson(fsucc, len(fades))
        out["fade_n"] = int(len(fades))
        out["fade_hit_rate"] = float(fsucc / len(fades))
        out["fade_hit_ci_low"] = lo; out["fade_hit_ci_high"] = hi
        out["fade_return_mean"] = float(fades["fade_return"].astype(float).mean())
    return out


def sensitivity(features: dict[str, pd.DataFrame], cfg: StudyConfig, horizon: int) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for pz in (2.0, 2.5, 3.0):
        for bd in (0.25, 0.50, 0.75):
            vals: list[float] = []
            n = 0
            for ticker, x in features.items():
                if ticker in EVENT_SYMBOLS_EXCLUDE:
                    continue
                valid = x["z_pressure"].notna() & x["z_impact"].notna() & x["barrier_dist_atr"].notna() & (x["direction"] != 0)
                mask = valid & (x["z_pressure"].abs() >= pz) & (x["z_impact"] >= cfg.impact_z) & (x["persistence"] >= cfg.persistence) & (x["barrier_dist_atr"] <= bd)
                for pos in _cooldown_select(mask, cfg.cooldown_bars):
                    if pos + 1 < len(x) and pos + horizon < len(x):
                        d = int(np.sign(x["direction"].iloc[pos]))
                        gross = d * (float(x["close"].iloc[pos+horizon]) / float(x["open"].iloc[pos+1]) - 1.0)
                        vals.append(gross - cfg.round_trip_cost_bps/10000.0); n += 1
            rows.append({"pressure_z": pz, "barrier_atr": bd, "n": n, "net_mean": float(np.mean(vals)) if vals else None})
    return rows


def run_study(symbols: list[str], cfg: StudyConfig) -> dict[str, Any]:
    data, missing = download_intraday(symbols, cfg.period, cfg.interval)
    if "QQQ" not in data:
        raise RuntimeError("QQQ factor data unavailable; cannot run comparable study")
    factor = np.log(data["QQQ"]["close"] / data["QQQ"]["close"].shift(1))
    features: dict[str, pd.DataFrame] = {}
    event_frames: list[pd.DataFrame] = []
    for ticker, df in data.items():
        f = build_features(ticker, df, factor_returns=factor if ticker != "QQQ" else None)
        features[ticker] = f
        if ticker not in EVENT_SYMBOLS_EXCLUDE:
            ev = extract_events(ticker, f, cfg)
            if not ev.empty:
                event_frames.append(ev)
    events = pd.concat(event_frames, ignore_index=True) if event_frames else pd.DataFrame()
    primary_h = cfg.horizon_bars[1] if len(cfg.horizon_bars) > 1 else cfg.horizon_bars[0]

    groups = {}
    for name in ["A_shock_near_barrier", "B_shock_far_barrier", "C_barrier_low_pressure", "D_pressure_only"]:
        groups[name] = summarise_group(events, name, cfg) if not events.empty else {"n": 0}

    pairs = greedy_match(events, primary_h) if not events.empty else pd.DataFrame()
    if not pairs.empty:
        pair_boot = cluster_bootstrap(pairs["diff"].to_numpy(), (pairs["ticker"] + "|" + pairs["session"]).to_numpy())
    else:
        pair_boot = {"mean": None, "ci_low": None, "ci_high": None, "p_one_sided": None}

    a = events[events["group"] == "A_shock_near_barrier"] if not events.empty else pd.DataFrame()
    if not a.empty:
        a_boot = cluster_bootstrap(a[f"net_h{primary_h}"].to_numpy(dtype=float), (a["ticker"] + "|" + a["session"]).to_numpy())
    else:
        a_boot = {"mean": None, "ci_low": None, "ci_high": None, "p_one_sided": None}

    sens = sensitivity(features, cfg, primary_h)
    result = {
        "config": cfg.__dict__,
        "coverage": {
            "requested_symbols": symbols,
            "available_symbols": sorted(data.keys()),
            "missing_symbols": missing,
            "event_symbols": sorted([s for s in data if s not in EVENT_SYMBOLS_EXCLUDE]),
            "rows": {s: int(len(df)) for s, df in data.items()},
        },
        "groups": groups,
        "matched_pairs": {"n": int(len(pairs)), "bootstrap_diff": pair_boot},
        "primary_group_bootstrap": a_boot,
        "sensitivity": sens,
    }
    if not events.empty:
        result["event_count_total"] = int(len(events))
        result["events_csv_records"] = events.replace({np.nan: None}).to_dict(orient="records")
    else:
        result["event_count_total"] = 0
        result["events_csv_records"] = []
    return result


def _fmt_pct(x: Any) -> str:
    if x is None or (isinstance(x, float) and not np.isfinite(x)):
        return "n/a"
    return f"{100*float(x):.3f}%"


def verdict(results: dict[str, Any]) -> dict[str, Any]:
    r5 = results.get("5m", {})
    cfg = r5.get("config", {})
    hs = cfg.get("horizon_bars", [1,3,6])
    h = hs[1] if len(hs) > 1 else hs[0]
    a = r5.get("groups", {}).get("A_shock_near_barrier", {})
    pair = r5.get("matched_pairs", {}).get("bootstrap_diff", {})
    supported = bool(
        a.get("n", 0) >= 60
        and (a.get(f"net_h{h}_mean") or -1) > 0
        and (a.get(f"net2x_h{h}_mean") or -1) > 0
        and (a.get(f"net_lag1_h{h}_mean") or -1) > 0
        and pair.get("ci_low") is not None and pair.get("ci_low") > 0
    )
    robust_1h = False
    if "1h" in results:
        c1 = results["1h"]["config"]; h1 = c1["horizon_bars"][1]
        a1 = results["1h"]["groups"].get("A_shock_near_barrier", {})
        robust_1h = bool(a1.get("n", 0) >= 40 and (a1.get(f"net_h{h1}_mean") or -1) > 0)
    return {
        "bar_level_proxy_supported": supported,
        "cross_horizon_robustness": robust_1h,
        "full_microstructure_claim_validated": False,
        "live_capital_ready": False,
        "reason": (
            "Even a positive OHLCV proxy result cannot validate true OFI/depth, trader intent, or dealer inventory. "
            "Promotion requires historical TAQ/NBBO or L2 plus point-in-time options inventory and a sealed live-shadow test."
        ),
    }


def write_report(results: dict[str, Any], outdir: Path) -> None:
    outdir.mkdir(parents=True, exist_ok=True)
    clean = json.loads(json.dumps(results, default=str, allow_nan=False))
    (outdir / "results.json").write_text(json.dumps(clean, indent=2))
    # Separate events for convenient downstream analysis.
    for key, study in results.items():
        if key not in CONFIGS:
            continue
        records = study.get("events_csv_records", [])
        if records:
            pd.DataFrame(records).to_csv(outdir / f"events_{key}.csv", index=False)

    v = results["verdict"]
    lines = [
        "# Liquidity + Positioning Empirical Falsification Report",
        "",
        f"**Bar-level proxy supported:** `{v['bar_level_proxy_supported']}`  ",
        f"**Cross-horizon robustness:** `{v['cross_horizon_robustness']}`  ",
        f"**Full microstructure claim validated:** `{v['full_microstructure_claim_validated']}`  ",
        f"**Live-capital ready:** `{v['live_capital_ready']}`",
        "",
        "> This test uses OHLCV proxies. It does not observe true order-flow imbalance, NBBO depth, queue replenishment, or dealer inventory.",
        "",
    ]
    for key in ["5m", "1h"]:
        if key not in results:
            continue
        r = results[key]; cfg = r["config"]; h = cfg["horizon_bars"][1]
        a = r["groups"]["A_shock_near_barrier"]; b = r["groups"]["B_shock_far_barrier"]
        pair = r["matched_pairs"]["bootstrap_diff"]
        lines += [
            f"## {key} study ({cfg['period']})",
            "",
            f"Available symbols: {len(r['coverage']['available_symbols'])}; missing: {', '.join(r['coverage']['missing_symbols']) or 'none'}.",
            f"Primary shock-near-barrier events: **{a.get('n',0)}**; shock-far-barrier controls: **{b.get('n',0)}**.",
            "",
            f"Primary next-{h}-bar net expectancy (10 bp RT cost): **{_fmt_pct(a.get(f'net_h{h}_mean'))}**.",
            f"Same events at 2x costs: **{_fmt_pct(a.get(f'net2x_h{h}_mean'))}**.",
            f"Same events with +1 bar decision latency: **{_fmt_pct(a.get(f'net_lag1_h{h}_mean'))}**.",
            f"Cascade hit rate among resolved events: **{_fmt_pct(a.get('cascade_hit_rate'))}**.",
            f"Fade hit rate after confirmed cascades: **{_fmt_pct(a.get('fade_hit_rate'))}**.",
            "",
            f"Matched near-vs-far barrier difference: **{_fmt_pct(pair.get('mean'))}**; 95% cluster-bootstrap CI **[{_fmt_pct(pair.get('ci_low'))}, {_fmt_pct(pair.get('ci_high'))}]**, one-sided bootstrap p={pair.get('p_one_sided')}.",
            "",
        ]
    lines += [
        "## Interpretation",
        "",
        v["reason"],
        "",
        "The correct promotion rule is asymmetric: a negative result rejects the proposed bar-level implementation; a positive result only justifies acquiring/replaying higher-resolution TAQ/NBBO or L2 data for the exact microstructure test.",
    ]
    (outdir / "REPORT.md").write_text("\n".join(lines))


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--output-dir", default="artifacts/liquidity_positioning")
    p.add_argument("--symbols", nargs="*", default=DEFAULT_SYMBOLS)
    p.add_argument("--skip-1h", action="store_true")
    args = p.parse_args(argv)

    results: dict[str, Any] = {}
    results["5m"] = run_study(args.symbols, CONFIGS["5m"])
    if not args.skip_1h:
        results["1h"] = run_study(args.symbols, CONFIGS["1h"])
    results["verdict"] = verdict(results)
    write_report(results, Path(args.output_dir))
    print(json.dumps({
        "verdict": results["verdict"],
        "5m_A": results["5m"]["groups"]["A_shock_near_barrier"],
        "5m_pairs": results["5m"]["matched_pairs"],
        "1h_A": results.get("1h", {}).get("groups", {}).get("A_shock_near_barrier"),
    }, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
