from dataclasses import asdict
from datetime import date, datetime, timedelta
from hashlib import sha256
import json
from zoneinfo import ZoneInfo

from scripts import audit_strategy_oos_returns as replay
from scripts import update_strategy_forward_trials as trials


def test_current_recommendations_are_sealed_once_and_wait_for_forward_bars(tmp_path, monkeypatch):
    reports = tmp_path / "reports"
    reports.mkdir()
    day = "2026-11-30"
    generated = f"{day} 16:40:00"
    (reports / "kr_recommendation_gen_status.json").write_text(json.dumps({
        "generatedAt": generated, "marketRegime": {"asOf": day},
        "results": {f"{mode}_{horizon}": int((mode, horizon) == ("balanced", "short"))
                    for mode, horizon in trials.STRATEGIES},
    }), encoding="utf-8")
    source = reports / "mone_v36_final_recommendations_kr_balanced_short.csv"
    source.write_text(
        f"symbol,entry,stop,target,generatedAt,candidateStage\n"
        f"005930,100원,95원,110원,{generated},WATCHLIST\n", encoding="utf-8",
    )
    monkeypatch.setattr(replay, "_bars", lambda *_args: {day: replay.Bar(100, 105, 95, 103)})
    now = datetime(2026, 11, 30, 19, tzinfo=ZoneInfo("Asia/Seoul"))

    first = trials.run(tmp_path, "kr", now)
    assert len(first["results"]) == 24
    assert first["recording"]["kr"] == "SEALED"
    assert first["readyForReview"] == 0
    assert sum(row["sealedSignals"] for row in first["results"]) == 1

    source.write_text(source.read_text(encoding="utf-8").replace("100원", "101원"), encoding="utf-8")
    second = trials.run(tmp_path, "kr", now)
    ledger = json.loads((reports / trials.LEDGER_NAME).read_text(encoding="utf-8"))
    assert second["recording"]["kr"] == "ALREADY_SEALED"
    assert ledger["markets"]["kr"][day]["signals"][0]["entry"] == 100
    assert ledger["markets"]["kr"][day]["signals"][0]["entry_method"] == "OBSERVE"
    assert all(set(row["paperTimingComparisons"]) == set(replay.ENTRY_METHODS) for row in second["results"])
    assert all(row["status"] == "COLLECTING" for row in second["results"])
    assert all(row["timingEvidence"]["eligibleSignals"] == 0 for row in second["results"])
    assert second["executionEvidence"]["brokerFillsVerified"] is False

    # A matching same-day batch may extend an old three-horizon capture once.
    ledger["policyFingerprint"] = trials._fingerprint(trials._policy(legacy=True))
    ledger["markets"]["kr"][day].pop("sealedHorizons")
    trials._atomic_json(reports / trials.LEDGER_NAME, ledger)
    status_path = reports / "kr_recommendation_gen_status.json"
    status = trials._read_json(status_path)
    status["results"]["balanced_long"] = 1
    trials._atomic_json(status_path, status)
    (reports / "mone_v36_final_recommendations_kr_balanced_long.csv").write_text(
        f"symbol,entry,stop,target,generatedAt,candidateStage\n005930,88,72,110,{generated},WATCHLIST\n",
        encoding="utf-8",
    )
    extended = trials.run(tmp_path, "kr", now)
    assert extended["recording"]["kr"] == "COVERAGE_EXTENDED"
    ledger = trials._read_json(reports / trials.LEDGER_NAME)
    saved = ledger["markets"]["kr"][day]
    assert saved["sealedHorizons"] == list(replay.WINDOWS)
    assert [(signal["horizon"], signal["entry"]) for signal in saved["signals"]] == [("short", 100), ("long", 88)]
    assert trials.run(tmp_path, "kr", now)["recording"]["kr"] == "ALREADY_SEALED"


def test_trial_requires_positive_return_under_cost_stress():
    base = {"trades": 40, "signalDates": 25, "netReturnPct": -1, "maxDrawdownPct": 6}
    improved = {**base, "netReturnPct": 2, "maxDrawdownPct": 4, "meanNetTradePct": .1}
    assert trials._decision(base, improved, {"netReturnPct": -.1}) == (
        "KEEP_IN_SHADOW", ["DOUBLE_SLIPPAGE_FAILED"],
    )
    assert trials._decision(base, improved, {"netReturnPct": .1}) == ("READY_FOR_REVIEW", [])


