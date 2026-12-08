"""Chronological, capital-constrained replay of recorded recommendation levels.

Run against a checkout containing the prediction ledger and daily OHLCV. This
research report does not change recommendations or count replayed trades as live.
"""
from __future__ import annotations

import argparse
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
import csv
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from hashlib import sha256
import json
import math
from pathlib import Path
from statistics import fmean

if __package__:
    from .kr_close_paths import close_path
else:
    from kr_close_paths import close_path

ROOT = Path(__file__).resolve().parents[1]
MODES = ("conservative", "balanced", "aggressive")
# Entry deadline and holding window match the production paper journal.
CORE_WINDOWS = {"short": (3, 5), "swing": (5, 20), "mid": (10, 60)}
WINDOWS = {**CORE_WINDOWS, "long": (20, 126)}
BENCHMARKS = {"kr": "KOSPI", "us": "SPY"}
SELL_FEE = {"kr": .0021, "us": .0010}
SLIPPAGE = .001
MIN_TRADES = 15
MIN_SIGNAL_DATES = 10
MAX_DRAWDOWN_PCT = 8.0


@dataclass(frozen=True)
class Policy:
    key: str
    max_exposure: float
    risk_per_trade: float | None = None
    bear_rule: str = "allow"
    stop_multiplier: float = 1.0
    entry_confirmation: bool = False
    protect_after_r: float | None = None


POLICIES = (
    Policy("baseline", 1.0),
    Policy("risk_cap", .40, .005),
    Policy("bear_cash", .40, .005, "cash"),
    Policy("bear_relative_strength", .40, .005, "relative_strength"),
    Policy("risk_cap_tighter_stop", .40, .005, stop_multiplier=.75),
)
FORWARD_BASELINE = Policy("same_risk_original_levels", .40, .005)
FORWARD_CHALLENGERS = {
    "kr": Policy("confirmed_reclaim_entry", .40, .005, entry_confirmation=True),
    "us": Policy("protect_cost_at_one_r", .40, .005, protect_after_r=1.0),
}
RECLAIM_MAX_CHASE = {"conservative": .01, "balanced": .015, "aggressive": .02}
ENTRY_METHODS = ("NEXT_OPEN", "NEXT_CLOSE", "LIMIT_TOUCH", "BREAKOUT_CONFIRM_CLOSE", "PULLBACK_RECLAIM")


@dataclass(frozen=True)
class Bar:
    opening: float
    high: float
    low: float
    close: float


@dataclass(frozen=True)
class Signal:
    market: str
    symbol: str
    mode: str
    horizon: str
    day: str
    entry: float
    stop: float
    target: float
    score: float | None
    entry_method: str = "LIMIT_TOUCH"
    breakout_trigger: float | None = None


@dataclass(frozen=True)
class Trade:
    signal: Signal
    fill_day: str
    exit_day: str
    entry_cost: float
    net_return: float
    planned_risk: float
    fill_timing: str = "OPEN"


def _number(value: str | None) -> float | None:
    try:
        number = float(str(value or "").replace(",", ""))
        return number if math.isfinite(number) else None
    except ValueError:
        return None


def _day(value: str | None) -> str:
    try:
        return datetime.strptime(str(value or "")[:10], "%Y-%m-%d").date().isoformat()
    except ValueError:
        return ""


def _read_csv(path: Path) -> list[dict[str, str]]:
    if not path.is_file():
        return []
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def _load_signals(path: Path) -> tuple[list[Signal], Counter]:
    rows = _read_csv(path)
    signals = {}
    excluded = Counter()
    for row in rows:
        market, mode, horizon = (str(row.get(key) or "").strip().lower() for key in ("market", "mode", "horizon"))
        symbol = str(row.get("symbol") or "").strip().upper()
        day = _day(row.get("createdAt"))
        if market not in BENCHMARKS or mode not in MODES or horizon not in WINDOWS:
            excluded["scope"] += 1
            continue
        entry, stop, target = (_number(row.get(field)) for field in ("entryPrice", "stopPrice", "targetPrice"))
        if (not day or not symbol or not symbol.replace(".", "").replace("-", "").isalnum()
                or not (entry and stop and target and 0 < stop < entry < target)):
            excluded["invalid_signal"] += 1
            continue
        key = market, mode, horizon, symbol, day
        if key in signals:
            excluded["duplicate"] += 1
            continue
        signals[key] = Signal(market, symbol, mode, horizon, day, entry, stop, target, _number(row.get("finalScore")))
    return list(signals.values()), excluded


