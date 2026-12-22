"""
MONE 일일 요약 텔레그램 알림.

추천 데이터 생성 후 자동 호출:
  - 국장/미장 오늘 진입 후보 TOP 3
  - 추천/보유종목 실적발표 일정과 EPS·매출 컨센서스
  - 주요 경제 지표의 발표 시각·예상치·이전치·발표 후 실제치
  - DART 주요 공시

환경변수:
  TELEGRAM_BOT_TOKEN
  TELEGRAM_CHAT_ID
  FINNHUB_API_KEY
  DART_API_KEY
  ALPHA_VANTAGE_KEY
"""
from __future__ import annotations

import csv
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request
import urllib.parse
from collections import Counter
from datetime import datetime, timedelta
from functools import lru_cache
from html import escape, unescape
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

ROOT     = Path(__file__).resolve().parents[1]
REPORTS  = ROOT / "reports"
DATA_DIR = ROOT / "data"
CALENDAR_DIR = DATA_DIR / "calendar"
MODES    = ("conservative", "balanced", "aggressive")
HORIZONS = ("short", "swing", "mid")
OBSERVATION_PREVIEW_LIMIT = 3
BACKEND = ROOT / "mone-web-app" / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

BOT_TOKEN  = os.environ.get("TELEGRAM_BOT_TOKEN", "")
CHAT_ID    = os.environ.get("TELEGRAM_CHAT_ID", "")
FINNHUB_KEY   = os.environ.get("FINNHUB_API_KEY", "")
DART_KEY      = os.environ.get("DART_API_KEY", "")
AV_KEY        = os.environ.get("ALPHA_VANTAGE_KEY", "")
GNEWS_API_KEY = os.environ.get("GNEWS_API_KEY", "")
DRY_RUN       = os.environ.get("NOTIFY_DRY_RUN", "0") == "1"
LIVE_GNEWS    = os.environ.get("MONE_NOTIFY_LIVE_GNEWS", "0") == "1"
DELAY_NOTICE  = os.environ.get("MONE_NOTIFY_DELAY_NOTICE", "").strip()
TG_TIMEOUT    = int(os.environ.get("TELEGRAM_TIMEOUT_SEC", "25"))
TG_RETRIES    = int(os.environ.get("TELEGRAM_RETRY_COUNT", "3"))

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")


# ── 텔레그램 전송 ─────────────────────────────────────────────────────────────

def _send(text: str) -> bool:
    if DRY_RUN:
        print("[DRY_RUN] 전송 생략:\n" + text)
        return True
    if not BOT_TOKEN or not CHAT_ID:
        print("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID 없음 — 전송 생략")
        return False
    def post(body: str, *, html: bool) -> tuple[bool, int | None, int]:
        payload: dict[str, Any] = {
            "chat_id": CHAT_ID,
            "text": body,
            "disable_web_page_preview": True,
        }
        if html:
            payload["parse_mode"] = "HTML"
        data = json.dumps(payload).encode()
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
            data=data,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=TG_TIMEOUT) as r:
                response = json.load(r)
                result = response.get("result") or {}
                message_id = result.get("message_id")
                if r.status == 200 and response.get("ok") is True and type(message_id) is int and message_id > 0:
                    print(f"텔레그램 API 접수: message_id={message_id}")
                    return True, None, 0
                print("텔레그램 응답에 발송 확인 ID가 없습니다")
                return False, r.status, 0
        except urllib.error.HTTPError as e:
            print(f"텔레그램 HTTP 오류: {e.code}")
            retry_after = 0
            if e.code == 429 and e.fp is not None:
                try:
                    retry_after = int(json.load(e).get("parameters", {}).get("retry_after") or 0)
                except (ValueError, TypeError, AttributeError):
                    pass
            return False, e.code, retry_after
        except Exception as e:
            print(f"텔레그램 전송 오류: {type(e).__name__}")
            return False, None, 0

    # 외부 뉴스/공시 제목에는 HTML 예약 문자가 들어갈 수 있다. HTML 해석 오류가
    # 나더라도 당일 브리핑 자체를 잃지 않도록 평문으로 한 번 폴백한다.
    plain_text = unescape(re.sub(r"</?[^>]+>", "", text))
    formatted = True
    for attempt in range(1, max(1, TG_RETRIES) + 1):
        delivered, status, retry_after = post(text if formatted else plain_text, html=formatted)
        if delivered:
            return True
        if status == 400 and formatted:
            print("텔레그램 HTML 해석 오류 — 서식 없는 본문으로 재전송")
            formatted = False
            delivered, status, retry_after = post(plain_text, html=False)
            if delivered:
                return True
        if status is not None and status < 500 and status != 429:
            return False
        if attempt < max(1, TG_RETRIES):
            print(f"텔레그램 전송 재시도({attempt}/{max(1, TG_RETRIES)})")
            if retry_after > TG_TIMEOUT:
                print("텔레그램 재시도 대기 시간이 전송 제한을 넘었습니다")
                return False
            time.sleep(max(retry_after, min(2 * attempt, 5)))
    return False


# ── CSV 읽기 ──────────────────────────────────────────────────────────────────

def _read_csv(path: Path) -> list[dict]:
    if not path.exists():
        return []
    for enc in ("utf-8-sig", "utf-8", "cp949"):
        try:
            with path.open("r", encoding=enc, newline="") as f:
                return list(csv.DictReader(f))
        except Exception:
            continue
    return []


_KR_SYMBOL_NAME_CACHE: dict[str, str] | None = None


def _normalize_kr_symbol(symbol: Any) -> str:
    text = str(symbol or "").strip().upper()
    text = text.replace(".KS", "").replace(".KQ", "")
    if text.isdigit():
        return text.zfill(6)[-6:]
    return text


def _kr_symbol_name_map() -> dict[str, str]:
    global _KR_SYMBOL_NAME_CACHE
    if _KR_SYMBOL_NAME_CACHE is not None:
        return _KR_SYMBOL_NAME_CACHE

    mapping: dict[str, str] = {}
    for path in (
        DATA_DIR / "stock_master_kr.csv",
        DATA_DIR / "symbol_master_kr_full.csv",
        DATA_DIR / "symbol_master_kr_extra.csv",
    ):
        for row in _read_csv(path):
            code = _normalize_kr_symbol(
                row.get("code") or row.get("symbol") or row.get("ticker")
            )
            if not code:
                continue
            name = str(
                row.get("name_kr") or row.get("name") or row.get("companyName") or ""
            ).strip()
            if name and name != code:
                mapping.setdefault(code, name)

    _KR_SYMBOL_NAME_CACHE = mapping
    return mapping


