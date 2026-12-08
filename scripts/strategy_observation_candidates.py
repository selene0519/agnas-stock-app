"""Closed-session observation candidates for prospective paper comparison."""
from __future__ import annotations

from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from statistics import fmean, pstdev
from zoneinfo import ZoneInfo

if __package__:
    from . import audit_strategy_oos_returns as replay
else:
    import audit_strategy_oos_returns as replay


CALENDARS = {"kr": ("XKRX", "Asia/Seoul"), "us": ("NYSE", "America/New_York")}
LOOKBACK = {"short": 5, "swing": 20, "mid": 60, "long": 126}
ATR_MULTIPLIER = {"short": 1.2, "swing": 1.5, "mid": 2.0, "long": 3.0}
RISK_STYLE = {"conservative": (.85, 2.0), "balanced": (1.0, 2.2), "aggressive": (1.15, 2.5)}
RESEARCH_VERSION = "closed-session-observations-v1"
TOP_PER_STRATEGY = 3


@lru_cache(maxsize=16)
def _sessions(market, local_day) -> tuple[tuple[str, datetime, datetime], ...]:
    import pandas_market_calendars as calendars

    exchange, _zone = CALENDARS[market]
    schedule = calendars.get_calendar(exchange).schedule(
        start_date=local_day - timedelta(days=15), end_date=local_day + timedelta(days=15),
    )
    return tuple((row.Index.date().isoformat(), row.market_open.to_pydatetime(), row.market_close.to_pydatetime())
                 for row in schedule.itertuples())


def completed_session(market: str, now: datetime, *, before_next_open: bool = False) -> str | None:
    zone = ZoneInfo(CALENDARS[market][1])
    rows = _sessions(market, now.astimezone(zone).date())
    for previous, following in reversed(list(zip(rows, rows[1:]))):
        if previous[2] <= now:
            return previous[0] if not before_next_open or now < following[1] else None
    return None


def seal_session(market: str, now: datetime) -> str | None:
    """Match a completed exchange session before its successor opens."""
    return completed_session(market, now, before_next_open=True)


def _universe(root: Path, market: str) -> dict[str, str]:
    rows = (replay._read_csv(root / f"candidate_universe_{market}.csv")
            or replay._read_csv(root / "data" / f"candidate_universe_{market}.csv"))
    names = {}
    for row in rows:
        symbol = (row.get("symbol") or "").strip().upper()
        if not symbol or not symbol.replace("-", "").replace(".", "").isalnum():
            continue
        if any(kind in (row.get("type") or "").upper() for kind in ("ETF", "ETN", "INDEX")):
            continue
        names[symbol] = row.get("name") or symbol
    return names


def candidates(root: Path, market: str, basis: str, regime: str) -> list[dict]:
    """Rank observation setups using aligned bars available at the signal close."""
    benchmark = replay._bars(root, market, replay.BENCHMARKS[market])
    days = [day for day in benchmark if day <= basis]
    if not days or days[-1] != basis or regime not in {"BEAR", "SIDE", "BULL"}:
        return []
    ranked: dict[tuple[str, str], list[dict]] = {
        (mode, horizon): [] for mode in replay.MODES for horizon in LOOKBACK
    }
    for symbol, name in _universe(root, market).items():
        if symbol == replay.BENCHMARKS[market]:
            continue
        bars = replay._bars(root, market, symbol)
        for horizon, lookback in LOOKBACK.items():
            required = max(21, lookback + 1)
            window = days[-required:]
            if len(window) != required or any(day not in bars for day in window):
                continue
            closes = [bars[day].close for day in window]
            close, last = closes[-1], bars[basis]
            own = close / closes[-1 - lookback] - 1
            relative = own - (benchmark[basis].close / benchmark[window[-1 - lookback]].close - 1)
            local_returns = [closes[i] / closes[i-1] - 1 for i in range(len(closes) - 20, len(closes))]
            volatility = pstdev(local_returns)
            rebound = close > max(last.opening, closes[-2], closes[-6], fmean(closes[-5:]))
            if horizon == "long" and not close > fmean(closes[-60:]) > fmean(closes[-120:]):
                continue
            if own > 0 and relative > 0:
                setup = "상승·지수 대비 상대강세"
            elif regime == "BEAR" and horizon != "long" and relative > 0 and rebound:
                setup = "약세장 상대 방어·5일 회복"
            else:
                continue
            atr = fmean(max(bars[day].high - bars[day].low, abs(bars[day].high - previous),
                            abs(bars[day].low - previous))
                        for day, previous in zip(window[-14:], closes[-15:-1]))
            reason = f"{setup} · {lookback}거래일 수익 {own:+.1%} · 지수 대비 {relative * 100:+.1f}%p"
            if horizon == "long":
                reason += " · 60·120일 추세 확인"
            for mode, (risk_scale, reward) in RISK_STYLE.items():
                risk = ATR_MULTIPLIER[horizon] * risk_scale * atr
                if not 0 < risk < close:
                    continue
                score = 100 * (relative + {"conservative": -2 * volatility, "balanced": own / 2,
                                           "aggressive": own + local_returns[-1]}[mode])
                signal = replay.Signal(market, symbol, mode, horizon, basis, close, close - risk,
                                       close + reward * risk, score, "OBSERVE",
                                       max(bars[day].high for day in window[-21:-1]))
                ranked[mode, horizon].append({"signal": signal, "name": name, "reason": reason,
                                              "regime": regime, "setup": setup})
    return [row for rows in ranked.values()
            for row in sorted(rows, key=lambda row: (-row["signal"].score, row["signal"].symbol))[:TOP_PER_STRATEGY]]
