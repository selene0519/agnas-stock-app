"""장전 텔레그램 브리핑의 이벤트 정보가 실행 가능한 형태인지 검증한다."""
from __future__ import annotations

import importlib.util
import json
from io import BytesIO
from pathlib import Path


_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "notify_daily_summary.py"
_SPEC = importlib.util.spec_from_file_location("notify_daily_summary", _SCRIPT)
assert _SPEC and _SPEC.loader
notify = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(notify)


def test_economic_briefing_includes_forecast_previous_and_actual(monkeypatch):
    monkeypatch.setattr(
        notify,
        "_event_rows_for_market",
        lambda market, days=1: [{
            "date": "2026-10-21T08:30:00Z",
            "country": "US",
            "event": "Consumer Price Index",
            "impact": "high",
            "actual": "3.0",
            "forecast": "3.1",
            "previous": "3.2",
            "unit": "%",
        }],
    )

    text = notify.build_economic_section("us")

    assert "Consumer Price Index" in text
    assert "실제 3.0%" in text
    assert "예상 3.1%" in text
    assert "이전 3.2%" in text
    assert "갭 추격을 금지" in text


def test_focus_earnings_marks_candidate_with_estimates(monkeypatch):
    monkeypatch.setattr(
        notify,
        "_focus_earnings_rows",
        lambda market, days=1: [{
            "date": "2026-10-21",
            "symbol": "MONE",
            "name": "MONE Inc",
            "epsEstimate": "1.25",
            "revenueEstimate": "1000000000",
            "hour": "amc",
        }],
    )

    text, symbols = notify.build_earnings_risk_section("us")

    assert "EPS 예상 1.25" in text
    assert "매출 예상 1000000000" in text
    assert "장후" in text
    assert "MONE" in symbols


def test_event_metric_keeps_a_zero_actual_value():
    assert notify._event_metric("실제", 0, "%") == "실제 0%"


def test_watch_candidates_are_never_labelled_today_entries(monkeypatch):
    monkeypatch.setattr(notify, "_collect_recommendations", lambda _market: [{
        "symbol": "TEST", "name": "Test", "mode": "balanced", "horizon": "swing",
        "bucket": "관찰", "current": 100, "entry": 99, "stop": 95, "target": 110, "ev": 1, "score": 70,
    }])
    monkeypatch.setattr(notify, "_finnhub_company_news", lambda *_args: [])
    text = notify.build_recommendation_section("us")
    assert "관찰 후보 · 신규 진입 대기" in text
    assert "오늘 진입 후보 없음" in text
    assert "미장 오늘 진입 후보</b>" not in text


def test_policy_failure_is_not_reported_as_empty_candidates(monkeypatch):
    def failed(_market):
        raise RuntimeError("unavailable")
    monkeypatch.setattr(notify, "_collect_recommendations", failed)
    assert "추천 검증 지연" in notify.build_recommendation_section("us")


def test_collector_rejects_blocked_rows_and_prioritizes_ready_profile(monkeypatch):
    from app.services import recommendation_contract
    base = {"symbol": "TEST", "entry": 100, "stop": 95, "target": 110, "expectedValue": 1, "publicTradeStatus": "TRADE_CANDIDATE", "decisionBucket": "오늘 진입", "executionPlan": {"status": "READY"}}
    def read(_market, mode, horizon):
        if (mode, horizon) == ("conservative", "short"):
            return {"items": [base, {**base, "symbol": "BLOCKED", "isTradeBlocked": True}]}
        return {"items": [{**base, "expectedValue": 99, "executionPlan": {"status": "WATCH"}}]}
    notify._collect_recommendations.cache_clear()
    notify._profile_payloads.cache_clear()
    monkeypatch.setattr(recommendation_contract, "public_recommendations", read)
    try:
        result = notify._collect_recommendations("us")
        assert len(result) == 1
        assert result[0]["bucket"] == "오늘 진입"
        assert result[0]["mode"] == "conservative"
    finally:
        notify._collect_recommendations.cache_clear()
        notify._profile_payloads.cache_clear()


def test_main_returns_nonzero_when_telegram_delivery_fails(monkeypatch):
    monkeypatch.setattr(notify, "_send", lambda _message: False)
    monkeypatch.setattr(notify, "build_observation_messages", lambda _market: ["관찰 목록"])
    monkeypatch.setattr(notify, "build_economic_section", lambda _market: "")
    monkeypatch.setattr(notify, "build_market_news_section", lambda _market: "")
    monkeypatch.setattr(notify, "build_recommendation_section", lambda *_args: "")
    monkeypatch.setattr(notify, "build_earnings_risk_section", lambda _market: ("", set()))
    monkeypatch.setattr(notify.sys, "argv", ["notify_daily_summary.py", "--market", "kr"])

    assert notify.main() == 1