def _display_name(symbol: str, raw_name: Any, market: str) -> str:
    name = str(raw_name or "").strip()
    if market == "kr":
        code = _normalize_kr_symbol(symbol)
        if not name or _normalize_kr_symbol(name) == code:
            return _kr_symbol_name_map().get(code, code)
    return name or str(symbol or "").strip()


def _cached_news_rows(market: str) -> list[dict]:
    return _read_csv(REPORTS / f"news_summary_{market}.csv")


def _row_to_article(row: dict) -> dict:
    return {
        "title": row.get("제목") or row.get("title") or "",
        "headline": row.get("제목") or row.get("headline") or "",
        "source": row.get("출처") or row.get("source") or "",
        "url": row.get("URL") or row.get("url") or "",
        "description": row.get("3줄요약") or row.get("description") or "",
    }


def _num(v: Any) -> float:
    try:
        text = str(v or "").strip()
        if not text:
            return 0.0
        cleaned = re.sub(r"[^0-9.+-]", "", text.replace(",", ""))
        if cleaned in ("", "+", "-", ".", "+.", "-."):
            return 0.0
        return float(cleaned)
    except Exception:
        return 0.0


def _text(v: Any) -> str:
    """알림에서 빈 값/NaN을 일관되게 숨긴다."""
    if v is None:
        return ""
    value = str(v).strip()
    return "" if value.lower() in {"", "nan", "none", "null", "n/a", "-"} else value


def _event_metric(label: str, value: Any, unit: Any = "") -> str:
    value_text = _text(value)
    if not value_text:
        return ""
    unit_text = _text(unit)
    # 공급사가 값 안에 단위를 포함하는 경우 중복 표기를 피한다.
    suffix = unit_text if unit_text and unit_text not in value_text else ""
    return f"{label} {value_text}{suffix}"


def _event_time(raw: Any) -> str:
    """공급사가 준 시각을 보존한다. 시간대가 없으면 임의로 KST/ET라고 단정하지 않는다."""
    text = _text(raw)
    if not text:
        return ""
    # Finnhub ISO timestamp와 단순 날짜 모두 사람이 읽기 쉽게 표시한다.
    text = text.replace("T", " ").replace("Z", " UTC")
    return text[:22]


def _calendar_rows(filename: str) -> list[dict]:
    return _read_csv(CALENDAR_DIR / filename)


# ── 추천 종목 요약 ────────────────────────────────────────────────────────────

@lru_cache(maxsize=2)
def _profile_payloads(market: str) -> dict[tuple[str, str], dict]:
    from app.services.recommendation_contract import public_recommendations

    payloads = {}
    for mode in MODES:
        for horizon in HORIZONS:
            try:
                payloads[mode, horizon] = public_recommendations(market, mode, horizon)
            except Exception as exc:
                print(f"추천 검증 실패 ({market}/{mode}/{horizon}): {type(exc).__name__}")
                payloads[mode, horizon] = {"status": "ERROR"}
    return payloads


def _passes_public_gate(row: dict) -> bool:
    return (
        row.get("publicTradeStatus") == "TRADE_CANDIDATE"
        and not row.get("isTradeBlocked") and not row.get("reviewOnly")
        and row.get("entryAllowed") is not False
        and str(row.get("tradeBlockStatus") or "").upper() not in {"BLOCK", "CAUTION"}
        and _num(row.get("expectedValue") or row.get("ev")) >= 0
    )


@lru_cache(maxsize=2)
def _collect_recommendations(market: str) -> list[dict]:
    """홈·분석과 같은 검증을 통과한 결과만 사용한다."""
    seen: dict[str, dict] = {}
    payloads = _profile_payloads(market)
    if any(payload.get("status") == "ERROR" for payload in payloads.values()):
        raise RuntimeError("추천 검증 응답 오류")
    basis = _text((_report(f"{market}_recommendation_gen_status.json").get("marketRegime") or {}).get("asOf"))[:10]
    if not basis:
        raise RuntimeError("추천 가격 기준일 확인 불가")
    for (mode, horizon), payload in payloads.items():
        if payload.get("observationFallback"):
            continue
        for row in payload.get("items") or []:
            sym = str(row.get("symbol", "")).strip()
            if not sym or _row_basis(row) != basis or not _passes_public_gate(row):
                continue
            ev = _num(row.get("expectedValue") or row.get("ev") or 0)
            score = _num(row.get("finalScore") or row.get("score") or 0)
            bucket = str(row.get("decisionBucket") or "").strip()
            plan = row.get("executionPlan") or {}
            if plan.get("status") != "READY":
                bucket = "관찰"
            key = f"{sym}_{market}"
            rank = (bucket == "오늘 진입", ev)
            if key not in seen or rank > (seen[key]["bucket"] == "오늘 진입", seen[key]["ev"]):
                seen[key] = {
                    "symbol": sym,
                    "name": _display_name(sym, row.get("name") or row.get("companyName"), market),
                    "market": market,
                    "mode": mode,
                    "horizon": horizon,
                    "ev": ev,
                    "score": score,
                    "entry": _num(row.get("entry") or row.get("entryPrice") or 0),
                    "stop": _num(row.get("stop") or row.get("stopPrice") or 0),
                    "target": _num(row.get("target") or row.get("targetPrice") or 0),
                    "current": _num(row.get("currentPrice") or 0),
                    "bucket": bucket,
                    "validUntil": plan.get("validUntil"),
                    "cancelCondition": plan.get("cancelCondition"),
                }
    return sorted(seen.values(), key=lambda x: x["ev"], reverse=True)


def _collect_focus_symbols(market: str) -> set[str]:
    """오늘 알림에서 실제로 의사결정할 추천·보유 종목만 이벤트 대상으로 삼는다."""
    try:
        recommendations = _collect_recommendations(market)
    except Exception:
        recommendations = []
    symbols = {
        str(item.get("symbol") or "").strip().upper()
        for item in recommendations
        if str(item.get("symbol") or "").strip()
    }
    for path in (ROOT / f"holdings_{market}.csv", DATA_DIR / f"holdings_{market}.csv"):
        for row in _read_csv(path):
            symbol = str(row.get("symbol") or row.get("ticker") or "").strip().upper()
            if symbol:
                symbols.add(symbol)
    return symbols


