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
import os
import re
import sys
import time
import urllib.error
import urllib.request
import urllib.parse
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
    for (mode, horizon), payload in payloads.items():
        for row in payload.get("items") or []:
            sym = str(row.get("symbol", "")).strip()
            if not sym or not _passes_public_gate(row):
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
    lines = [f"<b>국장 렌즈 관찰 {len(rows)}건</b> · 렌즈 자체 검증 통과 {passed}건", *coverage]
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
    for row in rows:
        gate = row.get("calibrationGate")
        setup = setup_reasons.get(row.get("setup"), row.get("setup"))
        reason = gate_reasons.get(gate) or (f"렌즈 검증 {gate}" if gate else "렌즈 검증 상태 미기록")
        lines.append(f"• <b>{_safe_text(row.get('name') or row['symbol'], 48)}</b> ({_safe_text(row['symbol'], 15)})"
                     f" · 발굴 근거 {_safe_text(setup) or '미기록'} · 매수 보류 {_safe_text(reason)}")
    return lines


def build_observation_messages(market: str) -> list[str]:
    generation = _report(f"{market}_recommendation_gen_status.json")
    regime = generation.get("marketRegime") or {}
    basis = _text(regime.get("asOf"))[:10]
    market_name = "국장" if market == "kr" else "미장"
    header = f"🔎 <b>{market_name} 전략별 발굴·매수 심사</b>"
    if basis:
        header += f" · {_safe_text(basis)} 기준"
    if DELAY_NOTICE:
        header += f"\n{_safe_text(DELAY_NOTICE)}"

    lines = []
    observations: dict[tuple[str, str, str, str], list[str]] = {}
    for (mode, horizon), payload in _profile_payloads(market).items():
        strategy = f"{_fmt_mode(mode)}·{_fmt_horizon(horizon)}"
        if payload.get("status") == "ERROR":
            lines.append(f"<b>{strategy}</b> · 추천 검증 오류 · 후보 확인 대기")
            continue
        rows = [row for row in payload.get("items") or [] if row.get("symbol")]
        approved = [row for row in rows if _passes_public_gate(row)
                    and row.get("decisionBucket") == "오늘 진입" and (row.get("executionPlan") or {}).get("status") == "READY"]
        if not rows and (generation.get("results") or {}).get(f"{mode}_{horizon}") != 0:
            lines.append(f"<b>{strategy}</b> · 발굴 결과 확인 대기")
            continue
        source = "캐시 관찰" if payload.get("observationFallback") else "발굴"
        lines.append(f"<b>{strategy}</b> · {source} {len(rows)}건 · 오늘 진입 {len(approved)}건")
        if not rows:
            lines.append("  공개 추천 및 관찰 목록에 나온 후보 없음")
        for row in rows:
            symbol = _safe_text(row["symbol"], 15)
            name = _safe_text(_display_name(row["symbol"], row.get("name") or row.get("companyName"), market), 48)
            basis_text = (row.get("bearSurvivorReason") or row.get("setupReason") or row.get("finReason")
                          or row.get("setupBucket"))
            if row in approved:
                state = "오늘 진입 심사 통과"
            else:
                plan = row.get("executionPlan") or {}
                plan_reason = next((_PLAN_REASONS[code] for code in plan.get("reasonCodes") or [] if code in _PLAN_REASONS), "")
                hold = (row.get("tradeBlockReason") or row.get("actionAdjustmentReason")
                        or ("추정 기대수익이 음수" if _num(row.get("expectedValue")) < 0 else "")
                        or plan_reason or row.get("timingReason") or "최종 매수 심사 통과 미확인")
                state = f"매수 보류 {_safe_text(hold)}"
            key = (symbol, name, _safe_text(basis_text) or "미기록", state)
            strategies = observations.setdefault(key, [])
            if strategy not in strategies:
                strategies.append(strategy)
    for (symbol, name, reason, state), strategies in observations.items():
        lines.append(f"• <b>{name}</b> ({symbol}) · {', '.join(strategies)} · 발굴 근거 {reason} · {state}")
    if market == "kr":
        lines.extend(_lens_lines(basis))

    messages = []
    message = header
    for line in lines:
        if len((message + "\n" + line).encode("utf-16-le")) > 7600:
            messages.append(message)
            message = header
        message += "\n" + line
    messages.append(message)
    return messages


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


def main() -> int:
    market = _parse_market_arg()
    if market not in ("kr", "us", "all"):
        market = "all"

    tz = ZoneInfo("Asia/Seoul") if market != "us" else ZoneInfo("America/New_York")
    now = datetime.now(tz).strftime("%Y-%m-%d %H:%M %Z")
    mkt_label = {"kr": "🇰🇷 국장", "us": "🇺🇸 미장", "all": "국장+미장"}[market]
    print(f"[{now}] 일일 요약 알림 시작 (market={market})")

    observation_ok = True
    for active_market in (("kr", "us") if market == "all" else (market,)):
        for message in build_observation_messages(active_market):
            if not _send(message):
                observation_ok = False
                break

    header = f"🤖 <b>MONE {mkt_label} 투자 점검</b>\n{now}"
    if DELAY_NOTICE:
        header += f"\n{DELAY_NOTICE}"
    sections = [header]

    # 국장 블록
    if market in ("kr", "all"):
        kr_earn, kr_earn_symbols = build_earnings_risk_section("kr")
        kr_economic = build_economic_section("kr")
        if kr_economic:
            sections.append(kr_economic)
        kr_mkt = build_market_news_section("kr")
        if kr_mkt:
            sections.append(kr_mkt)
        kr_rec = build_recommendation_section("kr", kr_earn_symbols)
        if kr_rec:
            sections.append("\n" + kr_rec)
        if kr_earn:
            sections.append(kr_earn)
        dart = build_dart_section()
        if dart:
            sections.append(dart)

    # 미장 블록
    if market in ("us", "all"):
        us_earn, us_earn_symbols = build_earnings_risk_section("us")
        us_economic = build_economic_section("us")
        if us_economic:
            sections.append(us_economic)
        us_mkt = build_market_news_section("us")
        if us_mkt:
            sections.append(us_mkt)
        us_rec = build_recommendation_section("us", us_earn_symbols)
        if us_rec:
            sections.append("\n" + us_rec)
        if us_earn:
            sections.append(us_earn)

    sections.append("\n<a href='https://mone-by-agnas.vercel.app'>📱 MONE 앱 열기</a>")

    message = "\n".join(sections)
    # 텔레그램 최대 4096자 제한
    if len(message) > 4000:
        message = message[:3980] + "\n...(생략)"
    print(f"메시지 길이: {len(message)}자")

    ok = _send(message) and observation_ok
    print("미리보기 완료" if DRY_RUN and ok else "전송 완료" if ok else "전송 실패")
    # GitHub Actions가 실제 전송 실패를 '성공'으로 기록하면 운영자가 알 방법이 없다.
    # 비밀값 누락·API 거절·네트워크 실패 모두 실행 실패로 올려 재발을 드러낸다.
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
