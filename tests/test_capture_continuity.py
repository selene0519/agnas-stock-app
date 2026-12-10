"""Regression tests for daily KR capture receipts and trading-day gaps."""
from __future__ import annotations

import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
TRADING_DAYS = ["2026-09-14", "2026-09-15", "2026-09-16", "2026-09-17", "2026-09-18"]


def _setup(tmp_path: Path, monkeypatch, trading_days: list[str], receipts: dict[str, str]):
    spec = importlib.util.spec_from_file_location(
        "data_freshness_healthcheck", ROOT / "scripts" / "data_freshness_healthcheck.py"
    )
    assert spec is not None and spec.loader is not None
    hc = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hc)
    monkeypatch.setattr(hc, "ROOT", tmp_path)
    monkeypatch.setattr(hc, "NOW", datetime(2026, 9, 18, 12, tzinfo=timezone.utc))

    bars = tmp_path / "data" / "market" / "ohlcv" / "kr_005930_daily.csv"
    bars.parent.mkdir(parents=True)
    bars.write_text("date,close\n" + "".join(f"{day},70000\n" for day in trading_days), encoding="utf-8")

    report = tmp_path / "reports" / "recommendation_capture_status.json"
    report.parent.mkdir()
    report.write_text(json.dumps({
        "runHistory": [
            {"date": day, "market": "kr", "status": status, "eligible": 0}
            for day, status in receipts.items()
        ],
    }), encoding="utf-8")
    return hc


def test_every_trading_day_captured_is_ok_even_with_zero_candidates(tmp_path, monkeypatch) -> None:
    receipts = dict.fromkeys(TRADING_DAYS, "OK")
    hc = _setup(tmp_path, monkeypatch, TRADING_DAYS, receipts)
    name, status, detail, critical = hc._capture_continuity_check()
    assert name == "capture_continuity"
    assert status == "OK", detail
    assert "저장 대상 0건 4일" in detail
    assert critical is False


def test_gap_and_failed_capture_are_caught_even_when_latest_is_fresh(tmp_path, monkeypatch) -> None:
    first, missed, failed, recovered, latest = TRADING_DAYS
    receipts = {first: "OK", failed: "ERROR", recovered: "OK", latest: "OK"}
    hc = _setup(tmp_path, monkeypatch, TRADING_DAYS, receipts)
    _, status, detail, critical = hc._capture_continuity_check()
    assert status == "ERROR", detail
    assert critical is True
    assert missed in detail
    assert failed in detail


def test_single_missing_day_is_warn_not_error(tmp_path, monkeypatch) -> None:
    missed = TRADING_DAYS[1]
    receipts = dict.fromkeys((day for day in TRADING_DAYS if day != missed), "OK")
    hc = _setup(tmp_path, monkeypatch, TRADING_DAYS, receipts)
    _, status, detail, critical = hc._capture_continuity_check()
    assert status == "WARN", detail
    assert missed in detail
    assert critical is False


def test_latest_trading_day_gets_one_day_grace(tmp_path, monkeypatch) -> None:
    receipts = dict.fromkeys(TRADING_DAYS[:-1], "OK")
    hc = _setup(tmp_path, monkeypatch, TRADING_DAYS, receipts)
    _, status, detail, _ = hc._capture_continuity_check()
    assert status == "OK", detail


def test_holidays_are_not_counted_as_missing(tmp_path, monkeypatch) -> None:
    trading = [TRADING_DAYS[0], *TRADING_DAYS[2:]]
    hc = _setup(tmp_path, monkeypatch, trading, dict.fromkeys(trading, "OK"))
    _, status, detail, _ = hc._capture_continuity_check()
    assert status == "OK", detail
    assert "확정 거래일 3일" in detail


def test_trading_days_before_first_receipt_are_not_penalized(tmp_path, monkeypatch) -> None:
    receipts = dict.fromkeys(TRADING_DAYS[-2:], "OK")
    hc = _setup(tmp_path, monkeypatch, TRADING_DAYS, receipts)
    _, status, detail, _ = hc._capture_continuity_check()
    assert status == "OK", detail
    assert "확정 거래일 1일" in detail


def test_absent_receipt_history_keeps_continuity_pending(tmp_path, monkeypatch) -> None:
    hc = _setup(tmp_path, monkeypatch, TRADING_DAYS, {})
    _, status, detail, critical = hc._capture_continuity_check()
    assert status == "WARN", detail
    assert "판정 보류" in detail
    assert critical is False