def _event_rows_for_market(market: str, days: int = 1) -> list[dict]:
    """Finnhub 실시간 캘린더를 우선하고, 장애 시 저장된 캘린더로 안전하게 폴백한다."""
    today = datetime.now()
    end = today + timedelta(days=days)
    data = _finnhub_get(
        f"/calendar/economic?from={today.strftime('%Y-%m-%d')}&to={end.strftime('%Y-%m-%d')}"
    )
    rows: list[dict] = []
    if isinstance(data, dict):
        for item in data.get("economicCalendar") or []:
            country = _text(item.get("country")).upper()
            # 국장 브리핑은 한국 지표와 미국의 고영향 지표, 미장 브리핑은 미국 지표를 표시한다.
            is_relevant = country == "US" if market == "us" else country in {"KR", "KOREA", "US"}
            if not is_relevant:
                continue
            rows.append({
                "date": _text(item.get("time") or item.get("date")),
                "country": country,
                "event": _text(item.get("event")),
                "impact": _text(item.get("impact")).lower() or "unknown",
                "actual": _text(item.get("actual")),
                "forecast": _text(item.get("estimate")),
                "previous": _text(item.get("prev")),
                "unit": _text(item.get("unit")),
                "source": "finnhub_live",
            })
    if rows:
        return rows

    # API 키/네트워크 장애에서도 오래된 추천을 매수 근거로 삼지 않도록, 캘린더가 있으면 출처를 표기한다.
    country_set = {"US"} if market == "us" else {"KR", "KOREA", "US"}
    return [
        row for row in _calendar_rows("macro_calendar.csv")
        if _text(row.get("country")).upper() in country_set
        and _text(row.get("date"))[:10] <= end.strftime("%Y-%m-%d")
        and _text(row.get("date"))[:10] >= today.strftime("%Y-%m-%d")
    ]


def _fmt_mode(m: str) -> str:
    return {"conservative": "보수", "balanced": "균형", "aggressive": "공격"}.get(m, m)

def _fmt_horizon(h: str) -> str:
    return {"short": "단기", "swing": "스윙", "mid": "중기"}.get(h, h)

def _fmt_price(v: float, market: str) -> str:
    if v <= 0:
        return "-"
    return f"${v:,.2f}" if market == "us" else f"{round(v):,}원"


_PLAN_REASONS = {
    "PLAN_EXPIRED": "진입 유효기한 경과",
    "INVALID_PRICE_PLAN": "진입·손절·목표가 확인 필요",
    "PLAN_TIMESTAMP_UNAVAILABLE": "발행 시각 확인 불가",
    "FUTURE_PLAN_TIMESTAMP": "발행 시각 검증 대기",
    "SESSION_CALENDAR_UNAVAILABLE": "거래일 확인 불가",
    "REQUESTED_PROFILE_UNAVAILABLE": "해당 전략 데이터 미확인",
    "WAIT_FOR_NEXT_BRIEFING": "다음 장전 브리핑에서 조건 재평가",
}


