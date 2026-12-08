import json
from datetime import date, timedelta

from scripts import regime_kr, screen_regime_lens_kr as lens, strategy_observation_candidates as observations


def test_lens_excludes_stale_future_and_index_bars(tmp_path, monkeypatch):
    basis = "2026-12-07"
    start = date(2026, 9, 20)
    current = [((start + timedelta(days=i)).isoformat(), 99 + i, 101 + i, 98 + i, 100 + i)
               for i in range(79)]
    assert current[-1][0] == basis
    bars = {"000001": current, "000002": current[:-1],
            "000003": current + [("2026-12-08", 177, 181, 176, 180)], "KOSPI": current}
    monkeypatch.setattr(lens, "REPO", str(tmp_path))
    monkeypatch.setattr(lens, "kr_close_files", lambda _directory: [f"kr_{s}_daily.csv" for s in bars])
    monkeypatch.setattr(lens, "load_ohlcv", lambda path: bars[path.split("_")[1]])
    monkeypatch.setattr(lens, "load_name_map", dict)
    monkeypatch.setattr(regime_kr, "latest_regime", lambda _root: ("BEAR", "약세장", {"asOf": basis}))
    monkeypatch.setattr(observations, "completed_session", lambda *_args: basis)
    (tmp_path / "reports").mkdir()

    assert lens.main() == 0
    path = tmp_path / "reports" / "regime_lens_candidates_kr.json"
    report = json.loads(path.read_text(encoding="utf-8"))
    assert report["coverage"] == {"expectedSession": basis, "currentSymbols": 1, "staleSymbols": 1,
                                  "symbolsAheadOfBenchmark": 1, "insufficientHistory": 0}
    assert [item["symbol"] for item in report["candidates"]] == ["000001"]

    monkeypatch.setattr(observations, "completed_session", lambda *_args: "2026-12-08")
    assert lens.main() == 1
    stale_benchmark = json.loads(path.read_text(encoding="utf-8"))
    assert stale_benchmark["status"] == "BENCHMARK_SESSION_MISMATCH"
    assert stale_benchmark["candidates"] == []
