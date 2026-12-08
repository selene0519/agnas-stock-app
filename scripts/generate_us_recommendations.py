"""
US OHLCV + KIS/Finnhub 현재가 기반으로 US 추천 파일 18개 직접 생성.
generate_kr_recommendations.py의 미장 버전.

출력: reports/mone_v36_final_recommendations_us_{mode}_{horizon}.csv  (9개)
      reports/mone_v36_final_trade_validation_us_{mode}_{horizon}.csv (9개)
"""
from __future__ import annotations

import sys
from pathlib import Path

# KR 스크립트의 모든 로직 재사용, 파라미터만 미장으로 변경
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
elif sys.path[0] != str(ROOT):
    # 이미 sys.path에 있어도 맨 앞이 아니면 그대로 둔다 — 무조건 맨 앞으로 다시 꽂으면
    # 호출자가 (예: mone-web-app/backend를) 일부러 앞에 둔 순서를 깨서, 이 줄 때문에
    # 레포 루트의 app.py가 mone-web-app/backend/app 패키지보다 먼저 잡히는
    # ModuleNotFoundError("'app' is not a package")가 났었다.
    pass

# `regime_kr` / `regime_us` / `regime_source`는 scripts/ 안에 있다. 레포 루트만
# sys.path에 있으면 `python -c`로 이 모듈을 import했을 때 ModuleNotFoundError가
# 난다(실제로 test_us_market_regime_staleness가 그렇게 깨졌다). **append**로
# 넣는다 — 맨 앞에 꽂으면 위에서 지키려던 import 우선순위가 깨진다.
_SCRIPTS_DIR = str(ROOT / "scripts")
if _SCRIPTS_DIR not in sys.path:
    sys.path.append(_SCRIPTS_DIR)

# 팩터 회귀 기반 필터 조정값 로드
def _load_factor_adjustments_us() -> dict:
    try:
        import json as _json
        p = ROOT / "reports" / "factor_based_filter_adjustments.json"
        if p.exists():
            doc = _json.loads(p.read_text(encoding="utf-8"))
            if doc.get("status") == "APPLIED":
                # **자기 시장의 조정을 먼저 쓴다.** 풀링 조정은 국장에서 배운
                # 계수를 미장에 그대로 적용해 왔다(2026-07-29 발견). 시장별
                # 회귀는 rsi 계수가 KR 0.093 vs US 0.237로 2.5배 다르고,
                # 시장별 R2(0.127/0.119)가 풀링(0.062)의 2배다.
                mine = ((doc.get("byMarket") or {}).get("us") or {})
                if mine.get("status") == "APPLIED" and mine.get("adjustments"):
                    return mine["adjustments"]
                return doc.get("adjustments", {})
    except Exception:
        pass
    return {}

_FACTOR_ADJ_US = _load_factor_adjustments_us()

# generate_kr_recommendations의 핵심 함수들을 import
from scripts.generate_kr_recommendations import (
    _read_csv, _write_csv, _num, _series, indicators,
    _sub_scores, _final_score, _ma_convergence,
    _ma_convergence as _ma_conv,
    _price_band, _decide_timing, _strategy_tags, _fmt_krw, _primary_profile,
    _HORIZON_BANDS, _MODE_WEIGHTS, _MODE_RISK, _MODE_REWARD,
    MODE_LABELS, HORIZON_LABELS, MODES, HORIZONS,
    _load_news_sentiment, _load_financial_data,
    MIN_OHLCV_ROWS, TOP_N, RECOMMENDATION_MODEL_VERSION,
    setup_score, recommendation_bucket, momentum_continuation_score,
)
import csv, json, math, os, re
from collections import Counter
from datetime import date, datetime, timezone
from typing import Any

try:
    from scripts.symbol_lifecycle import inactive_symbols
except ModuleNotFoundError:  # direct `python scripts/...py` execution
    from symbol_lifecycle import inactive_symbols

OHLCV_DIR = ROOT / "data" / "market" / "ohlcv"
REPORTS = ROOT / "reports"
DATA_STOCKAPP = ROOT / "data" / "stockapp"
BENCHMARK_FALLBACK_MAX_AGE_DAYS = int(os.environ.get("MONE_BENCHMARK_FALLBACK_MAX_AGE_DAYS", "7"))