def test_main_marks_a_late_scheduled_briefing(monkeypatch):
    sent: list[str] = []
    monkeypatch.setattr(notify, "_send", lambda message: sent.append(message) or True)
    monkeypatch.setattr(notify, "build_observation_messages", lambda _market: ["관찰 목록"])
    monkeypatch.setattr(notify, "build_economic_section", lambda _market: "")
    monkeypatch.setattr(notify, "build_market_news_section", lambda _market: "")
    monkeypatch.setattr(notify, "build_recommendation_section", lambda *_args: "")
    monkeypatch.setattr(notify, "build_earnings_risk_section", lambda _market: ("", set()))
    monkeypatch.setattr(notify, "DELAY_NOTICE", "⚠️ 예약 지연 도착")
    monkeypatch.setattr(notify.sys, "argv", ["notify_daily_summary.py", "--market", "us"])

    assert notify.main() == 0
    assert "⚠️ 예약 지연 도착" in sent[-1]


def test_strategy_digest_keeps_blocked_names_and_current_lens(monkeypatch, tmp_path):
    basis = "2026-12-07"
    monkeypatch.setattr(notify, "REPORTS", tmp_path)
    counts = {f"{mode}_{horizon}": 0 for mode in notify.MODES for horizon in notify.HORIZONS}
    (tmp_path / "kr_recommendation_gen_status.json").write_text(json.dumps({
        "marketRegime": {"asOf": basis}, "results": counts,
    }), encoding="utf-8")
    profiles = {(mode, horizon): {"items": []} for mode in notify.MODES for horizon in notify.HORIZONS}
    profiles["aggressive", "swing"] = {"status": "ERROR"}
    profiles["balanced", "short"] = {"items": [{
        "symbol": "123456", "name": "회사 & A", "setupReason": "이평선 수렴", "tradeBlockReason": "성과 검증 표본 부족",
        "publicTradeStatus": "NO_TRADE", "decisionBucket": "오늘 진입", "executionPlan": {"status": "WATCH"},
    }]}
    monkeypatch.setattr(notify, "_profile_payloads", lambda _market: profiles)
    lens_rows = [{"symbol": f"{i:06d}", "name": "테스트" * 12, "asOfDate": basis,
                  "setup": "BOTTOM_CATCH", "calibrationGate": "PAPER_ONLY"} for i in range(1, 47)]
    (tmp_path / "regime_lens_candidates_kr.json").write_text(json.dumps({
        "asOfDate": basis, "candidates": lens_rows,
    }), encoding="utf-8")

    messages = notify.build_observation_messages("kr")
    text = "\n".join(messages)
    assert len(messages) > 1 and all(len(message.encode("utf-16-le")) <= 7600 for message in messages)
    assert sum(f"<b>{notify._fmt_mode(mode)}·{notify._fmt_horizon(horizon)}</b>" in text
               for mode, horizon in profiles) == 9
    assert "공격·스윙</b> · 추천 검증 오류" in text
    assert "회사 &amp; A</b> (123456) · 균형·단기 · 발굴 근거 이평선 수렴 · 매수 보류 성과 검증 표본 부족" in text
    assert "국장 렌즈 관찰 46건</b> · 렌즈 자체 검증 통과 0건" in text
    assert text.count("가상 검증 단계") == 46
    assert "오늘 진입 심사 통과" not in text
    assert "확인 대기" in "\n".join(notify._lens_lines("2026-12-08"))


def test_send_retries_plain_text_after_telegram_html_error(monkeypatch):
    class Response(BytesIO):
        status = 200

    calls: list[dict] = []

    def fake_urlopen(request, timeout):
        calls.append(json.loads(request.data))
        if len(calls) == 1:
            raise notify.urllib.error.HTTPError(
                request.full_url, 400, "Bad Request", hdrs=None, fp=None
            )
        return Response(b'{"ok": true, "result": {"message_id": 123}}')

    monkeypatch.setattr(notify, "BOT_TOKEN", "token")
    monkeypatch.setattr(notify, "CHAT_ID", "chat")
    monkeypatch.setattr(notify, "DRY_RUN", False)
    monkeypatch.setattr(notify.urllib.request, "urlopen", fake_urlopen)

    assert notify._send("<b>brief</b> & broken <tag") is True
    assert calls[0]["parse_mode"] == "HTML"
    assert "parse_mode" not in calls[1]


def test_http_200_without_telegram_message_receipt_is_not_success(monkeypatch, capsys):
    response = BytesIO(b'{"ok": false}')
    response.status = 200
    monkeypatch.setattr(notify, "BOT_TOKEN", "test-token")
    monkeypatch.setattr(notify, "CHAT_ID", "test-chat")
    monkeypatch.setattr(notify, "DRY_RUN", False)
    monkeypatch.setattr(notify.urllib.request, "urlopen", lambda *_args, **_kwargs: response)

    assert notify._send("briefing") is False
    assert "확인 ID가 없습니다" in capsys.readouterr().out