def _report(name: str) -> dict:
    try:
        data = json.loads((REPORTS / name).read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _safe_text(value: Any, limit: int = 135) -> str:
    return escape(" ".join(_text(value).split())[:limit], quote=False)


_FILTER_REASONS = {
    "REGIME_SCORE_FLOOR": "장세별 점수 미달",
    "MARKET_MODE_DISABLED": "현 장세 전략 비활성",
    "PROFILE_MISMATCH": "전략 조건 불일치",
    "NEGATIVE_EV": "음수 기대수익",
    "MA_TREND": "이평 추세 미충족",
    "RSI_RANGE": "RSI 조건 미충족",
    "VOLUME": "거래량 조건 미충족",
    "MA20_DISTANCE": "20일선 이격 조건 미충족",
    "RISK_REWARD": "손익비 미달",
    "BULL_CANDLE_QUALITY": "양봉 조건 미충족",
    "GAP_CHASE_RISK": "갭 추격 위험",
    "SECTOR_LIMIT": "업종 비중 제한",
    "A_ma_align": "이평 정배열 미충족",
}


def _strategy_rejection(generation: dict, strategy: str) -> str:
    stages = (generation.get("filterStages") or {}).get(strategy) or {}
    ranked = sorted(
        ((key, count) for key, count in stages.items()
         if key not in {"PUBLISHED", "NOT_REACHED_AFTER_LIMIT"} and isinstance(count, int) and count > 0),
        key=lambda pair: pair[1], reverse=True,
    )
    return _safe_text(_FILTER_REASONS.get(ranked[0][0], ranked[0][0])) if ranked else ""


def _measured_pct(value: Any, *, fraction: bool = False, signed: bool = False) -> str:
    """Missing performance evidence must never look like a measured zero."""
    if value is None or isinstance(value, bool):
        return "미확인"
    try:
        number = float(value) * (100 if fraction else 1)
    except (ValueError, TypeError):
        return "미확인"
    if not math.isfinite(number):
        return "미확인"
    return f"{number:+.2f}%" if signed else f"{number:.1f}%"


def _performance_lines(market: str) -> list[str]:
    wins = _report("strategy_win_rates.json")
    verified = (wins.get("byMarket") or {}).get(market) or {}
    nav = _report("strategy_sleeve_nav_v2.json")
    sleeves = (nav.get("byMarket") or {}).get(market) or {}
    lines = ["<b>📊 검증 성과</b>"]
    if not verified and not sleeves:
        return lines + ["  시장별 정산·가상매매 자료 확인 대기"]
    if verified.get("totalSamples"):
        lines.append(f"정산 {verified['totalSamples']}건 · 실측 승률 {_measured_pct(verified.get('overallWinRate'), fraction=True)}")
    else:
        lines.append("정산 표본 확인 대기")
    results = [v for v in sleeves.values() if isinstance(v.get("trades"), int) and v["trades"] > 0
               and isinstance(v.get("totalReturnPct"), (int, float)) and math.isfinite(v["totalReturnPct"])]
    if results:
        positive = sum(v["totalReturnPct"] > 0 for v in results)
        negative = sum(v["totalReturnPct"] < 0 for v in results)
        incomplete = sum(v.get("valuationStatus") == "INCOMPLETE" for v in results)
        lines.append(f"비용 반영 가상계좌 · 양수 {positive} / 음수 {negative}전략"
                     f" · 평가 불완전 {incomplete}전략")
        best = max(v["totalReturnPct"] for v in results)
        worst = min(v["totalReturnPct"] for v in results)
        lines.append(f"누적수익률 범위 {_measured_pct(worst, signed=True)} ~ {_measured_pct(best, signed=True)} (평가종료분)")
    else:
        lines.append("가상계좌 평가 표본 없음" if sleeves else "가상계좌 자료 확인 대기")
    lines.append("<a href='https://github.com/selene0519/agnas-stock-app/blob/main/reports/strategy_win_rates.json'>9전략 승률·평균손익</a> · "
                 "<a href='https://github.com/selene0519/agnas-stock-app/blob/main/reports/strategy_sleeve_nav_v2.json'>가상계좌 상세</a>")
    return lines


def _health_lines() -> list[str]:
    health = _report("data_freshness_status.json")
    shadow = _report("self_correction_shadow.json")
    promotion = _report("self_correction_promotion.json")
    summary = shadow.get("summary") or {}
    lines = ["<b>⚙️ 신선도·자가보정</b>"]
    health_label = {"OK": "정상", "WARN": "주의", "ERROR": "오류", "STALE": "지연"}.get(health.get("overall"))
    updated = _text(health.get("generatedAt"))
    if updated:
        try:
            stamp = datetime.fromisoformat(updated.replace("Z", "+00:00"))
            if stamp.tzinfo is not None:
                updated = stamp.astimezone(ZoneInfo("Asia/Seoul")).strftime("%m/%d %H:%M KST")
        except ValueError:
            pass
    lines.append(f"전체 데이터 검사 {health_label or '확인 대기'} · {_safe_text(updated, 24) or '미기록'}")
    warnings = [check for check in health.get("checks") or [] if check.get("status") not in ("OK", None)
                and (check.get("name") != "local_collector_run" or check.get("critical"))]
    if warnings:
        lines.append(f"주의·오류 {len(warnings)}건 · <a href='https://github.com/selene0519/agnas-stock-app/blob/main/reports/data_freshness_status.json'>검사 상세</a>")
    if shadow and promotion:
        state = "검증 단계·신규 적용 없음" if promotion.get("status") == "SHADOW_ONLY" else _safe_text(promotion.get("status"))
        lines.append(f"자가보정 {state or '상태 미확인'} · 평가 {summary.get('settledPredictions', '미확인')}건"
                     f" · 적용 인증서 {len(promotion.get('certificates') or [])}건")
    else:
        lines.append("자가보정 결과 확인 대기")
    return lines


def _row_basis(row: dict) -> str:
    return _text(row.get("dataDate") or row.get("ohlcvLatestDate") or row.get("latestDataDate")
                 or row.get("asOfDate") or row.get("priceSourceDate"))[:10]


def _pages(header: str, lines: list[str]) -> list[str]:
    messages = []
    message = header
    for line in lines:
        if len((message + "\n" + line).encode("utf-16-le")) > 7600:
            messages.append(message)
            message = header
        message += "\n" + line
    messages.append(message)
    return messages


def _lens_lines(basis: str) -> list[str]:
    lens = _report("regime_lens_candidates_kr.json")
    close_status = _report("kr_close_ohlcv_refresh_status.json")
    coverage = []
    if close_status.get("date") == basis and close_status.get("source") == "KIS_KRX_CLOSE":
        collected = int(_num(close_status.get("successCount")))
        total = int(_num(close_status.get("targetCount")))
        held = int(_num(close_status.get("holdingsPending")))
        coverage.append(f"  KIS 국장 일봉 {collected}/{total}종목 · 미수집 {max(0, total - collected)}종목")
        if held:
            coverage.append(f"  보유 종목 중 일봉 미수집 {held}종목")
    if not basis or lens.get("asOfDate") != basis or not isinstance(lens.get("candidates"), list):
        return ["<b>국장 렌즈</b> · 기준일에 맞는 결과 확인 대기", *coverage]
    candidates = [row for row in lens["candidates"] if isinstance(row, dict) and row.get("symbol")]
    rows = [row for row in candidates if row.get("asOfDate") == basis]
    passed = sum(row.get("calibrationGate") == "ACTIVE" for row in rows)
    lines = [f"<b>국장 렌즈 관찰 {len(rows)}건</b> · 렌즈 자체 검증 통과 {passed}건 · 진입 가능 {sum(row.get('actionable') is True for row in rows)}건", *coverage]
    checked = (lens.get("coverage") or {}).get("currentSymbols")
    if len(candidates) != len(rows):
        lines.append(f"  종목 시세 기준일 불일치 {len(candidates) - len(rows)}건 제외")
    if not rows:
        if lens.get("status") not in (None, "OK") or checked == 0:
            lines.append("  당일 일봉 또는 지수 데이터가 부족해 렌즈 평가 대기")
        elif isinstance(checked, int):
            lines.append(f"  평가 가능 {checked}종목 중 렌즈 기술 조건 충족 0종목")
        else:
            lines.append("  현재 렌즈의 기술 조건을 충족한 종목 없음")
    setup_reasons = {"BOTTOM_CATCH": "RSI·20일선 이격 기준 반등 탐색", "BREAKOUT": "이동평균 정배열·최근 고점 접근"}
    gate_reasons = {"ACTIVE": "최종 매수 심사는 별도", "PAPER_ONLY": "가상 검증 단계",
                    "INSUFFICIENT_SAMPLE": "자가보정 표본 부족", "SUPPRESSED_LOW_EDGE": "자가보정 수익성 기준 미달"}
    groups: dict[tuple[str, str], list[dict]] = {}
    for row in rows:
        setup = setup_reasons.get(row.get("setup"), row.get("setup")) or "발굴 근거 미기록"
        gate = row.get("calibrationGate")
        reason = gate_reasons.get(gate) or (f"렌즈 검증 {gate}" if gate else "렌즈 검증 상태 미기록")
        groups.setdefault((setup, reason), []).append(row)
    for (setup, reason), group in list(groups.items())[:3]:
        row = group[0]
        name = _safe_text(_display_name(row['symbol'], row.get('name'), 'kr'), 30)
        extra = f" 외 {len(group) - 1}건" if len(group) > 1 else ""
        lines.append(f"• {name} ({_safe_text(row['symbol'], 15)}){extra} · {_safe_text(setup, 40)} · {_safe_text(reason, 35)}")
    if rows:
        lines.append("<a href='https://github.com/selene0519/agnas-stock-app/blob/main/reports/regime_lens_candidates_kr.json'>전체 렌즈 후보·종목별 가격 및 근거</a>")
    return lines


def build_observation_messages(market: str) -> list[str]:
    generation = _report(f"{market}_recommendation_gen_status.json")
    regime = generation.get("marketRegime") or {}
    basis = _text(regime.get("asOf"))[:10]
    market_name = "🇰🇷 국장" if market == "kr" else "🇺🇸 미장"
    header = f"<b>MONE {market_name} 장전 브리핑</b> · {basis or '기준일 미확인'}"
    if DELAY_NOTICE:
        header += f"\n{_safe_text(DELAY_NOTICE)}"

    coverage = generation.get("scanCoverage") or {}
    lines = [f"장세 {_safe_text(regime.get('label') or regime.get('regime')) or '확인 대기'}"]
    if coverage.get("configuredUniverseSymbols") is not None:
        lines[0] += f" · 일봉 {coverage.get('ohlcvEligibleSymbols', '미확인')}/{coverage['configuredUniverseSymbols']}종목"
    results = generation.get("results") or {}
    profiles = _profile_payloads(market)
    mode_lines: list[str] = []
    rejection_reasons: Counter[str] = Counter()
    observations: dict[tuple[int, str, str, str], list[str]] = {}
    approved_total = 0
    published_total = sum(count for count in results.values() if isinstance(count, int))
    pending_profiles = 0
    stale_count = 0
    for mode in MODES:
        horizons = []
        for horizon in HORIZONS:
            strategy = f"{_fmt_mode(mode)}·{_fmt_horizon(horizon)}"
            key = f"{mode}_{horizon}"
            published = results.get(key)
            payload = profiles.get((mode, horizon), {"status": "ERROR"})
            if payload.get("status") == "ERROR" or published is None:
                pending_profiles += 1
                horizons.append(f"{_fmt_horizon(horizon)} {published if published is not None else '?'}/확인대기")
                continue
            rows = [row for row in payload.get("items") or [] if row.get("symbol")]
            fallback = bool(payload.get("observationFallback"))
            current = [row for row in rows if basis and _row_basis(row) == basis]
            stale_count += len(rows) - len(current)
            approved = [row for row in current if not fallback and _passes_public_gate(row)
                        and row.get("decisionBucket") == "오늘 진입" and (row.get("executionPlan") or {}).get("status") == "READY"]
            approved_total += len(approved)
            horizons.append(f"{_fmt_horizon(horizon)} {published}/{len(approved)}")
            reason = _strategy_rejection(generation, key)
            if reason:
                rejection_reasons[reason] += 1
            for row in current:
                symbol = _safe_text(row["symbol"], 15)
                name = _safe_text(_display_name(row["symbol"], row.get("name") or row.get("companyName"), market), 30)
                label = name if name.upper() == symbol.upper() else f"{name} ({symbol})"
                if row in approved:
                    state = "진입 심사 통과"
                    state += (f" · 진입 {_fmt_price(_num(row.get('entry')), market)}"
                              f" / 손절 {_fmt_price(_num(row.get('stop')), market)}"
                              f" / 목표 {_fmt_price(_num(row.get('target')), market)}")
                    if _text(row.get("expectedValue")):
                        state += f" · EV {_measured_pct(row['expectedValue'], signed=True)}"
                    valid_until = _text((row.get("executionPlan") or {}).get("validUntil"))
                    if valid_until:
                        try:
                            expiry = datetime.fromisoformat(valid_until).astimezone(ZoneInfo("Asia/Seoul"))
                            state += f" · {expiry:%m/%d %H:%M}까지"
                        except ValueError:
                            pass
                    priority = 0
                else:
                    plan = row.get("executionPlan") or {}
                    plan_reason = next((_PLAN_REASONS[code] for code in plan.get("reasonCodes") or [] if code in _PLAN_REASONS), "")
                    hold = (row.get("tradeBlockReason") or row.get("actionAdjustmentReason")
                            or ("추정 기대수익이 음수" if _num(row.get("expectedValue")) < 0 else "")
                            or plan_reason or row.get("timingReason") or "최종 심사 통과 미확인")
                    if row.get("referencePlanStatus") == "REBUILT_REVIEW_PLAN":
                        hold = "기준가 변경으로 관찰 전용"
                    state = f"매수 보류 · {_safe_text(hold, 55)}"
                    priority = 2 if fallback else 1
                basis_text = (row.get("bearSurvivorReason") or row.get("setupReason") or row.get("finReason") or row.get("setupBucket"))
                chart = row.get("chartSignalSummary")
                if not basis_text and isinstance(chart, dict):
                    basis_text = {"none": "확정 차트 신호 없음", "developing": "차트 신호 형성 중",
                                  "confirmed": "차트 신호 확인"}.get(chart.get("status"))
                reason_text = _safe_text(basis_text, 55) or "발굴 근거 미기록"
                group = observations.setdefault((priority, label, state, reason_text), [])
                if strategy not in group:
                    group.append(strategy)
        mode_lines.append(f"{_fmt_mode(mode)} | " + " · ".join(horizons))

    decision = f"<b>추천 발행 {published_total} · 진입 심사 통과 {approved_total}건</b> · 전략별 합계"
    if pending_profiles or not basis:
        decision += " · 일부 확인 대기"
    lines.append(decision)
    lines.extend(["<b>9전략 (발행/진입)</b>", *mode_lines])
    if rejection_reasons:
        summary = ", ".join(f"{reason} ({count}전략)" for reason, count in rejection_reasons.most_common(2))
        lines.append(f"주요 차단 · {summary}")
    if stale_count:
        lines.append(f"기준일 불일치/미확인 후보 {stale_count}건 제외 (전략별 합계)")

    if observations:
        lines.append("\n<b>주요 후보·판단 근거</b>")
        seen: set[str] = set()
        preview_limit = OBSERVATION_PREVIEW_LIMIT if approved_total or published_total else 2
        for (_, label, state, reason), strategies in sorted(observations.items(), key=lambda item: item[0][0]):
            if label in seen:
                continue
            seen.add(label)
            profile = strategies[0] + (f" 외 {len(strategies) - 1}전략" if len(strategies) > 1 else "")
            lines.append(f"• <b>{label}</b> · {profile}\n  {state} / {reason}")
            if len(seen) >= preview_limit:
                break
        if len({key[1] for key in observations}) > len(seen):
            lines.append("전체 전략 후보는 하단 MONE 앱에서 확인")
    if market == "kr":
        lines.extend(["", *_lens_lines(basis)])
    lines.extend(["", *_performance_lines(market), "", *_health_lines()])
    return _pages(header, lines)


def build_recommendation_section(
    market: str, earnings_risk_symbols: set[str] | None = None
) -> str:
    label = "🇰🇷 국장" if market == "kr" else "🇺🇸 미장"
    try:
        items = _collect_recommendations(market)
    except Exception as exc:
        print(f"추천 검증 실패: {type(exc).__name__}")
        return f"{label} 추천 검증 지연 · 진입 판단 보류\n검증 결과를 불러오지 못했습니다. 종목 없음과 구분해 확인이 필요합니다.\n"
    top = [i for i in items if i["bucket"] == "오늘 진입"][:3]
    observation = not top
    if observation:
        top = items[:3]

    if not top:
        return f"{label} 오늘 진입 후보 없음\n"

    lines = [f"<b>{label} {'관찰 후보 · 신규 진입 대기' if observation else '오늘 진입 후보'}</b>"]
    if observation:
        lines.append("오늘 진입 후보 없음 · 다음 장전 브리핑에서 조건을 다시 평가합니다.")
    for i, r in enumerate(top, 1):
        tag = "🟢" if r["bucket"] == "오늘 진입" else "🟡"
        lines.append(
            f"{tag} {i}. <b>{r['name']}</b> ({r['symbol']})"
            f" [{_fmt_mode(r['mode'])} · {_fmt_horizon(r['horizon'])}]"
        )
        if r["current"] > 0:
            lines.append(f"   현재 {_fmt_price(r['current'], market)}")
        lines.append(
            f"   진입 {_fmt_price(r['entry'], market)} "
            f"| 손절 {_fmt_price(r['stop'], market)} "
            f"| 목표 {_fmt_price(r['target'], market)}"
        )
        lines.append(f"   EV <b>{r['ev']:+.1f}%</b>  점수 {r['score']:.0f}점")
        if r.get("validUntil"):
            expiry = datetime.fromisoformat(r["validUntil"]).astimezone(ZoneInfo("Asia/Seoul"))
            lines.append(f"   유효기한 {expiry:%m/%d %H:%M} KST")
        if r.get("cancelCondition"):
            lines.append(f"   취소: {r['cancelCondition']}")
        if str(r["symbol"]).upper() in (earnings_risk_symbols or set()):
            lines.append("   ⚠️ 오늘/익일 실적 일정: 신규 진입은 실적 위험을 반영해 보수적으로")

        # 종목별 최신 뉴스 1줄
        news_list = (
            _finnhub_company_news(r["symbol"]) if market == "us"
            else _gnews_company_news(r["name"], r["symbol"])
        )
        if news_list:
            art   = news_list[0]
            title = _shorten(art.get("headline") or art.get("title") or "", 50)
            src   = art.get("source") or ""
            if isinstance(src, dict):
                src = src.get("name", "")
            if title:
                lines.append(f"   📰 <i>{title}</i>" + (f" ({src})" if src else ""))

    return "\n".join(lines)


# ── 종목별 뉴스 + 시장 뉴스 ──────────────────────────────────────────────────

def _finnhub_company_news(symbol: str, days: int = 3) -> list[dict]:
    """Finnhub 종목별 최신 뉴스 (미장용)."""
    if not FINNHUB_KEY:
        return []
    today = datetime.now()
    frm   = (today - timedelta(days=days)).strftime("%Y-%m-%d")
    to    = today.strftime("%Y-%m-%d")
    data  = _finnhub_get(f"/company-news?symbol={symbol}&from={frm}&to={to}")
    if not data or not isinstance(data, list):
        return []
    return data[:2]


def _gnews_company_news(name: str, symbol: str) -> list[dict]:
    """GNews 종목별 최신 뉴스 (국장용)."""
    cached = []
    needle_name = str(name or "").strip()
    needle_symbol = str(symbol or "").strip()
    for row in _cached_news_rows("kr"):
        haystack = " ".join(str(row.get(k, "")) for k in ("종목코드", "종목명", "제목", "3줄요약"))
        if (needle_symbol and needle_symbol in haystack) or (needle_name and needle_name in haystack):
            cached.append(_row_to_article(row))
    if cached:
        return cached[:2]
    if not LIVE_GNEWS:
        return []
    if not GNEWS_API_KEY:
        return []
    query = urllib.parse.quote(name or symbol)
    url = (
        f"https://gnews.io/api/v4/search"
        f"?q={query}&lang=ko&max=2&apikey={GNEWS_API_KEY}"
    )
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "MONE/1.0"})
        with urllib.request.urlopen(req, timeout=8) as r:
            data = json.loads(r.read())
        return data.get("articles", [])[:2]
    except Exception:
        return []


