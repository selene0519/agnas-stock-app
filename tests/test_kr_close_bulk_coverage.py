import json

from scripts import refresh_kr_close_ohlcv as refresh
from scripts import strategy_observation_candidates as observations


def test_bulk_covers_entire_universe_with_bounded_individual_fallback(tmp_path, monkeypatch):
    day = "2026-12-08"
    monkeypatch.setattr(refresh, "TARGET_DATE", day)
    monkeypatch.setattr(refresh, "REPORTS", tmp_path / "reports")
    monkeypatch.setattr(refresh, "OHLCV_DIR", tmp_path / "ohlcv")
    monkeypatch.setattr(observations, "completed_session", lambda *_args: day)
    monkeypatch.setenv("MONE_KR_CLOSE_OHLCV_LIMIT", "1")
    monkeypatch.setenv("KRX_ID", "test-id")
    monkeypatch.setenv("KRX_PW", "test-password")
    targets = [{"symbol": f"{i:06}", "name": str(i)} for i in range(1, 6)]
    monkeypatch.setattr(refresh, "_target_universe", lambda limit: targets if limit is None else targets[:limit])
    bar = {"date": day, "open": 99, "high": 102, "low": 98, "close": 100, "source": "pykrx_bulk"}
    monkeypatch.setattr(refresh, "_fetch_market_close", lambda: {row["symbol"]: bar for row in targets[:3]})
    monkeypatch.setattr(refresh, "_ensure_pkg", lambda *_args: True)
    fallback_calls = []

    def fetch(symbol, *_args):
        fallback_calls.append(symbol)
        return {**bar, "source": "FinanceDataReader"}

    monkeypatch.setattr(refresh, "_fetch_fdr", fetch)
    refresh.main()
    report = json.loads((refresh.REPORTS / "kr_close_ohlcv_refresh_status.json").read_text(encoding="utf-8"))
    assert fallback_calls == ["000004"]
    assert report["targetCount"] == 5
    assert report["bulkSuccessCount"] == 3
    assert report["bulkStatus"] == "OK"
    assert report["successCount"] == 4
    assert report["fallbackDeferredCount"] == 1
    assert report["status"] == "PARTIAL"
    assert len(list(refresh.OHLCV_DIR.glob("*.csv"))) == 4
