"""Capture current strategy signals and update paired, prospective paper evidence."""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import contextmanager
from dataclasses import asdict, replace
from datetime import datetime, time, timedelta
from hashlib import sha256
import json
import os
from pathlib import Path
from random import Random
import tempfile
from zoneinfo import ZoneInfo

if __package__:
    from . import audit_strategy_oos_returns as replay
    from . import strategy_observation_candidates as observations
else:
    import audit_strategy_oos_returns as replay
    import strategy_observation_candidates as observations


VERSION = "forward-entry-timing-v4"
LEDGER_NAME = "strategy_forward_timing_ledger.json"
STATUS_NAME = "strategy_forward_timing_status.json"
MARKET_TZ = {"kr": "Asia/Seoul", "us": "America/New_York"}
MARKET_CLOSE = {"kr": time(15, 30), "us": time(16)}
STRATEGIES = tuple((mode, horizon) for mode in replay.MODES for horizon in replay.WINDOWS)
MIN_TRADES = 30
MIN_SIGNAL_DATES = 20
TIMING_EVIDENCE_POLICY = {
    "version": "fixed-forward-timing-v1",
    "benchmark": "PUBLISHED_ENTRY_METHOD",
    "developmentSessions": {horizon: max(60, entry + hold + MIN_SIGNAL_DATES)
                            for horizon, (entry, hold) in replay.WINDOWS.items()},
    "confirmationSessions": {horizon: max(60, 6 * hold) for horizon, (_, hold) in replay.WINDOWS.items()},
    "bootstrapBlockSessions": {horizon: max(5, hold) for horizon, (_, hold) in replay.WINDOWS.items()},
    "bootstrapReplicates": 10_000,
    "familywiseAlpha": .05,
    "testedStrategies": len(STRATEGIES) * len(MARKET_TZ),
    "minTradesPerArm": MIN_TRADES,
    "minSignalDatesPerArm": MIN_SIGNAL_DATES,
}


def _policy(*, legacy: bool = False) -> dict:
    return {
        "version": "forward-entry-timing-v2" if legacy else VERSION,
        "baseline": asdict(replay.FORWARD_BASELINE),
        "challengers": {market: asdict(policy) for market, policy in replay.FORWARD_CHALLENGERS.items()},
        "entryHoldingSessions": {"short": (2, 3), "swing": (3, 7), "mid": (4, 22)} if legacy else replay.WINDOWS,
        "reclaimMaxChase": replay.RECLAIM_MAX_CHASE,
        "sellFee": replay.SELL_FEE, "slippagePerSide": replay.SLIPPAGE,
        "entryMethods": replay.ENTRY_METHODS, "breakoutPriorSessions": 20,
        "closeExecution": "First next-session close; stop and target checked from its following session",
        "minTradesPerArm": MIN_TRADES, "minSignalDatesPerArm": MIN_SIGNAL_DATES,
        "maxDrawdownPct": replay.MAX_DRAWDOWN_PCT,
    }


def _fingerprint(policy: dict) -> str:
    return sha256(json.dumps(policy, sort_keys=True).encode()).hexdigest()


def _read_json(path: Path) -> dict:
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _atomic_json(path: Path, value: dict) -> None:
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
            temporary = Path(handle.name)
            json.dump(value, handle, ensure_ascii=False, indent=2)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


@contextmanager
def _exclusive_run(path: Path):
    """Keep two simultaneous captures from losing one another's sealed signals."""
    with path.open("a+b") as lock:
        lock.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield  # closing the handle also releases the operating-system lock


def _published_time(value: str | None) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value)
    except (ValueError, TypeError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=ZoneInfo("Asia/Seoul"))


def _price(row: dict, key: str) -> float | None:
    return replay._number(str(row.get(key) or "").replace("원", "").replace("$", "").strip())