def _finnhub_market_news(category: str = "general") -> list[dict]:
    """Finnhub 시장 전체 뉴스."""
    data = _finnhub_get(f"/news?category={category}")
    if not data or not isinstance(data, list):
        return []
    return data[:4]


def _gnews_market_news() -> list[dict]:
    """GNews 국장 시장 뉴스."""
    cached = [_row_to_article(row) for row in _cached_news_rows("kr")]
    if cached:
        return cached[:4]
    if not LIVE_GNEWS:
        return []
    if not GNEWS_API_KEY:
        return []
    url = (
        f"https://gnews.io/api/v4/top-headlines"
        f"?topic=business&lang=ko&country=kr&max=4&apikey={GNEWS_API_KEY}"
    )
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "MONE/1.0"})
        with urllib.request.urlopen(req, timeout=8) as r:
            data = json.loads(r.read())
        return data.get("articles", [])[:4]
    except Exception:
        return []


def _shorten(text: str, max_len: int = 50) -> str:
    text = str(text or "").strip()
    return text if len(text) <= max_len else text[:max_len - 1] + "…"


def build_stock_news_for(items: list[dict], market: str) -> str:
    """추천 종목별 최신 뉴스 1줄씩."""
    lines = []
    for r in items[:3]:
        sym  = r["symbol"]
        name = r["name"]
        news_list = (
            _finnhub_company_news(sym) if market == "us"
            else _gnews_company_news(name, sym)
        )
        if not news_list:
            continue
        art = news_list[0]
        title = _shorten(
            art.get("headline") or art.get("title") or "", 50
        )
        src = art.get("source") or art.get("source", {})
        if isinstance(src, dict):
            src = src.get("name", "")
        if title:
            lines.append(f"   📰 <i>{title}</i> ({src})")
        # 해당 종목 섹션 아래 삽입될 수 있도록 종목명 태그
        r["_news_line"] = lines[-1] if lines else ""
    return ""  # 종목 카드 안에 삽입하는 방식으로 변경