def passes_us_quality_filters(
    ind: dict, sector: str, mode: str, horizon: str,
    sector_counts: dict, max_per_sector: int,
    factor_adj: dict | None = None,
    rsi_band: tuple[float, float] | None = None,
    min_vr: float | None = None,
) -> tuple[bool, str]:
    """8중 필터(A~H). 운영 스크립트와 백테스트가 같은 함수를 쓰도록 분리했다.

    rsi_band/min_vr를 넘기면 mode 기본값 대신 그 값을 쓴다 — 밴드 캘리브레이션
    백테스트(scripts/backtest_band_calibration.py)에서 현재값 vs 대안값을 비교할 때 씀.
    반환: (통과 여부, 실패한 필터 이름 — 통과 시 "").
    """
    factor_adj = factor_adj or {}
    _ma5 = ind.get("ma5"); _ma20 = ind.get("ma20"); _ma60 = ind.get("ma60")
    _rsi = ind.get("rsi14")
    _vr  = ind.get("volumeRatio20")
    _d20 = ind.get("distanceToMa20")
    _atr14 = ind.get("atr14")
    _bull5 = ind.get("bullRatio5", 0.0)

    # 필터 A: MA 추세 — 완전 정배열 OR 부분 정배열
    _ma_full_align = _ma5 and _ma20 and _ma60 and _ma5 > _ma20 > _ma60
    _ma_partial = (_ma5 and _ma20 and _ma5 > _ma20 and
                   _ma60 and _ma20 > _ma60 * 0.90)
    if not (_ma_full_align or _ma_partial):
        return False, "A_ma_align"

    # 필터 B: RSI — mode별 차등 (US 강세장 반영, 팩터 회귀 조정 적용)
    # 2026-06-28 scripts/backtest_band_calibration.py로 현재값 vs 완화값을 비교한 결과,
    # conservative/balanced 둘 다 완화값이 추천 수↑·승률↑·평균수익↑ (105개 cutoff,
    # 1283~2145건 체결, reports/band_calibration_us.json) — conservative_short/swing/mid,
    # balanced_swing/mid 5칸은 명확히 개선, balanced_short만 잡음 수준 동률이라 같이 적용.
    if rsi_band is not None:
        _rsi_lo, _rsi_hi = rsi_band
    else:
        _rsi_lo = {"conservative": 33, "balanced": 30, "aggressive": 30}.get(mode, 35)
        _rsi_hi_default = {"conservative": 76, "balanced": 78, "aggressive": 78}.get(mode, 75)
        _rsi_hi = float(factor_adj.get(f"rsi_upper_{mode}", _rsi_hi_default))
    if _rsi is None or not (_rsi_lo <= _rsi <= _rsi_hi):
        return False, "B_rsi"

    # 필터 C: 거래량 — mode별 최소 비율 (팩터 회귀 조정 적용, 위와 같은 근거로 완화됨)
    if min_vr is not None:
        _min_vr = min_vr
    else:
        _min_vr_default = {"conservative": 0.5, "balanced": 0.35, "aggressive": 0.3}.get(mode, 0.5)
        _min_vr = float(factor_adj.get(f"min_vr_{mode}", _min_vr_default))
    if _vr is None or _vr < _min_vr:
        return False, "C_volume"

    # 필터 D: 이격도 — horizon별 허용 범위 (US는 더 넓게, 팩터 회귀 조정 적용)
    _d20_max_default = {"short": 12, "swing": 15, "mid": 20}.get(horizon, 15)
    _d20_max = float(factor_adj.get(f"d20_max_{horizon}", _d20_max_default))
    _d20_min = {"short": -12, "swing": -18, "mid": -25}.get(horizon, -18)
    if _d20 is None or _d20 > _d20_max or _d20 < _d20_min:
        return False, "D_distance_ma20"

    # 필터 E: 손익비 — horizon별 ATR 배수로 계산
    _stop_mult_e = {"short": 1.2, "swing": 1.5, "mid": 2.0}.get(horizon, 1.5)
    _tgt_mult_e  = {"short": 2.8, "swing": 4.5, "mid": 5.5}.get(horizon, 4.5)
    if _atr14 and _atr14 > 0:
        if _tgt_mult_e / _stop_mult_e < 2.0:
            return False, "E_risk_reward"

    # 필터 F: 양봉 품질
    _min_bull = {"conservative": 0.4, "balanced": 0.4, "aggressive": 0.2}.get(mode, 0.4)
    if _bull5 < _min_bull:
        return False, "F_bull_quality"

    # 필터 G: 과도한 갭업 제거
    _gap = ind.get("gapUpPct")
    if _gap and _gap >= 12.0:
        return False, "G_gap_up"

    # 필터 H: 섹터 다양성
    if sector_counts.get(sector, 0) >= max_per_sector:
        return False, "H_sector_diversity"

    return True, ""


def _fmt_usd(v: float) -> str:
    return f"${v:,.2f}"


def _load_us_prices() -> dict[str, float]:
    prices: dict[str, float] = {}
    for p in [
        REPORTS / "kis_current_price_us.csv",
        DATA_STOCKAPP / "kis_current_price_us.csv",
        REPORTS / "intraday_realtime_snapshot_us.csv",
    ]:
        for row in _read_csv(p):
            sym = str(row.get("symbol", "")).strip().upper()
            price = _num(row.get("currentPrice") or row.get("current_price") or row.get("last_price"))
            ok = str(row.get("ok", "")).lower() in {"true", "1", "yes"}
            if price and price > 0 and ok:
                prices[sym] = price
    return prices


_ETF_SYMBOLS = {
    "SPY", "QQQ", "IWM", "DIA", "VTI", "VOO", "GLD", "SLV",
    "SMH", "SOXX", "IBIT", "SOXL", "SOXS", "TQQQ", "SQQQ",
    "ARKK", "XLF", "XLE", "XLK", "XLV", "XLY",
    "SP500", "DRAM", "BTC-USD",
}


def _load_us_sector_map() -> dict[str, str]:
    sector: dict[str, str] = {}
    path = ROOT / "data" / "sector_map_us.csv"
    for row in _read_csv(path):
        sym = str(row.get("symbol") or "").strip().upper()
        sec = str(row.get("sector") or "").strip()
        if sym and sec:
            sector[sym] = sec
    return sector