def _published_entry_method(row: dict) -> str:
    false = {"false", "0", "no"}
    true = {"true", "1", "yes"}
    if (str(row.get("candidateStage") or "").upper() == "WATCHLIST"
            or any(str(row.get(key, "")).lower() in false for key in ("executionEligible", "entryAllowed"))
            or any(str(row.get(key, "")).lower() in true for key in ("reviewOnly", "isTradeBlocked"))):
        return "OBSERVE"
    explicit = str(row.get("entryMethod") or row.get("entryType") or row.get("entry_type") or "").strip().upper()
    if explicit:
        return explicit if explicit in replay.ENTRY_METHODS else "OBSERVE"
    bucket = str(row.get("decisionBucket") or "").strip()
    if bucket == "오늘 진입":
        return "NEXT_OPEN"  # production VTJ mapping
    if bucket == "조건부 진입" or str(row.get("newEntryDecision") or "").strip() == "조건부 진입":
        return "LIMIT_TOUCH"
    return "OBSERVE"


def _prior_breakout(root: Path, market: str, symbol: str, signal_day: str) -> float | None:
    bars = replay._bars(root, market, symbol)
    days = [day for day in bars if day < signal_day][-20:]
    return max(bars[day].high for day in days) if len(days) == 20 else None


def _capture(root: Path, market: str, now: datetime, saved: dict) -> str:
    reports = root / "reports"
    status = _read_json(reports / f"{market}_recommendation_gen_status.json")
    generated = status.get("generatedAt")
    if not generated or not isinstance(status.get("results"), dict):
        return "NO_COMPLETE_RECOMMENDATION_RUN"
    published = _published_time(generated)
    signal_day = observations.seal_session(market, now)
    if not signal_day or not published or published > now or observations.seal_session(market, published) != signal_day:
        return "NO_SAME_SESSION_PUBLICATION"
    previous = saved.get(signal_day)
    sealed_horizons = set(previous.get("sealedHorizons", replay.CORE_WINDOWS)) if previous else set()
    published_horizons = set(replay.CORE_WINDOWS)
    if any(f"{mode}_long" in status["results"] for mode in replay.MODES):
        published_horizons.add("long")
    pending_horizons = published_horizons - sealed_horizons
    if not pending_horizons or (previous and previous["generatedAt"] != generated):
        return "ALREADY_SEALED"

    regime = status.get("marketRegime") or {}
    basis = replay._day(regime.get("asOf"))
    if basis != signal_day or regime.get("dataStatus") == "STALE":
        return "STALE_OR_MISSING_MARKET_DATA"
    benchmark = replay._bars(root, market, replay.BENCHMARKS[market])
    last_bar = max((day for day in benchmark if day <= signal_day), default="")
    if last_bar != basis:
        return "PUBLICATION_BEHIND_MARKET_DATA"

    capture = _read_json(reports / "recommendation_capture_status.json")
    captured_at = _published_time(capture.get("runAt"))
    if (captured_at and market in (capture.get("markets") or []) and not capture.get("forced")
            and published <= captured_at <= now):
        approved = {step["combo"]: step.get("actionablePlans") or {}
                    for step in capture.get("steps") or [] if step.get("status") == "OK" and step.get("combo")}
    else:
        approved = {}

    signals = {}
    rejected = 0
    for mode, horizon in STRATEGIES:
        if horizon not in pending_horizons:
            continue
        key = f"{mode}_{horizon}"
        rows = [
            row for row in replay._read_csv(reports / f"mone_v36_final_recommendations_{market}_{key}.csv")
            if row.get("generatedAt") == generated
        ]
        if len(rows) != status["results"].get(key):
            return "INCOMPLETE_RECOMMENDATION_FILES"
        for row in rows:
            symbol = str(row.get("symbol") or "").strip().upper()
            entry, stop, target = (_price(row, field) for field in ("entry", "stop", "target"))
            if (not symbol or not symbol.replace("-", "").replace(".", "").isalnum()
                    or not entry or not stop or not target or not 0 < stop < entry < target):
                rejected += 1
                continue
            cleared = approved.get(f"{market}_{key}", {}).get(symbol) or {}
            matches = (_published_time(cleared.get("generatedAt")) == published
                       and tuple(_price(cleared, field) for field in ("entry", "stop", "target")) == (entry, stop, target))
            signal = replay.Signal(market, symbol, mode, horizon, signal_day, entry, stop, target,
                                   replay._number(row.get("finalRankScore") or row.get("finalScore")),
                                   _published_entry_method(row) if matches else "OBSERVE",
                                   _prior_breakout(root, market, symbol, signal_day))
            signals.setdefault((mode, horizon, symbol), asdict(signal))
    if not signals and not previous:
        return "NO_VALID_SIGNALS"  # a later complete run may produce candidates today
    if previous:
        previous["signals"].extend(signals.values())
        previous["invalidRows"] += rejected
        previous["sealedHorizons"] = [horizon for horizon in replay.WINDOWS if horizon in published_horizons]
        previous["coverageExtendedAt"] = now.isoformat()
        return "COVERAGE_EXTENDED"
    saved[signal_day] = {
        "generatedAt": generated, "sealedAt": now.isoformat(), "marketDataAsOf": basis,
        "signals": list(signals.values()), "invalidRows": rejected,
        "sealedHorizons": [horizon for horizon in replay.WINDOWS if horizon in published_horizons],
    }
    return "SEALED"