def build_market_news_section(market: str) -> str:
    """전일 장후부터 장전까지의 시장 뉴스 요약."""
    if market == "us":
        articles = _finnhub_market_news("general")
        label = "🌐 <b>전일 장후·장전 미장 핵심 뉴스</b>"
    else:
        articles = _gnews_market_news()
        label = "🌐 <b>전일 장후·장전 국장 핵심 뉴스</b>"

    if not articles:
        return ""

    lines = [f"\n{label}"]
    for art in articles[:4]:
        title = _shorten(
            art.get("headline") or art.get("title") or "", 55
        )
        src = art.get("source") or ""
        if isinstance(src, dict):
            src = src.get("name", "")
        if title:
            lines.append(f"  • {title}" + (f" ({src})" if src else ""))
    return "\n".join(lines) if len(lines) > 1 else ""


# ── Alpha Vantage 실적 캘린더 (KR) ───────────────────────────────────────────

def build_kr_earnings_section() -> str:
    """Alpha Vantage EARNINGS_CALENDAR로 국장 실적발표 일정 조회.
    KRX 종목은 005930.KS (KOSPI) / 000660.KQ (KOSDAQ) 형태.
    """
    if not AV_KEY:
        return ""
    today = datetime.now()
    end   = today + timedelta(days=14)

    # 추천/보유 종목 심볼 수집
    symbols: list[str] = []
    for mode in MODES:
        for horizon in HORIZONS:
            for row in _read_csv(REPORTS / f"mone_v36_final_recommendations_kr_{mode}_{horizon}.csv"):
                s = str(row.get("symbol", "")).strip()
                if s and s not in symbols:
                    symbols.append(s)
    holdings_path = ROOT / "holdings_kr.csv"
    for row in _read_csv(holdings_path):
        s = str(row.get("symbol", "")).strip()
        if s and s not in symbols:
            symbols.append(s)

    if not symbols:
        return ""

    hits: list[dict] = []
    # 각 종목별로 조회 (상위 15개만 — API 호출 횟수 절약)
    for sym in symbols[:15]:
        # KOSPI: 6자리 → .KS, KOSDAQ 종목은 구분이 어려워 .KS 우선
        av_sym = f"{sym}.KS"
        url = (
            f"https://www.alphavantage.co/query"
            f"?function=EARNINGS_CALENDAR&symbol={av_sym}&horizon=3month&apikey={AV_KEY}"
        )
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "MONE/1.0"})
            with urllib.request.urlopen(req, timeout=8) as r:
                content = r.read().decode("utf-8")
            # CSV 형식으로 반환됨
            reader = csv.DictReader(content.splitlines())
            for row in reader:
                report_date = row.get("reportDate", "")
                if not report_date:
                    continue
                try:
                    rd = datetime.strptime(report_date, "%Y-%m-%d")
                except Exception:
                    continue
                if today <= rd <= end:
                    hits.append({
                        "symbol": sym,
                        "name": row.get("name", sym),
                        "date": report_date,
                        "estimate": row.get("estimate", ""),
                        "currency": row.get("currency", "KRW"),
                    })
        except Exception:
            continue

    if not hits:
        return ""

    hits.sort(key=lambda x: x["date"])
    lines = ["\n📅 <b>국장 실적발표 일정 (2주 이내)</b>"]
    for h in hits[:6]:
        est = f" — EPS 예상 {h['estimate']}" if h.get("estimate") else ""
        lines.append(f"  • {h['date']} <b>{h['name']}</b> ({h['symbol']}){est}")
    return "\n".join(lines)