def _load_us_name_map() -> dict[str, str]:
    names: dict[str, str] = {}
    for path in [
        ROOT / "watchlist_us.csv",
        ROOT / "data" / "watchlist_us.csv",
        ROOT / "data" / "candidate_universe_us.csv",
        DATA_STOCKAPP / "price_collection_universe_us.csv",
        DATA_STOCKAPP / "kis_collection_targets_us.csv",
    ]:
        for row in _read_csv(path):
            sym = str(row.get("symbol") or "").strip().upper()
            name = str(row.get("name") or "").strip()
            if sym and name:
                names[sym] = name
    return names


def _load_us_candidate_symbols(limit: int = 160) -> list[str]:
    symbols: list[str] = []
    inactive = inactive_symbols("us")

    def add(value: Any, market: Any = "us") -> None:
        if market and str(market).strip().lower() not in {"", "us"}:
            return
        sym = str(value or "").strip().upper()
        if not sym or sym in inactive:
            return
        if re.fullmatch(r"[A-Z][A-Z0-9.-]{0,9}", sym) and sym not in symbols:
            symbols.append(sym)

    for path in [
        DATA_STOCKAPP / "price_collection_universe_us.csv",
        DATA_STOCKAPP / "kis_collection_targets_us.csv",
        ROOT / "data" / "candidate_universe_us.csv",
        ROOT / "candidate_universe_us.csv",
        ROOT / "data" / "watchlist_us.csv",
        ROOT / "watchlist_us.csv",
    ]:
        for row in _read_csv(path):
            add(row.get("symbol") or row.get("ticker") or row.get("code"), row.get("market") or "us")

    return symbols[:limit]


def _configured_scan_coverage(ohlcv_all: dict[str, list[dict]]) -> dict[str, Any]:
    """Report the active US universe actually supported by enough OHLCV bars."""
    configured = set(_load_us_candidate_symbols(limit=10_000))
    covered = configured.intersection(ohlcv_all)
    total = len(configured)
    ratio = len(covered) / total if total else 0.0
    return {
        "configuredUniverseSymbols": total,
        "ohlcvEligibleSymbols": len(covered),
        "coverageRatio": round(ratio, 4),
        "status": "OK" if ratio >= 0.9 else "PARTIAL_COVERAGE" if covered else "NO_COVERAGE",
        "missingSymbols": len(configured - covered),
        "minimumHistoryRows": MIN_OHLCV_ROWS,
    }


def _download_us_ohlcv(symbols: list[str]) -> dict[str, list[dict]]:
    if not symbols:
        return {}
    try:
        import yfinance as yf  # type: ignore
    except Exception as exc:
        print(f"  yfinance import 실패: {exc}")
        return {}

    OHLCV_DIR.mkdir(parents=True, exist_ok=True)
    loaded: dict[str, list[dict]] = {}
    batch_size = 30
    for start in range(0, len(symbols), batch_size):
        batch = symbols[start:start + batch_size]
        try:
            data = yf.download(
                tickers=" ".join(batch),
                period="9mo",
                interval="1d",
                group_by="ticker",
                auto_adjust=False,
                progress=False,
                threads=True,
            )
        except Exception as exc:
            print(f"  yfinance batch 실패 {batch[:3]}...: {exc}")
            continue

        for sym in batch:
            try:
                frame = data[sym] if len(batch) > 1 else data
            except Exception:
                continue
            if frame is None or getattr(frame, "empty", True):
                continue
            frame = frame.reset_index()
            rows: list[dict[str, Any]] = []
            for _, rec in frame.iterrows():
                close = _num(rec.get("Close"))
                if close is None or close <= 0:
                    continue
                rows.append({
                    "date": str(rec.get("Date") or rec.get("Datetime") or "")[:10],
                    "symbol": sym,
                    "name": sym,
                    "open": rec.get("Open", ""),
                    "high": rec.get("High", ""),
                    "low": rec.get("Low", ""),
                    "close": rec.get("Close", ""),
                    "volume": rec.get("Volume", ""),
                    "source": f"Yahoo Finance {sym}",
                })
            if len(rows) >= MIN_OHLCV_ROWS:
                _write_csv(OHLCV_DIR / f"us_{sym}_daily.csv", rows)
                loaded[sym] = rows
    return loaded


def _load_us_ohlcv() -> dict[str, list[dict]]:
    ohlcv_all: dict[str, list[dict]] = {}
    for path in sorted(OHLCV_DIR.glob("us_*_daily.csv")):
        m = re.match(r"us_(.+)_daily\.csv", path.name)
        if not m:
            continue
        sym = m.group(1).upper()
        rows = _read_csv(path)
        rows.sort(key=lambda r: str(r.get("date") or r.get("Date") or ""))
        if len(rows) >= MIN_OHLCV_ROWS:
            ohlcv_all[sym] = rows
    return ohlcv_all


def _nonempty_recommendation_count() -> int:
    count = 0
    for path in REPORTS.glob("mone_v36_final_recommendations_us_*.csv"):
        try:
            if len(_read_csv(path)) > 0:
                count += 1
        except Exception:
            pass
    return count