def _capture_observations(root: Path, market: str, now: datetime, saved: dict) -> str:
    basis = observations.seal_session(market, now)
    if not basis:
        return "OUTSIDE_SEAL_WINDOW"
    if basis in saved:
        return "ALREADY_SEALED"
    status = _read_json(root / "reports" / f"{market}_recommendation_gen_status.json")
    regime = status.get("marketRegime") or {}
    generated = status.get("generatedAt")
    published = _published_time(generated)
    label = regime.get("regime")
    if (regime.get("asOf") != basis or regime.get("dataStatus") == "STALE" or not published
            or label not in {"BEAR", "SIDE", "BULL"} or published > now
            or observations.seal_session(market, published) != basis):
        return "NO_CURRENT_REGIME_PUBLICATION"
    if basis not in replay._bars(root, market, replay.BENCHMARKS[market]):
        return "NO_CURRENT_BENCHMARK"
    rows = observations.candidates(root, market, basis, label)
    saved[basis] = {"sealedAt": now.isoformat(), "regime": label, "generationTimestamp": generated,
                    "filterStages": status.get("filterStages") or {},
                    "candidates": [{**row, "signal": asdict(row["signal"])} for row in rows]}
    return "SEALED" if rows else "SEALED_WITHOUT_CANDIDATES"