def test_published_entry_method_preserves_explicit_timing_without_promoting_watchlist():
    assert trials._published_entry_method({"decisionBucket": "오늘 진입"}) == "NEXT_OPEN"
    assert trials._published_entry_method({"decisionBucket": "조건부 진입"}) == "LIMIT_TOUCH"
    assert trials._published_entry_method({"entryType": "AT_CLOSE"}) == "OBSERVE"
    assert trials._published_entry_method({"entryType": "NEXT_CLOSE"}) == "NEXT_CLOSE"
    assert trials._published_entry_method({"entryType": "NEXT_CLOSE", "executionEligible": False}) == "OBSERVE"
    assert trials._published_entry_method({"decisionBucket": "대기 관찰"}) == "OBSERVE"


def test_bear_observations_use_aligned_closes_and_cannot_feed_trade_promotion(tmp_path, monkeypatch):
    basis = "2026-11-30"
    now = datetime(2026, 11, 30, 19, tzinfo=ZoneInfo("Asia/Seoul"))
    start = date(2026, 6, 1)
    days = [(start + timedelta(days=i)).isoformat() for i in range(183)
            if (start + timedelta(days=i)).weekday() < 5]
    assert days[-1] == basis
    monkeypatch.setattr(trials.observations, "seal_session", lambda _market, _now: basis)
    (tmp_path / "candidate_universe_kr.csv").write_text(
        "symbol,name,type\n000001,Survivor,STOCK\n000002,Stale,STOCK\n000003,Fund,ETF\n", encoding="utf-8")
    def bars(_root, market, symbol):
        if market != "kr":
            return {}
        result = {}
        for index, day in enumerate(days):
            close = 200 - index * .3 if symbol == "KOSPI" else 100 + index * .35
            result[day] = replay.Bar(close - .2, close + 1, close - 1, close)
        if symbol == "000002":
            result.pop(basis)
        return result
    monkeypatch.setattr(replay, "_bars", bars)
    reports = tmp_path / "reports"
    reports.mkdir()
    (reports / "kr_recommendation_gen_status.json").write_text(json.dumps({
        "generatedAt": "2026-11-30T16:40:00+09:00", "marketRegime": {"asOf": basis, "regime": "BEAR"},
        "results": {f"{mode}_{horizon}": 0 for mode, horizon in trials.STRATEGIES if horizon != "long"},
    }), encoding="utf-8")

    result = trials.run(tmp_path, "kr", now)
    observed = result["observationEvidence"]["markets"]["kr"]
    signals = observed["latestBatch"]["candidates"]
    assert len(signals) == 12 and {row["signal"]["symbol"] for row in signals} == {"000001"}
    assert {row["signal"]["entry_method"] for row in signals} == {"OBSERVE"}
    assert {row["signal"]["horizon"] for row in signals} == set(replay.WINDOWS)
    assert result["recording"]["kr"] == "NO_VALID_SIGNALS"
    assert result["observationEvidence"]["recording"]["kr"] == "SEALED"
    assert result["timingEvidencePassed"] == result["readyForReview"] == 0
    repeat = trials.run(tmp_path, "kr", now)
    assert repeat["observationEvidence"]["recording"]["kr"] == "ALREADY_SEALED"
    assert repeat["observationEvidence"]["markets"]["kr"]["signalDates"] == 1


def test_published_csv_is_eligible_only_after_matching_final_capture(tmp_path, monkeypatch):
    day = "2026-11-30"
    now = datetime(2026, 11, 30, 19, tzinfo=ZoneInfo("Asia/Seoul"))
    generated = f"{day}T16:40:00+09:00"
    monkeypatch.setattr(trials.observations, "seal_session", lambda *_args: day)
    monkeypatch.setattr(replay, "_bars", lambda *_args: {day: replay.Bar(100, 110, 95, 102)})
    reports = tmp_path / "reports"
    reports.mkdir()
    trials._atomic_json(reports / "kr_recommendation_gen_status.json", {
        "generatedAt": generated, "marketRegime": {"asOf": day},
        "results": {f"{mode}_{horizon}": int((mode, horizon) == ("balanced", "short"))
                    for mode, horizon in trials.STRATEGIES if horizon != "long"},
    })
    (reports / "mone_v36_final_recommendations_kr_balanced_short.csv").write_text(
        f"symbol,entry,stop,target,generatedAt,decisionBucket\n005930,100,95,110,{generated},오늘 진입\n",
        encoding="utf-8",
    )

    first = {}
    assert trials._capture(tmp_path, "kr", now, first) == "SEALED"
    assert first[day]["signals"][0]["entry_method"] == "OBSERVE"

    trials._atomic_json(reports / "recommendation_capture_status.json", {
        "runAt": f"{day}T17:00:00+09:00", "markets": ["kr"],
        "steps": [{"combo": "kr_balanced_short", "status": "OK", "actionablePlans": {
            "005930": {"generatedAt": generated, "entry": 100, "stop": 95, "target": 110},
        }}],
    })
    second = {}
    assert trials._capture(tmp_path, "kr", now, second) == "SEALED"
    assert second[day]["signals"][0]["entry_method"] == "NEXT_OPEN"
    assert "long" not in second[day]["sealedHorizons"]