@lru_cache(maxsize=256)
def _bars(root: Path, market: str, symbol: str) -> dict[str, Bar]:
    bars = {}
    path = root / "data" / "market" / "ohlcv" / f"{market}_{symbol}_daily.csv"
    for row in _read_csv(close_path(path)):
        day = _day(row.get("date") or row.get("Date"))
        opening, high, low, close = (_number(row.get(key) or row.get(key.title())) for key in ("open", "high", "low", "close"))
        if day and opening and high and low and close and 0 < low <= min(opening, close) <= max(opening, close) <= high:
            bars[day] = Bar(opening, high, low, close)
    return dict(sorted(bars.items()))


def _prior_trend(bars: dict[str, Bar], days: list[str], signal_day: str) -> tuple[bool, float] | None:
    end = bisect_left(days, signal_day)
    if end < 21:
        return None
    closes = [bars[day].close for day in days[end - 21:end]]
    momentum = closes[-1] / closes[0] - 1
    return closes[-1] < fmean(closes[1:]) and momentum < 0, momentum


def _select_entry(signal: Signal, sessions: list[str], bars: dict[str, Bar], stop: float,
                  entry_days: int, confirm_limit: bool) -> tuple[int, float, str] | None:
    method = signal.entry_method
    if method == "OBSERVE" or not sessions:
        return None
    first = bars[sessions[0]]
    if method in {"NEXT_OPEN", "NEXT_CLOSE"}:
        fill = first.opening if method == "NEXT_OPEN" else first.close
        if not stop < fill < signal.target or fill > signal.entry * (1 + RECLAIM_MAX_CHASE[signal.mode]):
            return None
        return 0, fill, "OPEN" if method == "NEXT_OPEN" else "CLOSE"
    if method == "BREAKOUT_CONFIRM_CLOSE":
        trigger = signal.breakout_trigger
        if not trigger or not stop < trigger < signal.target:
            return None
        for offset, day in enumerate(sessions[:entry_days]):
            bar = bars[day]
            if bar.low <= stop:
                return None
            if bar.close >= trigger and offset + 1 < len(sessions):
                fill = bars[sessions[offset + 1]].opening
                if trigger <= fill < signal.target and fill <= trigger * (1 + RECLAIM_MAX_CHASE[signal.mode]):
                    return offset + 1, fill, "OPEN"
                return None
        return None
    if method not in {"LIMIT_TOUCH", "PULLBACK_RECLAIM"}:
        return None

    entry_confirmation = method == "PULLBACK_RECLAIM" or confirm_limit
    for offset, day in enumerate(sessions[:entry_days]):
        bar = bars[day]
        if bar.opening <= stop:
            return None  # invalidate the entry plan at the opening print
        if bar.low > signal.entry:
            continue
        if entry_confirmation:
            if bar.low <= stop:
                return None
            if bar.close < max(bar.opening, signal.entry):
                continue
            if offset + 1 >= len(sessions):
                return None
            fill = bars[sessions[offset + 1]].opening
            chase_limit = signal.entry * (1 + RECLAIM_MAX_CHASE[signal.mode])
            if not stop < fill < signal.target or fill > chase_limit:
                return None
            return offset + 1, fill, "OPEN"
        return offset, min(bar.opening, signal.entry), "OPEN" if bar.opening <= signal.entry else "INTRADAY"
    return None