def _observation_results(root: Path, market: str, now: datetime, saved: dict) -> dict:
    if not saved:
        return {"signalDates": 0, "results": []}
    benchmark = replay._bars(root, market, replay.BENCHMARKS[market])
    latest = observations.completed_session(market, now) or ""
    days = [day for day in benchmark if day <= latest]
    last = max(saved)
    if not days:
        return {"signalDates": len(saved), "latestSignalDate": last, "latestBatch": saved[last],
                "status": "BENCHMARK_UNAVAILABLE", "results": []}
    grouped = {}
    for day, batch in saved.items():
        if day > latest:
            continue
        for row in batch["candidates"]:
            signal = replay.Signal(**row["signal"])
            key = (batch["regime"], signal.mode, signal.horizon)
            grouped.setdefault(key, []).append(signal)
    results = []
    for (regime, mode, horizon), cohort in sorted(grouped.items()):
        start = min(signal.day for signal in cohort)
        comparisons = {}
        for method in replay.ENTRY_METHODS:
            signals = [replace(signal, entry_method=method) for signal in cohort]
            comparisons[method] = {
                "normalCosts": replay._evaluate(root, signals, days, benchmark, start, days[-1],
                                                replay.FORWARD_BASELINE, extra_maturity_sessions=1),
                "doubleSlippage": replay._evaluate(root, signals, days, benchmark, start, days[-1],
                                                   replay.FORWARD_BASELINE, 2 * replay.SLIPPAGE,
                                                   extra_maturity_sessions=1),
            }
        control = comparisons["NEXT_OPEN"]
        for comparison in comparisons.values():
            comparison["netReturnUpliftPp"] = {
                cost: round(comparison[cost]["netReturnPct"] - control[cost]["netReturnPct"], 4)
                for cost in ("normalCosts", "doubleSlippage")
            }
            comparison["sampleMeetsMinimum"] = all(
                item["trades"] >= MIN_TRADES and item["signalDates"] >= MIN_SIGNAL_DATES
                for item in (comparison["normalCosts"], control["normalCosts"])
            )
        results.append({"regime": regime, "mode": mode, "horizon": horizon, "sealedSignals": len(cohort),
                        "entryMethods": comparisons, "controlMethod": "NEXT_OPEN", "status": "DESCRIPTIVE_ONLY"})
    return {"signalDates": len(saved), "latestSignalDate": last, "latestBatch": saved[last], "results": results}


def _decision(baseline: dict, trial: dict, stress: dict) -> tuple[str, list[str]]:
    if any(item["trades"] < MIN_TRADES or item["signalDates"] < MIN_SIGNAL_DATES
           for item in (baseline, trial)):
        return "COLLECTING", ["MINIMUM_FORWARD_SAMPLE"]
    blockers = [name for failed, name in (
        (trial["netReturnPct"] <= max(0, baseline["netReturnPct"]), "NO_NET_UPLIFT"),
        ((trial["meanNetTradePct"] or 0) <= 0, "NEGATIVE_EXPECTANCY"),
        (trial["maxDrawdownPct"] > min(replay.MAX_DRAWDOWN_PCT, baseline["maxDrawdownPct"]),
         "DRAWDOWN_NOT_IMPROVED"),
        (stress["netReturnPct"] <= 0, "DOUBLE_SLIPPAGE_FAILED"),
    ) if failed]
    return ("KEEP_IN_SHADOW" if blockers else "READY_FOR_REVIEW", blockers)


def _paired_return_lower_bound(baseline: list[float], trial: list[float], block: int) -> float:
    """One-sided lower bound for paired mean daily uplift, in percentage points."""
    differences = [test - control for control, test in zip(baseline, trial, strict=True)]
    # Both arms share market days. Contiguous blocks preserve short-run dependence.
    circular = differences + differences[:block - 1]
    block_sums = [sum(circular[i:i + block]) for i in range(len(differences))]
    blocks, remainder = divmod(len(differences), block)
    rng = Random(0)
    means = []
    for _ in range(TIMING_EVIDENCE_POLICY["bootstrapReplicates"]):
        sampled = sum(rng.choices(block_sums, k=blocks))
        if remainder:
            start = rng.randrange(len(differences))
            sampled += sum(circular[start:start + remainder])
        means.append(sampled / len(differences))
    alpha = TIMING_EVIDENCE_POLICY["familywiseAlpha"] / TIMING_EVIDENCE_POLICY["testedStrategies"]
    return sorted(means)[int(alpha * len(means))]