def test_single_lucky_session_does_not_establish_paired_uplift():
    control = [0.0] * 60
    assert trials._paired_return_lower_bound(control, [0.0] * 59 + [2.0], block=5) == 0
    assert trials._paired_return_lower_bound(control, [.1] * 60, block=5) > 0
    assert trials.TIMING_EVIDENCE_POLICY["confirmationSessions"]["mid"] >= 6 * replay.WINDOWS["mid"][1]


def test_confirmation_uses_only_unseen_sessions_and_freezes_the_selected_method(tmp_path, monkeypatch):
    start = date(2026, 1, 1)
    days = [(start + timedelta(days=offset)).isoformat() for offset in range(180)
            if (start + timedelta(days=offset)).weekday() < 5]
    signals = [replay.Signal("kr", "AAA", "balanced", "short", days[0], 100, 95, 110, 75, "LIMIT_TOUCH"),
               replay.Signal("kr", "BBB", "balanced", "short", days[0], 100, 95, 110, 75, "OBSERVE")]
    evaluated = []

    def fake_evaluate(_root, candidates, _days, _benchmark, first, last, _policy, slip=replay.SLIPPAGE,
                      *, extra_maturity_sessions, include_daily=False):
        if [signal.symbol for signal in candidates] != ["AAA"]:
            return {"trades": 0, "signalDates": 0, "netReturnPct": 0, "maxDrawdownPct": 0,
                    "meanNetTradePct": None}
        assert extra_maturity_sessions == 1
        method = candidates[0].entry_method
        evaluated.append((method, first, last))
        winners = {"NEXT_CLOSE"} if first == days[0] else {"NEXT_CLOSE", "NEXT_OPEN"}
        wins = method in winners
        value = 2 if wins else -.5
        if slip > replay.SLIPPAGE:
            value -= .25
        return {"trades": 36, "signalDates": 22, "netReturnPct": value, "maxDrawdownPct": 2 if wins else 4,
                "meanNetTradePct": value / 4, **({"dailyReturnsPct": [value / 60] * 60} if include_daily else {})}

    monkeypatch.setattr(replay, "_evaluate", fake_evaluate)
    monkeypatch.setattr(replay, "_bars", lambda *_args: dict.fromkeys(days, replay.Bar(100, 105, 95, 103)))
    reports = tmp_path / "reports"
    reports.mkdir()
    start_time = datetime.fromisoformat(f"{days[62]}T18:00:00+09:00")

    fingerprint = sha256(json.dumps(trials._policy(), sort_keys=True).encode()).hexdigest()
    ledger_path = reports / trials.LEDGER_NAME
    trials._atomic_json(ledger_path, {"policyFingerprint": fingerprint, "markets": {
        "kr": {days[0]: {"signals": [asdict(signal) for signal in signals]}}, "us": {},
    }})

    def evidence(result):
        return next(row["timingEvidence"] for row in result["results"]
                    if (row["market"], row["mode"], row["horizon"]) == ("kr", "balanced", "short"))

    first = trials.run(tmp_path, "all", start_time, capture=False)
    assert evidence(first)["selection"]["method"] == "NEXT_CLOSE"
    assert evidence(first)["selection"]["developmentEnd"] == days[59]
    assert evidence(first)["confirmationSessions"] == 0
    assert all(last == days[59] for _, _, last in evaluated)

    evaluated.clear()
    now = datetime.fromisoformat(f"{days[121]}T18:00:00+09:00")
    early = trials.run(tmp_path, "all", now, capture=False)
    assert early["timingEvidencePassed"] == 0 and not evaluated
    final = trials.run(tmp_path, "all", now + timedelta(days=4), capture=False)
    assert final["timingEvidencePassed"] == 1
    assert evidence(final)["confirmation"]["start"] == days[63]
    assert evidence(final)["confirmation"]["end"] == days[122]
    assert {method for method, *_ in evaluated} == {"LIMIT_TOUCH", "NEXT_CLOSE"}
    evaluated.clear()
    repeated = trials.run(tmp_path, "all", now + timedelta(days=5), capture=False)
    assert evidence(repeated)["confirmation"] == evidence(final)["confirmation"]
    assert not evaluated