def _replay(signal: Signal, sessions: list[str], bars: dict[str, Bar], stop_multiplier: float,
            slippage: float = SLIPPAGE, *, entry_confirmation: bool = False,
            protect_after_r: float | None = None) -> Trade | None:
    entry_days, hold_days = WINDOWS[signal.horizon]
    stop = signal.entry - (signal.entry - signal.stop) * stop_multiplier
    fee = SELL_FEE[signal.market]
    fill_info = _select_entry(signal, sessions, bars, stop, entry_days, entry_confirmation)
    if fill_info is None:
        return None
    fill_offset, fill, timing = fill_info
    bought = fill * (1 + slippage)
    sell_multiplier = 1 - slippage - fee
    planned_risk = 1 - stop * sell_multiplier / bought
    active_stop = stop
    cost_recovery = bought / sell_multiplier
    protect_close = bought + (bought - stop) * protect_after_r if protect_after_r is not None else None
    fill_day = sessions[fill_offset]
    # At-close entry has no exposure to the entry session's earlier high or low.
    hold_start = fill_offset + int(timing == "CLOSE")
    for i, exit_day in enumerate(sessions[hold_start:hold_start + hold_days]):
        current = bars[exit_day]
        after_entry = exit_day > fill_day
        if after_entry and current.opening <= active_stop:
            exit_price = current.opening
        elif after_entry and current.opening >= signal.target:
            exit_price = signal.target
        elif current.low <= active_stop:
            exit_price = active_stop
        elif (after_entry or timing == "OPEN") and current.high >= signal.target:
            exit_price = signal.target
        elif i + 1 == hold_days:
            exit_price = current.close
        else:
            # A closing print can change the stop only for the *next* session.
            if protect_close is not None and current.close >= max(protect_close, cost_recovery):
                if cost_recovery < signal.target:
                    active_stop = max(active_stop, cost_recovery)
            continue
        return Trade(signal, fill_day, exit_day, bought, exit_price * sell_multiplier / bought - 1,
                     planned_risk, timing)
    return None


def _simulate(root: Path, days: list[str], trades: list[Trade], policy: Policy,
              *, include_daily: bool = False) -> dict:
    entries = defaultdict(list)
    for trade in trades:
        entries[trade.fill_day].append(trade)
    cash = peak = nav = 100.0
    drawdown = gains = losses = 0.0
    worst_day = 0.0
    positions: dict[str, tuple[Trade, float, float]] = {}
    returns = []
    daily_returns = []
    signal_dates = set()
    capacity_skips = 0
    for day in days:
        held_value = sum(mark for _, _, mark in positions.values())
        nav_at_start = cash + held_value
        for trade in sorted(entries[day], key=lambda t: (
            {"OPEN": 0, "INTRADAY": 1, "CLOSE": 2}[t.fill_timing],
            t.signal.day, -(t.signal.score if t.signal.score is not None else -1), t.signal.symbol,
        )):
            if trade.signal.symbol in positions:
                capacity_skips += 1
                continue
            risk_cap = (nav_at_start * policy.risk_per_trade / trade.planned_risk
                        if policy.risk_per_trade is not None else math.inf)
            allocation = min(cash, .10 * nav_at_start, policy.max_exposure * nav_at_start - held_value, risk_cap)
            if allocation <= 1e-6:
                capacity_skips += 1
                continue
            cash -= allocation
            held_value += allocation
            positions[trade.signal.symbol] = (trade, allocation, allocation)
            signal_dates.add(trade.signal.day)
        # When entry and exit happen on the same date, exit proceeds stay unavailable
        # for new fills on that date. Open positions are marked at each day's close.
        for symbol, (trade, allocation, mark) in list(positions.items()):
            if day == trade.exit_day:
                profit = allocation * trade.net_return
                cash += allocation + profit
                gains += max(0, profit)
                losses += max(0, -profit)
                returns.append(trade.net_return)
                del positions[symbol]
            else:
                close = _bars(root, trade.signal.market, symbol)[day].close
                positions[symbol] = (trade, allocation, allocation * close / trade.entry_cost)
        nav = cash + sum(mark for _, _, mark in positions.values())
        day_return = (nav / nav_at_start - 1) * 100
        if include_daily:
            daily_returns.append(day_return)
        worst_day = min(worst_day, day_return)
        peak = max(peak, nav)
        drawdown = max(drawdown, (peak - nav) / peak * 100)
    return {
        "trades": len(returns), "signalDates": len(signal_dates), "capacitySkips": capacity_skips,
        "netReturnPct": round(nav - 100, 4), "maxDrawdownPct": round(drawdown, 4),
        "worstPortfolioDayPct": round(worst_day, 4),
        "winRatePct": round(100 * sum(ret > 0 for ret in returns) / len(returns), 2) if returns else None,
        "meanNetTradePct": round(100 * fmean(returns), 4) if returns else None,
        "worstNetTradePct": round(100 * min(returns), 4) if returns else None,
        "profitFactor": round(gains / losses, 4) if losses else None,
        **({"dailyReturnsPct": daily_returns} if include_daily else {}),
    }