def _load_us_market_regime() -> dict[str, Any]:
    """미장 마켓 레짐 — 판정은 `regime_us`에 **위임**한다.

    ⚠️ 2026-07-30까지 이 함수는 SPY/QQQ/DIA **3지수 투표**로 판정했고, 각
    지수를 옛 정의(MA20 이격 + 5일 모멘텀)로 분류했다. 그 정의는 15년 재현에서
    국면을 가르지 못해 국장에서 폐기된 것과 같은 식이다. SPY 15년으로 맞춰보니
    검증정의(trend60+거래량)와 **일치가 51.1%**(3,711일 중 1,813일 불일치)였고,
    검증정의가 SIDE로 본 714일을 옛 정의는 BULL로 불렀다.

    투표를 없앤 이유: 승률표를 만든 재현이 **SPY 하나**로 라벨링했다. QQQ/DIA를
    섞으면 표와 판정이 어긋난다(이 레포가 반복해 당한 형태). SPY가 없을 때만
    QQQ -> DIA로 폴백하되 **판정식은 하나**로 유지한다.

    **판정식을 다시 여기 적지 말 것.** 값이 필요하면 `regime_us`를 고친다.
    """
    import regime_us as _ru

    for symbol in ("SPY", "QQQ", "DIA"):
        rows = _read_csv(ROOT / "data" / "market" / "ohlcv" / f"us_{symbol}_daily.csv")
        rows.sort(key=lambda r: str(r.get("date") or r.get("Date") or ""))
        series = []
        for r in rows:
            c = _num(r.get("close") or r.get("Close"))
            if c is None:
                continue
            series.append((str(r.get("date") or r.get("Date") or "")[:10], c,
                           _num(r.get("volume") or r.get("Volume")) or 0.0))
        if len(series) < 61:
            continue
        regime, label, detail = _ru.regime_from_rows(series, symbol)
        t60 = detail.get("trend60")
        vr = detail.get("volRatio")
        desc = f"US {symbol} 60일 추세 {t60:+.1f}%" if t60 is not None else f"US {symbol}"
        if vr is not None:
            desc += f", 거래량비 {vr:.2f}"
        return {
            "regime": regime, "label": label,
            "scoreAdjust": _ru.SCORE_ADJUST.get(regime, 0.0),
            "description": desc, "benchmark": symbol,
            "trend60": t60, "volRatio": vr,
            "definition": detail.get("definition"),
            "asOf": detail.get("asOf") or series[-1][0],
            "source": f"us_{symbol}_daily.csv",
        }

    # 지수 OHLCV가 전부 없을 때만 benchmark_daily.csv로 폴백한다.
    path = ROOT / "data" / "market" / "benchmark_daily.csv"
    rows = [r for r in _read_csv(path) if str(r.get("benchmark", "")).upper() in ("NASDAQ", "SP500", "SPY")]
    if not rows:
        rows = [r for r in _read_csv(path) if str(r.get("benchmark", "")).upper() not in ("KOSPI", "KOSDAQ")]
    rows.sort(key=lambda r: str(r.get("date", "")))
    series = []
    for row in rows:
        close = _num(row.get("close"))
        try:
            row_date = datetime.strptime(str(row.get("date", ""))[:10], "%Y-%m-%d").date()
        except ValueError:
            continue
        if close is not None:
            series.append((row_date, close, _num(row.get("volume")) or 0.0))
    series.sort(key=lambda item: item[0])
    if not series:
        return {"regime": "SIDE", "label": "횡보장", "scoreAdjust": 0.0,
                "description": "US 벤치마크 데이터 부족", "source": "benchmark_daily.csv"}
    as_of_date = series[-1][0]
    stale_days = (datetime.now().date() - as_of_date).days
    if stale_days > BENCHMARK_FALLBACK_MAX_AGE_DAYS:
        return {"regime": "SIDE", "label": "데이터 지연", "scoreAdjust": 0.0,
                "description": f"US benchmark_daily.csv stale asOf {as_of_date.isoformat()} ({stale_days}d old)",
                "asOf": as_of_date.isoformat(), "source": "benchmark_daily.csv",
                "dataStatus": "STALE", "staleDays": stale_days,
                "maxAgeDays": BENCHMARK_FALLBACK_MAX_AGE_DAYS}
    regime, label, detail = _ru.regime_from_rows(
        [(d.isoformat(), c, v) for d, c, v in series], "benchmark")
    return {
        "regime": regime, "label": label,
        "scoreAdjust": _ru.SCORE_ADJUST.get(regime, 0.0),
        "description": f"US 벤치마크 60일 추세 {detail.get('trend60')}%",
        "trend60": detail.get("trend60"), "volRatio": detail.get("volRatio"),
        "definition": detail.get("definition"),
        "asOf": as_of_date.isoformat(), "source": "benchmark_daily.csv",
    }