# ── Finnhub 실적 캘린더 (US) ─────────────────────────────────────────────────

def _finnhub_get(path: str) -> Any:
    if not FINNHUB_KEY:
        return None
    url = f"https://finnhub.io/api/v1{path}&token={FINNHUB_KEY}"
    try:
        with urllib.request.urlopen(url, timeout=10) as r:
            return json.loads(r.read())
    except Exception as e:
        print(f"Finnhub 오류: {e}")
        return None


def _av_us_earnings(today: datetime, end: datetime) -> list[dict]:
    """Alpha Vantage로 미장 실적발표 조회 (Finnhub 폴백용)."""
    if not AV_KEY:
        return []
    today_s = today.strftime("%Y-%m-%d")
    end_s   = end.strftime("%Y-%m-%d")
    # 심볼 없이 전체 조회 → US 주요 종목 CSV 반환
    url = f"https://www.alphavantage.co/query?function=EARNINGS_CALENDAR&horizon=3month&apikey={AV_KEY}"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "MONE/1.0"})
        with urllib.request.urlopen(req, timeout=10) as r:
            content = r.read().decode("utf-8")
        results = []
        for row in csv.DictReader(content.splitlines()):
            sym = str(row.get("symbol", ""))
            rd  = str(row.get("reportDate", "")).strip()
            # KR 종목(.KS/.KQ) 제외, US 종목만
            if ".KS" in sym or ".KQ" in sym or not rd:
                continue
            if today_s <= rd <= end_s:
                est = row.get("estimate", "")
                if est:
                    results.append({
                        "date": rd,
                        "symbol": sym,
                        "estimate": est,
                        "currency": row.get("currency", "USD"),
                    })
        return sorted(results, key=lambda x: x["date"])[:8]
    except Exception as e:
        print(f"Alpha Vantage US 폴백 오류: {e}")
        return []


def build_earnings_section() -> str:
    today = datetime.now()
    end   = today + timedelta(days=5)

    # 1차: Finnhub
    data  = _finnhub_get(
        f"/calendar/earnings?from={today.strftime('%Y-%m-%d')}&to={end.strftime('%Y-%m-%d')}"
    )
    important = []
    source = "Finnhub"
    if data:
        all_items = data.get("earningsCalendar", []) or []
        important = [
            x for x in all_items
            if x.get("epsEstimate") and abs(_num(x.get("epsEstimate"))) > 0
        ][:8]

    # 2차: Finnhub 실패 또는 결과 없으면 Alpha Vantage 폴백
    if not important:
        print("Finnhub 미장 실적 없음 → Alpha Vantage 폴백")
        av_items = _av_us_earnings(today, end)
        if av_items:
            source = "Alpha Vantage"
            lines = [f"\n📅 <b>이번 주 미장 실적발표</b> <i>(via {source})</i>"]
            for x in av_items:
                lines.append(f"  • {x['date']} <b>{x['symbol']}</b> — EPS 예상 ${x['estimate']}")
            return "\n".join(lines)
        return ""

    lines = [f"\n📅 <b>이번 주 미장 실적발표</b>"]
    for x in important:
        date = x.get("date", "")
        sym  = x.get("symbol", "")
        eps  = x.get("epsEstimate")
        hour = "장전" if x.get("hour") == "bmo" else ("장후" if x.get("hour") == "amc" else "")
        tag  = f" ({hour})" if hour else ""
        lines.append(f"  • {date} <b>{sym}</b>{tag} — EPS 예상 ${eps}")
    return "\n".join(lines)


def build_economic_section(market: str) -> str:
    """오늘 장에 영향을 줄 지표를 예상치·이전치·실제치까지 포함해 보여준다."""
    rows = _event_rows_for_market(market, days=1)
    high = [
        row for row in rows
        if _text(row.get("event"))
        and _text(row.get("impact")).lower() in {"high", "critical"}
    ][:5]
    if not high:
        return ""

    lines = ["\n📊 <b>오늘의 고영향 경제 일정</b>"]
    for row in high:
        when = _event_time(row.get("date")) or "시각 미확인"
        event = _text(row.get("event"))
        country = _text(row.get("country")) or ("US" if market == "us" else "KR")
        metrics = [
            _event_metric("실제", row.get("actual"), row.get("unit")),
            _event_metric("예상", row.get("forecast"), row.get("unit")),
            _event_metric("이전", row.get("previous"), row.get("unit")),
        ]
        metrics = [metric for metric in metrics if metric]
        detail = " / ".join(metrics) if metrics else "컨센서스·이전치 수집 대기"
        lines.append(f"  • {when} [{country}] <b>{event}</b> — {detail}")

    # 이 문구는 알림을 단순한 일정표가 아닌 실행 제약으로 만든다.
    lines.append("  ↳ 고영향 발표 전·직후에는 갭 추격을 금지하고, 아래 진입가 범위 안에서만 주문합니다.")
    return "\n".join(lines)