def _evaluate(root: Path, signals: list[Signal], days: list[str], benchmark: dict[str, Bar],
              start: str, end: str, policy: Policy, slippage: float = SLIPPAGE,
              *, extra_maturity_sessions: int = 0, include_daily: bool = False) -> dict:
    outcomes = Counter()
    trades = []
    for signal in signals:
        if not start <= signal.day <= end:
            continue
        if signal.entry_method == "OBSERVE":
            outcomes["no_executable_entry_plan"] += 1
            continue
        first = bisect_right(days, signal.day)
        entry_days, hold_days = WINDOWS[signal.horizon]
        needs_next_session = signal.entry_method in {"NEXT_CLOSE", "BREAKOUT_CONFIRM_CLOSE", "PULLBACK_RECLAIM"}
        required = entry_days + hold_days - 1 + max(
            extra_maturity_sessions, int(policy.entry_confirmation or needs_next_session),
        )
        sessions = days[first:first + required]
        if len(sessions) < required or sessions[-1] > end:
            outcomes["outside_mature_window"] += 1
            continue
        bars = _bars(root, signal.market, signal.symbol)
        if any(day not in bars for day in sessions):
            outcomes["ohlcv_gap"] += 1
            continue
        if policy.bear_rule != "allow":
            index_trend = _prior_trend(benchmark, days, signal.day)
            if index_trend is None:
                outcomes["regime_data_gap"] += 1
                continue
            if index_trend[0]:
                own_trend = _prior_trend(bars, list(bars), signal.day) if policy.bear_rule == "relative_strength" else None
                if not own_trend or own_trend[1] <= 0 or own_trend[1] - index_trend[1] < .03:
                    outcomes["bear_filter"] += 1
                    continue
        trade = _replay(signal, sessions, bars, policy.stop_multiplier, slippage,
                        entry_confirmation=policy.entry_confirmation,
                        protect_after_r=policy.protect_after_r)
        if trade is None:
            outcomes["not_filled"] += 1
        else:
            trades.append(trade)
    period = days[bisect_left(days, start):bisect_right(days, end)]
    return {**_simulate(root, period, trades, policy, include_daily=include_daily), "excluded": dict(outcomes)}


def _failures(metrics: dict, baseline: dict) -> list[str]:
    return [reason for failed, reason in (
        (metrics["trades"] < MIN_TRADES, "INSUFFICIENT_TRADES"),
        (metrics["signalDates"] < MIN_SIGNAL_DATES, "INSUFFICIENT_SIGNAL_DATES"),
        (metrics["netReturnPct"] <= max(0, baseline["netReturnPct"]), "NO_PORTFOLIO_UPLIFT_OVER_CASH_AND_BASE"),
        ((metrics["meanNetTradePct"] or 0) <= 0, "NON_POSITIVE_MEAN_TRADE"),
        (metrics["maxDrawdownPct"] > min(MAX_DRAWDOWN_PCT, baseline["maxDrawdownPct"]), "DRAWDOWN_LIMIT_EXCEEDED"),
    ) if failed]


def _qualifies(metrics: dict, baseline: dict) -> bool:
    return not _failures(metrics, baseline)