def _timing_evidence(root: Path, horizon: str, cohort: list[replay.Signal], days: list[str],
                     benchmark: dict[str, replay.Bar], first: str, local_time: datetime,
                     locked: dict) -> dict:
    eligible = [signal for signal in cohort if signal.entry_method != "OBSERVE"]
    development_days = [day for day in days if first and day >= first]
    required_dev = TIMING_EVIDENCE_POLICY["developmentSessions"][horizon]
    required_test = TIMING_EVIDENCE_POLICY["confirmationSessions"][horizon]
    coverage = {"eligibleSignals": len(eligible), "developmentSessions": min(len(development_days), required_dev)}

    def evaluate(method: str | None, start: str, end: str, *, stress: bool = False,
                 daily: bool = False) -> dict:
        candidates = [replace(signal, entry_method=method) for signal in eligible] if method else eligible
        multiplier = 2 if stress else 1
        return replay._evaluate(root, candidates, days, benchmark, start, end, replay.FORWARD_BASELINE,
                                multiplier * replay.SLIPPAGE, extra_maturity_sessions=1, include_daily=daily)

    if not locked:
        if len(development_days) < required_dev:
            return {**coverage, "status": "COLLECTING_DEVELOPMENT"}
        start, end = development_days[0], development_days[required_dev - 1]
        base = evaluate(None, start, end)
        stress_base = evaluate(None, start, end, stress=True)
        tried = {}
        for method in replay.ENTRY_METHODS:
            test = evaluate(method, start, end)
            stressed = evaluate(method, start, end, stress=True)
            state, blockers = _decision(base, test, stressed)
            if stressed["netReturnPct"] <= stress_base["netReturnPct"]:
                blockers.append("NO_STRESSED_UPLIFT")
            tried[method] = {"metrics": test, "doubleSlippage": stressed, "blockers": blockers,
                             "qualified": state == "READY_FOR_REVIEW" and not blockers}
        qualified = [method for method, result in tried.items() if result["qualified"]]
        winner = max(qualified, key=lambda method: (tried[method]["doubleSlippage"]["netReturnPct"],
                                                    -tried[method]["metrics"]["maxDrawdownPct"]), default=None)
        locked.update({"selectedAt": local_time.isoformat(), "developmentStart": start, "developmentEnd": end,
                       "method": winner, "baseline": base, "baselineDoubleSlippage": stress_base,
                       "methods": tried})

    selection = {key: value for key, value in locked.items() if key != "confirmation"}
    if not locked["method"]:
        enough = any("MINIMUM_FORWARD_SAMPLE" not in method["blockers"] for method in locked["methods"].values())
        return {**coverage, "status": "NO_DEVELOPMENT_METHOD" if enough else "INSUFFICIENT_DEVELOPMENT_SAMPLE",
                "selection": selection}
    selection_day = datetime.fromisoformat(locked["selectedAt"]).date().isoformat()
    test_days = [day for day in days if day > selection_day][:required_test]
    evidence = {**coverage, "selection": selection, "confirmationSessions": len(test_days)}
    if len(test_days) < required_test:
        return {**evidence, "status": "COLLECTING_CONFIRMATION"}
    if "confirmation" not in locked:
        start, end = test_days[0], test_days[-1]
        baseline = evaluate(None, start, end, daily=True)
        trial = evaluate(locked["method"], start, end, daily=True)
        stress_baseline = evaluate(None, start, end, stress=True)
        stress_trial = evaluate(locked["method"], start, end, stress=True)
        state, blockers = _decision(baseline, trial, stress_trial)
        baseline_days = baseline.pop("dailyReturnsPct")
        trial_days = trial.pop("dailyReturnsPct")
        lower = None
        if state != "COLLECTING":
            if stress_trial["netReturnPct"] <= stress_baseline["netReturnPct"]:
                blockers.append("NO_STRESSED_UPLIFT")
            lower = _paired_return_lower_bound(baseline_days, trial_days,
                                               TIMING_EVIDENCE_POLICY["bootstrapBlockSessions"][horizon])
            if lower <= 0:
                blockers.append("PAIRED_UPLIFT_UNCERTAIN")
        locked["confirmation"] = {
            "start": start, "end": end, "evaluatedAt": local_time.isoformat(),
            "status": ("INSUFFICIENT_CONFIRMATION_SAMPLE" if state == "COLLECTING"
                       else "PAPER_EVIDENCE_FAILED" if blockers else "PAPER_EVIDENCE_PASSED"),
            "blockers": blockers, "dailyUpliftLowerBoundPctPoints": lower,
            "baseline": baseline, "trial": trial, "baselineDoubleSlippage": stress_baseline,
            "trialDoubleSlippage": stress_trial,
        }
    return {**evidence, "status": locked["confirmation"]["status"], "confirmation": locked["confirmation"]}