def generate_us_recommendations() -> dict[str, Any]:
    now = datetime.now(timezone.utc).isoformat()
    print(f"[{now}] US 추천 파일 생성 시작")

    # OHLCV 로드. Actions 러너에는 data/market/ohlcv가 .gitignore 때문에 없을 수 있어
    # 후보군을 기반으로 임시 OHLCV를 받아 생성한다.
    ohlcv_all = _load_us_ohlcv()
    if not ohlcv_all:
        candidates = _load_us_candidate_symbols()
        print(f"  로컬 US OHLCV 없음 → yfinance 수집 시도: {len(candidates)}종목")
        ohlcv_all = _download_us_ohlcv(candidates)

    prices = _load_us_prices()
    name_map = _load_us_name_map()
    sector_map_us = _load_us_sector_map()
    regime = _load_us_market_regime()

    print(f"  US OHLCV: {len(ohlcv_all)}종목, 현재가: {len(prices)}종목")
    print(f"  US 마켓 레짐: {regime['label']} ({regime['description']})")

    if not ohlcv_all:
        status = {
            "generatedAt": now,
            "source": "us_ohlcv_quant_scanner",
            "status": "NO_OHLCV",
            "symbols": 0,
            "liveSymbols": len(prices),
            "marketRegime": regime,
            "evFiltered": 0,
            "results": {},
            "preservedExistingRecommendationFiles": _nonempty_recommendation_count(),
            "message": "US OHLCV를 찾거나 수집하지 못해 기존 추천 파일을 보존했습니다.",
        }
        (REPORTS / "us_recommendation_gen_status.json").write_text(
            json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print("  US OHLCV 없음: 기존 추천 파일 보존")
        return status

    regime_adjust = regime.get("scoreAdjust", 0.0)
    regime_label = regime.get("label", "횡보장")
    regime_type = regime.get("regime", "SIDE")
    # 최소 점수 기준 — 7중 필터가 품질 보장하므로 레짐 기준 완화
    # BEAR: 횡단면 RS 딥검증(project_cross_sectional_rs_dispersion)에서 약세장은
    # 롱/인버스/횡단면/회복 전 프레임에서 초과수익 없음이 확인됨 → 공격형 전면차단 외에
    # 보수/균형형도 사실상 "예외적으로 뛰어난 셋업만" 통과하도록 바를 크게 높인다.
    min_score_by_regime = {"BULL": 50.0, "SIDE": 55.0, "BEAR": 72.0}
    min_score_global = min_score_by_regime.get(regime_type, 55.0)

    # 전체 스코어 계산
    all_scored: list[dict] = []
    for sym, rows in ohlcv_all.items():
        if sym in _ETF_SYMBOLS or "-" in sym:
            continue
        ind = indicators(rows)
        latest = ind.get("latest")
        if not latest or latest <= 0:
            continue
        current = prices.get(sym) or latest
        ind["latest"] = current
        ma20 = ind.get("ma20")
        if ma20:
            ind["distanceToMa20"] = (current - ma20) / ma20 * 100
        score_bal = _final_score(ind, "balanced", "swing")
        all_scored.append({
            "symbol": sym,
            "name": name_map.get(sym, sym),
            "as_of_date": max((str(row.get("date") or row.get("Date") or "")[:10] for row in rows), default=""),
            "current": current,
            "ind": ind,
            "score_base": score_bal,
            "price_source": "live" if prices.get(sym) else "ohlcv",
            "sector": sector_map_us.get(sym, "Unknown"),
        })

    all_scored.sort(key=lambda x: x["score_base"], reverse=True)

    # 섹터 선행 점수용: 섹터 평균 모멘텀 - 종목 모멘텀 (generate_kr_recommendations.py와 동일 로직)
    _sector_mom: dict[str, list[float]] = {}
    for c in all_scored:
        mom20 = c["ind"].get("recentMomentum20")
        if mom20 is not None:
            _sector_mom.setdefault(c["sector"], []).append(mom20)
    _sector_avg_mom = {sec: sum(vals) / len(vals) for sec, vals in _sector_mom.items() if len(vals) >= 3}
    for c in all_scored:
        sector_avg = _sector_avg_mom.get(c["sector"])
        own_mom = c["ind"].get("recentMomentum20")
        c["ind"]["sectorLeadGap"] = round(sector_avg - own_mom, 2) if sector_avg is not None and own_mom is not None else None

    results: dict[str, int] = {}
    filter_stages: dict[str, dict[str, int]] = {}
    ev_filtered = 0
    REPORTS.mkdir(parents=True, exist_ok=True)

    for mode in MODES:
        if regime_type == "BEAR" and mode == "aggressive":
            for horizon in HORIZONS:
                _write_csv(REPORTS / f"mone_v36_final_recommendations_us_{mode}_{horizon}.csv", [], force=True)
                _write_csv(REPORTS / f"mone_v36_final_trade_validation_us_{mode}_{horizon}.csv", [], force=True)
                results[f"{mode}_{horizon}"] = 0
                filter_stages[f"{mode}_{horizon}"] = {"MARKET_MODE_DISABLED": len(all_scored)}
            print(f"  [US {mode:12s}] 약세장으로 비활성화")
            continue

        for horizon in HORIZONS:
            stages = Counter()
            rows_out: list[dict] = []
            scored_combo: list[tuple[float, float, dict]] = []
            for c in all_scored:
                base = _final_score(c["ind"], mode, horizon)
                adj = max(0.0, min(100.0, base + regime_adjust))
                scored_combo.append((adj, base, c))
            scored_combo.sort(key=lambda x: x[0], reverse=True)

            # 섹터 다양성
            _MAX_PER_SECTOR_US = {"conservative": 2, "balanced": 3, "aggressive": 4}.get(mode, 3)
            _sector_counts_us: dict[str, int] = {}

            # BEAR: 보수/균형형도 노출 자체를 줄인다 (완전차단은 아니지만 소수 예외 셋업만)
            top_n_effective = 4 if regime_type == "BEAR" else TOP_N

            count = 0
            for adj_score, base_score, c in scored_combo:
                if count >= top_n_effective:
                    break
                if adj_score < min_score_global:
                    stages["REGIME_SCORE_FLOOR"] += 1
                    continue
                sym = c["symbol"]
                current = c["current"]
                ind = c["ind"]
                primary_mode, primary_horizon, profile_reason = _primary_profile(ind)
                if (mode, horizon) != (primary_mode, primary_horizon):
                    stages["PROFILE_MISMATCH"] += 1
                    continue

                # ── 8중 필터 (v3: 정확도 최적화) — passes_us_quality_filters()로 분리됨
                # (scripts/backtest_band_calibration.py가 같은 함수로 밴드를 검증한다)
                _ma5 = ind.get("ma5"); _ma20 = ind.get("ma20"); _ma60 = ind.get("ma60")
                _rsi = ind.get("rsi14")
                _vr  = ind.get("volumeRatio20")
                _atr14 = ind.get("atr14")
                _ma_full_align = bool(_ma5 and _ma20 and _ma60 and _ma5 > _ma20 > _ma60)
                _sec_us = c.get("sector", "Unknown") or "Unknown"

                _passed, rejected_by = passes_us_quality_filters(
                    ind, _sec_us, mode, horizon, _sector_counts_us, _MAX_PER_SECTOR_US, _FACTOR_ADJ_US,
                )
                if not _passed:
                    stages[rejected_by] += 1
                    continue

                entry, stop, target, ev, decision, wr_prob, wr_samples, wr_measured = _price_band(
                    adj_score, current, mode, horizon, ind, market="us"
                )

                # 미장 국면 EV 보정은 `_price_band`가 `market="us"`로 이미 적용한다
                # (`regime_source` -> `regime_us.WIN_RATES`). 여기서 한 번 더 곱하면
                # **이중 보정**이 된다 — 처음 넣었을 때 실제로 그랬다.
                if ev is not None and ev < 0:
                    if mode == "conservative":
                        ev_filtered += 1
                        stages["NEGATIVE_EV"] += 1
                        continue
                    decision = "기다림"

                _, timing_label, timing_reason = _decide_timing(adj_score, ind, mode, horizon, ev)
                ev_negative = ev is not None and ev < 0
                ma_conv = _ma_convergence(ind)

                # 자가보정 루프: 검증된 승률(wr_prob)을 표본수 가중치로 confidence에 자동 반영
                wr_weight = min(wr_samples / 100.0, 1.0)
                if wr_weight > 0:
                    wr_score_equiv = (wr_prob - 0.5) * 200.0  # 0.35~0.65 → -30~+30
                    adj_score = max(0.0, min(100.0, adj_score + wr_score_equiv * wr_weight * 0.3))

                # Self-Correction v2 적용 (7-F US)
                _corr_applied = False
                _corr_confidence = 0.0
                _corr_summary = ""
                _corr_version = 0
                _raw_entry, _raw_stop, _raw_target = entry, stop, target
                _raw_model_score = adj_score
                _raw_score_components = _sub_scores(ind)
                try:
                    import sys as _sys, os as _os
                    _backend = _os.path.join(_os.path.dirname(__file__), "..", "mone-web-app", "backend")
                    if _backend not in _sys.path:
                        _sys.path.insert(0, _backend)
                    from app.engine.self_correction_v2 import apply_correction as _apply_corr
                    _corr = _apply_corr(
                        {key: _raw_score_components[key] for key in (
                            "upsideScore", "momentumScore", "riskScore",
                            "entryScore", "rrScore", "qualityScore",
                        )},
                        entry, target, stop, "us", mode, horizon
                    )
                    if _corr.get("correctionApplied"):
                        entry  = round(_corr["adjustedEntry"], 2)
                        target = round(_corr["adjustedTarget"], 2)
                        stop   = round(_corr["adjustedStop"], 2)
                        _corr_applied = True
                    _corr_confidence = _corr.get("correctionConfidence", 0.0)
                    _corr_summary = _corr.get("correctionSummary", "")
                    _corr_version = _corr.get("appliedCorrectionVersion", 0)
                except Exception:
                    pass

                rr = round((target - entry) / max(entry - stop, 1), 2) if stop < entry else None

                # Setup Score — US는 DART/수급 데이터가 없어 그 부분은 0으로 빠짐
                setup = setup_score(ind, supply_row=None, sector_lead_gap=ind.get("sectorLeadGap"))
                setup_bucket, setup_reason = recommendation_bucket(ind, setup)
                # 2026-06-29 검증(docs/validation/momentum_continuation_score_validation_us.json):
                # Spearman +0.05, 분위별 단조증가 — 약하지만 일관된 양의 신호. 그래도 추천
                # 필터/순위/EV에는 연결하지 않는다(같은 백테스트 구간이라 진짜 out-of-sample은
                # 아님 — 표시용으로만 쓴다).
                momentum = momentum_continuation_score(ind, supply_row=None, sector_lead_gap=ind.get("sectorLeadGap"))

                # 전략 태그 (US 버전)
                tags_list = []
                d52 = ind.get("distanceTo52wHigh")
                vr = ind.get("volumeRatio20")
                if d52 and -3.0 <= d52 <= 0 and vr and vr >= 1.5:
                    tags_list.append("52주신고가돌파")
                if ind.get("bbSqueeze") and ind.get("bbPercentB", 0) > 0.5:
                    tags_list.append("볼린저스퀴즈")
                if ma_conv and (not ind.get("rsi14") or ind["rsi14"] < 75):
                    tags_list.append("이격도수렴")
                d20 = ind.get("distanceToMa20")
                if d20 and -8 <= d20 <= 3 and (not ind.get("rsi14") or ind["rsi14"] < 80):
                    tags_list.append("눌림목매수")
                if vr and vr >= 1.5:
                    tags_list.append("거래량증가")
                mom5 = ind.get("recentMomentum5")
                mom20 = ind.get("recentMomentum20")
                if (mom5 and mom5 > 3) or (mom20 and mom20 > 8):
                    tags_list.append("모멘텀강세")
                if not tags_list:
                    tags_list.append("안정형")
                tags = " | ".join(tags_list)

                row = {
                    "market": "us",
                    "mode": mode,
                    "modeLabel": MODE_LABELS[mode],
                    "horizon": horizon,
                    "horizonLabel": HORIZON_LABELS[horizon],
                    "primaryMode": primary_mode,
                    "primaryHorizon": primary_horizon,
                    "profileReason": profile_reason,
                    "symbol": sym,
                    "name": c["name"],
                    "asOfDate": c["as_of_date"],
                    "decisionBucket": decision,
                    "timingLabel": timing_label,
                    "timingReason": timing_reason,
                    "expectedEntryPrice": _fmt_usd(current * 0.98) if decision == "대기 관찰" else "",
                    "newEntryDecision": "조건부 진입" if adj_score >= 55 and not ev_negative else "대기",
                    "holderDecision": "보유자는 목표가·손절가 대응",
                    "buyTiming": "조건부 매수 등록" if decision == "오늘 진입" else "기준가 도달 대기",
                    "sellTiming": "목표가 도달 시 분할익절 / 손절가 이탈 시 종료",
                    "entry": _fmt_usd(entry),
                    "stop": _fmt_usd(stop),
                    "target": _fmt_usd(target),
                    "rawEntry": _raw_entry,
                    "rawStop": _raw_stop,
                    "rawTarget": _raw_target,
                    "rawModelScore": round(_raw_model_score, 4),
                    "scoreComponentsJson": json.dumps(
                        {key: _raw_score_components[key] for key in (
                            "upsideScore", "momentumScore", "riskScore",
                            "entryScore", "rrScore", "qualityScore",
                        )},
                        ensure_ascii=True,
                        sort_keys=True,
                    ),
                    "scoreWeightsJson": json.dumps(_MODE_WEIGHTS.get(mode, _MODE_WEIGHTS["balanced"]), ensure_ascii=True, sort_keys=True),
                    "correctionInputContractVersion": "correction-shadow-input-v1",
                    "probability": round(wr_prob * 100, 1),
                    # 실측 기반인지 하드코딩 기본값인지 구분해서 내보낸다.
                    # 표본이 모자라 기본값을 쓴 행을 측정값처럼 보이게 하면 안 된다.
                    "probabilityText": (
                        f"실측 기반 {wr_prob * 100:.1f}%" if wr_measured
                        else f"미검증 기본값 {wr_prob * 100:.1f}%"
                    ),
                    "probabilityMeasured": wr_measured,
                    "probabilitySource": "OBSERVED_WIN_RATE" if wr_measured else "UNVERIFIED_DEFAULT",
                    "probabilitySampleCount": wr_samples,
                    "modelScore": round(adj_score, 1),
                    "expectedPrice": _fmt_usd(round(current * (1 + (adj_score/100 - 0.5) * 0.1), 2)),
                    "opportunityScore": round(_sub_scores(ind)["upsideScore"] * 0.6 + _sub_scores(ind)["momentumScore"] * 0.4, 1),
                    "entryScore": round(_sub_scores(ind)["entryScore"], 1),
                    "riskScore": round(_sub_scores(ind)["riskScore"], 1),
                    "eventRiskScore": 0,
                    "newsReliabilityScore": 50,
                    "newsRiskPenalty": 0,
                    "finalRankScore": round(adj_score, 1),
                    "finalScore": round(adj_score, 1),
                    "baseScore": round(base_score, 1),
                    "upsideScore": _sub_scores(ind)["upsideScore"],
                    "momentumScore": _sub_scores(ind)["momentumScore"],
                    "rrScore": _sub_scores(ind)["rrScore"],
                    "qualityScore": _sub_scores(ind)["qualityScore"],
                    "expectedValue": ev if ev is not None else "",
                    "evNegative": ev_negative,
                    "rrActual": rr if rr is not None else "",
                    "maConvergence": ma_conv,
                    "supplySignal": "NEUTRAL",
                    "surgeLabel": tags,
                    "eventBadges": " | ".join(filter(None, [
                        "EV음수" if ev_negative else "",
                        "이격도수렴" if ma_conv else "",
                        "52주돌파" if (d52 and -3 <= d52 <= 0 and vr and vr >= 1.5) else "",
                    ])),
                    # **정규 코드(BULL/SIDE/BEAR)로 쓴다.** 한글 라벨을 여기 넣으면
                    # 원장의 같은 컬럼에 두 체계가 섞인다 — 2026-07-29 실측에서
                    # 저널 880건이 횡보장 424 / BULL 236 / SIDE 150 / 약세장 70으로
                    # 갈려 있었고, 국면별 집계가 전부 어긋났다.
                    # 사람이 읽을 라벨은 marketRegimeLabel로 따로 내보낸다.
                    "marketRegime": regime_type,
                    "marketRegimeLabel": regime_label,
                    "marketRegimeAdjust": regime_adjust,
                    "executionStatus": "체결" if decision == "오늘 진입" else "대기",
                    "exitStatus": "",
                    "pnlText": "",
                    "excludedFromReturn": ev_negative,
                    "sourceBucket": "ohlcv_quant",
                    "dataStatus": "NORMAL" if c["price_source"] == "live" else "PARTIAL",
                    "priceSource": c["price_source"],
                    "currentPrice": current,
                    "generatedAt": now,
                    "correctionApplied": _corr_applied,
                    "correctionConfidence": _corr_confidence,
                    "correctionSummary": _corr_summary,
                    "appliedCorrectionVersion": _corr_version,
                    "modelVersion": RECOMMENDATION_MODEL_VERSION,
                    "codeVersion": (
                        os.environ.get("GITHUB_SHA")
                        or os.environ.get("RENDER_GIT_COMMIT")
                        or "unknown"
                    ),
                    # 자가보정 루프: 검증된 승률(strategy_win_rates.json) → confidence 가중 반영
                    "verifiedWinRate": round(wr_prob * 100, 1),
                    "winRateSampleCount": wr_samples,
                    "winRateConfidenceWeight": round(wr_weight, 2),
                    # 팩터 귀속분석용 기술지표 (입력 시점 snapshot)
                    "rsi14": round(_rsi, 1) if _rsi is not None else "",
                    "volumeRatio20": round(_vr, 2) if _vr is not None else "",
                    "distanceToMa20": round(ind.get("distanceToMa20", 0) or 0, 2),
                    "atr14Pct": round(_atr14 / current * 100, 2) if (_atr14 and current) else "",
                    "maFullAlign": _ma_full_align,
                    "mdd20": round(ind.get("mdd20", 0) or 0, 2),
                    "recentMomentum5": round(ind.get("recentMomentum5", 0) or 0, 2),
                    # Pre-Rise Score — "오른 종목" 대신 "오를 종목"(준비 단계) 후보 신호
                    "setupScore": setup["totalScore"],
                    "setupBucket": setup_bucket,
                    "setupReason": setup_reason,
                    "accumulationScore": setup["accumulationScore"],
                    "convergenceScore": setup["convergenceScore"],
                    "pullbackPreScore": setup["pullbackScore"],
                    "sectorLeadScore": setup["sectorLeadScore"],
                    "supplyPreScore": setup["supplyScore"],
                    "catalystScore": setup["catalystScore"],
                    "overextensionRisk": setup["overextensionRisk"],
                    "overextensionReasons": " | ".join(setup["overextensionReasons"]),
                    "momentumContinuationScore": momentum["totalScore"],
                    "trendStrengthScore": momentum["trendStrengthScore"],
                    "relativeStrengthScore": momentum["relativeStrengthScore"],
                    "nearHighScore": momentum["nearHighScore"],
                    "volumeConfirmationScore": momentum["volumeConfirmationScore"],
                    "sectorLeaderScore": momentum["sectorLeaderScore"],
                    "supplyContinuationScore": momentum["supplyContinuationScore"],
                }
                _sector_counts_us[_sec_us] = _sector_counts_us.get(_sec_us, 0) + 1
                rows_out.append(row)
                count += 1

            key = f"{mode}_{horizon}"
            # 데이터 정상 로드된 완결 실행에서 0건 = "오늘 이 조합 후보 없음"이므로 옛 stale 파일을
            # 보존하지 말고 비운다(KR 생성기와 동일 처리). 데이터 로드 실패(all_scored 비었음)면 보존.
            _write_force = bool(all_scored)
            out_path = REPORTS / f"mone_v36_final_recommendations_us_{mode}_{horizon}.csv"
            _write_csv(out_path, rows_out, force=_write_force)
            results[key] = len(rows_out)
            filter_stages[key] = {**stages, "PUBLISHED": len(rows_out),
                                  "NOT_REACHED_AFTER_LIMIT": len(scored_combo) - len(rows_out) - sum(stages.values())}
            print(f"  [US {mode:12s}/{horizon:5s}] {len(rows_out):2d}종목 → {out_path.name}")

            tv_path = REPORTS / f"mone_v36_final_trade_validation_us_{mode}_{horizon}.csv"
            _write_csv(tv_path, [{**r, "validationStatus": "PENDING", "validationDate": ""} for r in rows_out], force=_write_force)

    scan_coverage = _configured_scan_coverage(ohlcv_all)
    status = {
        "generatedAt": now,
        "source": "us_ohlcv_quant_scanner",
        "symbols": len(ohlcv_all),
        "liveSymbols": len(prices),
        "scanCoverage": scan_coverage,
        "marketRegime": regime,
        "evFiltered": ev_filtered,
        "results": results,
        "filterStages": filter_stages,
    }
    (REPORTS / "us_recommendation_gen_status.json").write_text(
        json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    total = sum(results.values())
    print(f"[{now}] US 완료: {total}건 생성")
    return status


if __name__ == "__main__":
    generate_us_recommendations()