def audit(input_root: Path, split: str, as_of: str) -> dict:
    ledger_path = input_root / "reports" / "virtual_prediction_ledger.csv"
    signals, excluded = _load_signals(ledger_path)
    if not signals:
        raise ValueError("Recorded recommendation ledger is empty")
    start = min(signal.day for signal in signals)
    groups = defaultdict(list)
    for signal in signals:
        groups[signal.market, signal.mode, signal.horizon].append(signal)
    results = []
    for market, benchmark_symbol in BENCHMARKS.items():
        benchmark = _bars(input_root, market, benchmark_symbol)
        days = [day for day in benchmark if day <= as_of]
        cut = bisect_left(days, split)
        if not cut or cut == len(days) or days[cut - 1] < start:
            raise ValueError(f"No chronological train/holdout coverage for {market}")
        for mode in MODES:
            for horizon in WINDOWS:
                cohort = groups[market, mode, horizon]
                train = {p.key: _evaluate(input_root, cohort, days, benchmark, start, days[cut - 1], p)
                         for p in POLICIES}
                qualified = [p for p in POLICIES[1:] if _qualifies(train[p.key], train["baseline"])]
                selected = max(qualified, key=lambda p: (
                    train[p.key]["netReturnPct"], -train[p.key]["maxDrawdownPct"],
                ), default=None)
                baseline = _evaluate(input_root, cohort, days, benchmark, split, days[-1], POLICIES[0])
                fixed_risk = _evaluate(input_root, cohort, days, benchmark, split, days[-1], POLICIES[1])
                baseline_stress = _evaluate(input_root, cohort, days, benchmark, split, days[-1],
                                            POLICIES[0], slippage=SLIPPAGE * 2)
                challenger = (_evaluate(input_root, cohort, days, benchmark, split, days[-1], selected)
                              if selected else None)
                results.append({
                    "market": market, "mode": mode, "horizon": horizon, "recordedSignals": len(cohort),
                    "train": train, "holdoutBaseline": baseline, "holdoutFixedRiskCap": fixed_risk,
                    "holdoutBaselineDoubleSlippage": baseline_stress,
                    "selectedInTrain": selected.key if selected else None,
                    "holdoutChallenger": challenger,
                    "holdoutChallengerFailures": _failures(challenger, baseline) if challenger else [],
                    "decision": ("NO_RECORDED_SIGNALS" if not cohort
                                 else "FORWARD_TEST_ONLY" if challenger and _qualifies(challenger, baseline)
                                 else "HOLDOUT_FAILED" if challenger else "NO_TRAIN_EDGE"),
                    "trainEnd": days[cut - 1], "holdoutEnd": days[-1],
                })
    return {
        "generatedAt": datetime.now(timezone.utc).isoformat(), "trainStart": start,
        "holdoutStart": split, "asOf": as_of, "excludedSignals": dict(excluded),
        "inputSignals": len(signals), "predictionLedgerSha256": sha256(ledger_path.read_bytes()).hexdigest(),
        "scope": "recorded levels replay; no fresh universe selection or strategy version attribution",
        "limits": ["Daily OHLCV cannot prove the order of intraday touches.",
                   "Drawdown is measured on daily closes and includes open positions.",
                   "Missing or immature signals are excluded and listed per split.",
                   "A pass authorizes prospective paper testing only."],
        "policy": {"minTrades": MIN_TRADES, "minSignalDates": MIN_SIGNAL_DATES,
                   "maxDrawdownPct": MAX_DRAWDOWN_PCT, "maxPerPosition": .10,
                   "sellFee": SELL_FEE, "slippagePerSide": SLIPPAGE,
                   "entryAndHoldingDays": WINDOWS, "variants": [p.__dict__ for p in POLICIES]},
        "results": results,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input-root", type=Path, default=ROOT)
    parser.add_argument("--split", required=True, help="First held-out signal date (YYYY-MM-DD)")
    parser.add_argument("--as-of", required=True, help="Last available bar date (YYYY-MM-DD)")
    parser.add_argument("--output", type=Path, default=ROOT / "reports" / "strategy_oos_risk_audit.json")
    args = parser.parse_args()
    if not _day(args.split) or not _day(args.as_of) or args.split >= args.as_of:
        parser.error("Provide valid dates with --split earlier than --as-of")
    report = audit(args.input_root.resolve(), args.split, args.as_of)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    for row in report["results"]:
        baseline = row["holdoutBaseline"]
        challenger = row["holdoutChallenger"]
        print(row["market"], row["mode"], row["horizon"], "baseline", baseline["netReturnPct"],
              "trades", baseline["trades"], row["decision"], row["selectedInTrain"] or "",
              challenger["netReturnPct"] if challenger else "")


if __name__ == "__main__":
    main()