def _market_results(root: Path, market: str, now: datetime, saved: dict, timing: dict) -> list[dict]:
    benchmark = replay._bars(root, market, replay.BENCHMARKS[market])
    local_time = now.astimezone(ZoneInfo(MARKET_TZ[market]))
    latest = local_time.date() - timedelta(days=local_time.time() < MARKET_CLOSE[market])
    days = [day for day in benchmark if day <= latest.isoformat()]
    signals = [replay.Signal(**signal) for day in saved.values() for signal in day["signals"]]
    first = min(saved, default="")
    end = days[-1] if days and first and first <= days[-1] else ""
    trial = replay.FORWARD_CHALLENGERS[market]
    extra_sessions = 1  # all methods use the same mature signal window for comparisons
    result = []
    for mode, horizon in STRATEGIES:
        cohort = [s for s in signals if (s.mode, s.horizon) == (mode, horizon)]
        timing_trials = {}
        for method in replay.ENTRY_METHODS:
            candidates = [replace(signal, entry_method=method) for signal in cohort]
            result_for_method = (
                replay._evaluate(root, candidates, days, benchmark, first, end, replay.FORWARD_BASELINE,
                                 extra_maturity_sessions=extra_sessions)
                if end else replay._simulate(root, [], [], replay.FORWARD_BASELINE)
            )
            timing_trials[method] = {
                "sealedSignals": len(candidates), "filledComparison": result_for_method,
                "status": "PAPER_TIMING_COMPARISON",
            }
        if end:
            baseline, improved, stress = [
                replay._evaluate(root, cohort, days, benchmark, first, end, policy, slippage,
                                 extra_maturity_sessions=extra_sessions)
                for policy, slippage in ((replay.FORWARD_BASELINE, replay.SLIPPAGE),
                                         (trial, replay.SLIPPAGE), (trial, 2 * replay.SLIPPAGE))
            ]
        else:
            baseline, improved, stress = [replay._simulate(root, [], [], policy)
                                          for policy in (replay.FORWARD_BASELINE, trial, trial)]
        state, blockers = _decision(baseline, improved, stress)
        first_captured = min((day for day, batch in saved.items()
                              if horizon in batch.get("sealedHorizons", replay.CORE_WINDOWS)), default="")
        evidence = _timing_evidence(root, horizon, cohort, days, benchmark, first_captured, local_time,
                                    timing.setdefault(f"{mode}_{horizon}", {}))
        result.append({"market": market, "mode": mode, "horizon": horizon, "sealedSignals": len(cohort),
                       "publishedMethods": dict(Counter(s.entry_method for s in cohort)),
                       "paperTimingComparisons": timing_trials,
                       "timingEvidence": evidence,
                       "baseline": baseline, "challenger": improved, "doubleSlippage": stress,
                       "status": state, "blockers": blockers})
    return result