def _focus_earnings_rows(market: str, days: int = 1) -> list[dict]:
    """오늘·익일의 추천/보유종목 실적만 선별한다. 넓은 시장 실적 목록으로 알림을 채우지 않는다."""
    today = datetime.now()
    end = today + timedelta(days=days)
    symbols = _collect_focus_symbols(market)
    rows: list[dict] = []

    if market == "us":
        data = _finnhub_get(
            f"/calendar/earnings?from={today.strftime('%Y-%m-%d')}&to={end.strftime('%Y-%m-%d')}"
        )
        if isinstance(data, dict):
            for item in data.get("earningsCalendar") or []:
                symbol = _text(item.get("symbol")).upper()
                if symbol and symbol in symbols:
                    rows.append({
                        "date": _text(item.get("date")), "market": market,
                        "symbol": symbol, "name": symbol,
                        "epsEstimate": _text(item.get("epsEstimate")),
                        "revenueEstimate": _text(item.get("revenueEstimate")),
                        "hour": _text(item.get("hour")), "source": "finnhub_live",
                    })

    if not rows:
        for row in _calendar_rows("earnings_calendar.csv"):
            symbol = _text(row.get("symbol")).upper()
            if (
                _text(row.get("market")).lower() == market
                and symbol in symbols
                and _text(row.get("date"))[:10] <= end.strftime("%Y-%m-%d")
                and _text(row.get("date"))[:10] >= today.strftime("%Y-%m-%d")
            ):
                rows.append(row)
    return sorted(rows, key=lambda row: (_text(row.get("date")), _text(row.get("symbol"))))


def build_earnings_risk_section(market: str) -> tuple[str, set[str]]:
    rows = _focus_earnings_rows(market)
    symbols = {_text(row.get("symbol")).upper() for row in rows}
    if not rows:
        return "", symbols

    market_label = "미장" if market == "us" else "국장"
    lines = [f"\n📅 <b>{market_label} 추천·보유종목 실적 위험</b>"]
    for row in rows[:6]:
        symbol = _text(row.get("symbol"))
        name = _text(row.get("name"))
        label = f"{name} ({symbol})" if name and name != symbol else symbol
        hour_raw = _text(row.get("hour")).lower()
        hour = {"bmo": "장전", "amc": "장후"}.get(hour_raw, hour_raw)
        timing = f" ({hour})" if hour else ""
        metrics = [
            _event_metric("EPS 예상", row.get("epsEstimate")),
            _event_metric("매출 예상", row.get("revenueEstimate")),
        ]
        detail = " / ".join(metric for metric in metrics if metric) or "컨센서스 수집 대기"
        lines.append(f"  • {_text(row.get('date'))[:10]} <b>{label}</b>{timing} — {detail}")
    lines.append("  ↳ 실적 전 신규 진입은 원칙적으로 보류하며, 발표 결과·갭을 반영해 다음 장전 계획에서 다시 판단합니다.")
    return "\n".join(lines), symbols


# ── DART 주요 공시 (KR) ───────────────────────────────────────────────────────

def build_dart_section() -> str:
    if not DART_KEY:
        return ""
    today = datetime.now().strftime("%Y%m%d")
    yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y%m%d")
    try:
        params = urllib.parse.urlencode({
            "crtfc_key": DART_KEY,
            "bgn_de": yesterday,
            "end_de": today,
            "sort": "date",
            "sort_mth": "desc",
            "page_count": 10,
        })
        url = f"https://opendart.fss.or.kr/api/list.json?{params}"
        with urllib.request.urlopen(url, timeout=10) as r:
            data = json.loads(r.read())
    except Exception as e:
        print(f"DART 오류: {e}")
        return ""

    items = data.get("list", []) or []
    # 중요 공시 키워드 필터
    keywords = ("실적", "배당", "유상증자", "합병", "대규모", "자기주식", "소송", "계약")
    important = [
        x for x in items
        if any(kw in str(x.get("report_nm", "")) for kw in keywords)
    ][:5]
    if not important:
        return ""
    lines = ["\n📢 <b>국장 주요 공시</b>"]
    for x in important:
        corp = x.get("corp_name", "")
        title = x.get("report_nm", "")[:30]
        date = x.get("rcept_dt", "")
        lines.append(f"  • {date} <b>{corp}</b> — {title}")
    return "\n".join(lines)


# ── 메인 ──────────────────────────────────────────────────────────────────────

def _parse_market_arg() -> str:
    """CLI: python notify_daily_summary.py --market kr|us|all"""
    args = sys.argv[1:]
    for i, a in enumerate(args):
        if a == "--market" and i + 1 < len(args):
            return args[i + 1].lower()
        if a.startswith("--market="):
            return a.split("=", 1)[1].lower()
    return "all"


def _compact_events(section: str, label: str, limit: int) -> list[str]:
    if not section:
        return []
    lines = [line.strip() for line in section.splitlines() if line.strip()]
    bullets = [line for line in lines[1:] if line.startswith("•")]
    if not bullets:
        return []
    shown = [f"• {label} {line.removeprefix('•').strip()}" for line in bullets[:limit]]
    if len(bullets) > limit:
        shown[-1] += f" 외 {len(bullets) - limit}건"
    return shown


def main() -> int:
    market = _parse_market_arg()
    if market not in ("kr", "us", "all"):
        market = "all"
    markets = ("kr", "us") if market == "all" else (market,)
    ok = True
    for active_market in markets:
        briefings = build_observation_messages(active_market)
        earnings, _ = build_earnings_risk_section(active_market)
        economic = build_economic_section(active_market)
        news = build_market_news_section(active_market)
        dart = build_dart_section() if active_market == "kr" else ""
        event_lines = (
            _compact_events(economic, "경제", 2)
            + _compact_events(earnings, "실적", 2)
            + _compact_events(news, "뉴스", 1)
            + _compact_events(dart, "공시", 1)
        )
        if event_lines:
            event_lines.insert(0, "<b>오늘의 주요 일정·뉴스</b>")
            if economic or earnings:
                event_lines.append("  발표 전후 갭 추격·신규 진입 재평가")
        event_lines.append("<a href='https://mone-by-agnas.vercel.app'>📱 MONE 앱 열기</a>")
        # Keep the normal briefing in one message. Split at full lines if unusually
        # long event titles or unexpected report content exceed Telegram's limit.
        addon = "\n".join(event_lines)
        if len((briefings[-1] + "\n\n" + addon).encode("utf-16-le")) <= 7600:
            briefings[-1] += "\n\n" + addon
        else:
            briefings.extend(_pages(f"<b>MONE {'국장' if active_market == 'kr' else '미장'} 주요 일정</b>", event_lines))
        for message in briefings:
            print(f"메시지 길이: {len(message)}자")
            if not _send(message):
                ok = False
                break

    print("미리보기 완료" if DRY_RUN and ok else "전송 완료" if ok else "전송 실패")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