def run(root: Path, market: str, now: datetime, *, capture: bool = True) -> dict:
    reports = root / "reports"
    reports.mkdir(parents=True, exist_ok=True)
    ledger_path = reports / LEDGER_NAME
    policy = _policy()
    fingerprint = _fingerprint(policy)
    with _exclusive_run(reports / ".strategy_forward_trials.lock"):
        book = _read_json(ledger_path)
        if book and book.get("policyFingerprint") not in {fingerprint, _fingerprint(_policy(legacy=True))}:
            raise ValueError("Existing forward ledger uses a different policy; preserve it before a new trial")
        evidence = book.setdefault("timingEvidence", {"policy": TIMING_EVIDENCE_POLICY, "markets": {}})
        if evidence["policy"] != TIMING_EVIDENCE_POLICY:
            raise ValueError("Existing timing evidence uses a different policy; preserve it before a new trial")
        markets = book.setdefault("markets", {})
        research = book.setdefault("observationEvidence", {"version": observations.RESEARCH_VERSION, "markets": {}})
        if research["version"] != observations.RESEARCH_VERSION:
            raise ValueError("Existing observation evidence uses a different policy")
        observation_markets = research["markets"]
        previous_status = _read_json(reports / STATUS_NAME)
        recording = previous_status.get("recording") or {}
        observation_recording = (previous_status.get("observationEvidence") or {}).get("recording") or {}
        touched = False
        for mk in MARKET_TZ:
            saved = markets.setdefault(mk, {})
            observed = observation_markets.setdefault(mk, {})
            if capture and market in {"all", mk}:
                recording[mk] = _capture(root, mk, now, saved)
                touched |= recording[mk] in {"SEALED", "COVERAGE_EXTENDED"}
                observation_recording[mk] = _capture_observations(root, mk, now, observed)
                touched |= observation_recording[mk] in {"SEALED", "SEALED_WITHOUT_CANDIDATES"}
        if touched:
            _atomic_json(ledger_path, {**book, "policyFingerprint": fingerprint})
        timing = evidence["markets"]
        prior_timing = json.dumps(timing, sort_keys=True)
        results = [row for mk, saved in markets.items()
                   for row in _market_results(root, mk, now, saved, timing.setdefault(mk, {}))]
        recorded = {mk: {key: value for key, value in strategies.items() if value}
                    for mk, strategies in timing.items() if any(strategies.values())}
        if json.dumps(recorded, sort_keys=True) != prior_timing:
            evidence["markets"] = recorded
            _atomic_json(ledger_path, {**book, "policyFingerprint": fingerprint})
        report = {
            "generatedAt": now.isoformat(), "status": "SHADOW_ONLY", "policyFingerprint": fingerprint,
            "policy": policy, "recording": recording, "readyForReview": sum(r["status"] == "READY_FOR_REVIEW" for r in results),
            "timingEvidencePolicy": TIMING_EVIDENCE_POLICY,
            "timingEvidencePassed": sum(r["timingEvidence"]["status"] == "PAPER_EVIDENCE_PASSED" for r in results),
            "executionEvidence": {"source": "DAILY_OHLCV_SIMULATION", "brokerFillsVerified": False,
                                  "unverified": ["SAME_SESSION_CLOSE", "AUCTION_PRICE_CONDITIONS",
                                                 "INTRADAY_ORDER_SEQUENCE", "PARTIAL_AND_STAGGERED_FILLS"]},
            "observationEvidence": {
                "version": research["version"], "recording": observation_recording, "paperOnly": True,
                "markets": {mk: _observation_results(root, mk, now, saved)
                            for mk, saved in observation_markets.items()},
            },
            "coverage": {mk: {"signalDates": len(saved), "latestSignalDate": max(saved, default=None)}
                         for mk, saved in markets.items()},
            "results": results,
        }
        _atomic_json(reports / STATUS_NAME, report)
        return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--market", choices=("all", "kr", "us"), default="all")
    parser.add_argument("--evaluate-only", action="store_true")
    args = parser.parse_args()
    result = run(replay.ROOT, args.market, datetime.now(ZoneInfo("Asia/Seoul")), capture=not args.evaluate_only)
    print(json.dumps({**{key: result[key] for key in ("status", "recording", "readyForReview", "timingEvidencePassed")},
                      "observationRecording": result["observationEvidence"]["recording"]},
                     ensure_ascii=False))


if __name__ == "__main__":
    main()
