"""
OHLCV + KIS 현재가 기반으로 KR 추천 파일 18개 직접 생성.
predictions.csv에 의존하지 않음 → GitHub Actions에서 매일 신선한 추천 생성 가능.

출력: reports/mone_v36_final_recommendations_kr_{mode}_{horizon}.csv  (9개)
      reports/mone_v36_final_trade_validation_kr_{mode}_{horizon}.csv (9개)
"""
from __future__ import annotations

import csv
from collections import Counter
import json
import math
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
# `python scripts/generate_kr_recommendations.py`로 직접 실행하면 sys.path[0]가
# scripts/ 라서 `import scripts.*`가 ModuleNotFoundError를 낸다. 레포 루트를 먼저
# 꽂아야 아래 `from scripts.walk_forward_backtest ...`가 동작한다. (US 생성기는
# 이미 ROOT를 꽂아서 정상, KR만 누락되어 있어 매일 추천 생성이 조용히 실패했다.)
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "mone-web-app" / "backend"))

# `regime_kr` / `regime_us` / `regime_source`는 scripts/ 안에 있다. 레포 루트만
# sys.path에 있으면 `python -c`로 이 모듈을 import했을 때 ModuleNotFoundError가
# 난다(실제로 test_us_market_regime_staleness가 그렇게 깨졌다). **append**로
# 넣는다 — 맨 앞에 꽂으면 위에서 지키려던 import 우선순위가 깨진다.
_SCRIPTS_DIR = str(ROOT / "scripts")
if _SCRIPTS_DIR not in sys.path:
    sys.path.append(_SCRIPTS_DIR)

from scripts.walk_forward_backtest import TRADE_COST_PCT  # 매수수수료+매도세+슬리피지 ≈ 0.345%, 백테스트와 동일 산식 유지
from scripts.kr_close_paths import KIS_CLOSE_SOURCE, kr_close_files

OHLCV_DIR = ROOT / "data" / "market" / "ohlcv"


def _load_factor_adjustments() -> dict:
    """팩터 회귀 기반 필터 조정값 로드. 없으면 빈 dict 반환."""
    try:
        p = ROOT / "reports" / "factor_based_filter_adjustments.json"
        if p.exists():
            doc = json.loads(p.read_text(encoding="utf-8"))
            if doc.get("status") == "APPLIED":
                # **자기 시장의 조정을 먼저 쓴다.** 풀링 조정은 국장에서 배운
                # 계수를 미장에 그대로 적용해 왔다(2026-07-29 발견). 시장별
                # 회귀는 rsi 계수가 KR 0.093 vs US 0.237로 2.5배 다르고,
                # 시장별 R2(0.127/0.119)가 풀링(0.062)의 2배다.
                mine = ((doc.get("byMarket") or {}).get("kr") or {})
                if mine.get("status") == "APPLIED" and mine.get("adjustments"):
                    return mine["adjustments"]
                return doc.get("adjustments", {})
    except Exception:
        pass
    return {}


_FACTOR_ADJ = _load_factor_adjustments()
REPORTS = ROOT / "reports"
DATA_STOCKAPP = ROOT / "data" / "stockapp"

MODES = ("conservative", "balanced", "aggressive")
HORIZONS = ("short", "swing", "mid")
RECOMMENDATION_MODEL_VERSION = "mone-v36-deterministic-ranker-v1"
MODE_LABELS = {"conservative": "보수", "balanced": "균형", "aggressive": "공격"}
HORIZON_LABELS = {"short": "단기", "swing": "스윙", "mid": "중기"}

MIN_OHLCV_ROWS = 30
TOP_N = 12  # 조합당 최대 추천 수


# ── 지표 계산 (quant_scanner 독립 복사)

def _num(v: Any) -> float | None:
    try:
        raw = re.sub(r"[,원$%]", "", str(v or "")).strip()
        if not raw or raw.lower() in {"nan", "none", "null", "-"}:
            return None
        f = float(raw)
        return None if math.isnan(f) else f
    except Exception:
        return None


def _read_csv(path: Path) -> list[dict[str, Any]]:
    if not path.is_file() or path.stat().st_size <= 0:
        return []
    for enc in ("utf-8-sig", "utf-8", "cp949"):
        try:
            with path.open(encoding=enc, newline="") as f:
                return [dict(r) for r in csv.DictReader(f)]
        except Exception:
            continue
    return []


def _write_csv(path: Path, rows: list[dict[str, Any]], force: bool = False) -> None:
    if not rows and not force:
        # 빈 rows → 기존 파일이 있으면 보존 (operational_check.py가 생성한 파일 덮어씌우지 않음)
        if path.exists() and path.stat().st_size > 10:
            return
        # 기존 파일도 없을 때만 빈 파일 생성
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8-sig")
        return
    # force=True: 의도적으로 비우는 것(예: 약세장 공격형 비활성화)이므로
    # 기존 파일이 있어도 보존하지 않고 그대로 비운다.
    path.parent.mkdir(parents=True, exist_ok=True)
    if not rows:
        path.write_text("", encoding="utf-8-sig")
        return
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)


def _series(rows: list[dict], key: str) -> list[float]:
    aliases = {
        "close": ["close", "Close", "종가"],
        "high":  ["high",  "High",  "고가"],
        "low":   ["low",   "Low",   "저가"],
        "volume":["volume","Volume","거래량"],
        "open":  ["open",  "Open",  "시가"],
    }[key]
    out: list[float] = []
    for row in rows:
        for a in aliases:
            v = _num(row.get(a))
            if v is not None:
                out.append(v)
                break
    return out


def _ma(vals: list[float], p: int) -> float | None:
    return sum(vals[-p:]) / p if len(vals) >= p else None


def _rsi(vals: list[float], p: int = 14) -> float | None:
    if len(vals) <= p:
        return None
    gains = [max(vals[i] - vals[i-1], 0) for i in range(len(vals)-p, len(vals))]
    losses = [abs(min(vals[i] - vals[i-1], 0)) for i in range(len(vals)-p, len(vals))]
    ag, al = sum(gains)/p, sum(losses)/p
    return 100.0 if al == 0 else 100 - 100/(1 + ag/al)


def _atr(h: list[float], l: list[float], c: list[float], p: int = 14) -> float | None:
    # 길이가 다른 시리즈가 들어오면 인덱싱이 터진다(_aligned_ohlc_rows가 앞단에서
    # 막지만, 다른 호출자가 생겨도 한 종목 때문에 전체 생성이 죽지 않게 방어).
    n = min(len(h), len(l), len(c))
    if n <= p:
        return None
    rs = [max(h[i]-l[i], abs(h[i]-c[i-1]), abs(l[i]-c[i-1])) for i in range(n-p, n)]
    return sum(rs) / p


def _mdd(vals: list[float], p: int = 20) -> float | None:
    if len(vals) < p:
        return None
    w, peak, worst = vals[-p:], vals[-p], 0.0
    for v in w:
        peak = max(peak, v)
        if peak > 0:
            worst = min(worst, (v - peak) / peak * 100)
    return worst


def _momentum(vals: list[float], p: int) -> float | None:
    if len(vals) <= p or vals[-p-1] == 0:
        return None
    return (vals[-1] - vals[-p-1]) / vals[-p-1] * 100


def _aligned_ohlc_rows(rows: list[dict]) -> list[dict]:
    """open/high/low/close가 모두 파싱되는 행만 남긴다.

    `_series`는 컬럼별로 독립적으로 파싱해서 실패한 값을 건너뛴다. 그래서 어느
    한 컬럼만 깨진 행이 있으면 그 뒤로 배열 길이가 어긋나고, high/low가 close와
    **하루씩 밀려서** 지표가 조용히 틀린다. 운이 나쁘면 `_atr`이 IndexError로
    죽으면서 KR 추천 생성 전체가 멈춘다.

    2026-07-27 실측: kr_007660_daily.csv 1427행(2020-02-24)이 두 행이 합쳐진
    형태로 깨져 있었고(high="332020-05-14", low="kr"), 그 한 종목 때문에
    generate_kr_recommendations가 통째로 크래시해 추천이 7-23부터 멈춰 있었다.
    """
    clean: list[dict] = []
    for row in rows:
        if all(
            _num(row.get(a) if row.get(a) is not None else row.get(a.capitalize())) is not None
            for a in ("open", "high", "low", "close")
        ):
            clean.append(row)
    return clean


def indicators(rows: list[dict]) -> dict[str, float | None]:
    # 깨진 행은 여기서 한 번에 떨어내 모든 시리즈의 길이·정렬을 보장한다.
    rows = _aligned_ohlc_rows(rows)
    # 오늘 날짜(장중 반일 데이터) 포함 여부 감지 → 거래량 계산 기준에서 제외
    from datetime import date as _date
    _today = _date.today().isoformat()
    _rows_v = rows  # 거래량 계산용 — 당일 제외 시 사용
    if rows and str(rows[-1].get("date", "")).startswith(_today):
        _rows_v = rows[:-1] if len(rows) > 1 else rows  # 당일 제외

    c = _series(rows, "close")
    h = _series(rows, "high")
    l = _series(rows, "low")
    v = _series(_rows_v, "volume")   # 당일 제외된 거래량 사용
    v_latest_row = _series(rows, "volume")  # 최신 거래량(당일 포함)은 별도 보관
    latest = c[-1] if c else None
    ma20 = _ma(c, 20)
    ma60 = _ma(c, 60)
    vm20 = _ma(v, 20)
    h52 = max(h[-252:]) if len(h) >= 252 else (max(h) if h else None)
    std20 = (sum((x - ma20)**2 for x in c[-20:])/20)**0.5 if ma20 and len(c) >= 20 else None
    bb_u = (ma20 + std20*2) if ma20 and std20 else None
    bb_l = (ma20 - std20*2) if ma20 and std20 else None
    bb_b = ((latest - bb_l)/(bb_u - bb_l)) if latest and bb_u and bb_l and bb_u != bb_l else None
    gap = None
    if len(c) >= 2 and c[-2] > 0:
        op = _series(rows, "open")
        if op:
            gap = (op[-1] - c[-2]) / c[-2] * 100
    consec = 0
    for i in range(len(c)-1, 0, -1):
        if c[i] > c[i-1]:
            consec += 1
        else:
            break
    # 최근 5거래일 양봉 비율 (종가>전일종가) — 추세 품질 필터에 사용
    _n5 = min(5, len(c) - 1)
    bull5 = sum(1 for i in range(len(c) - _n5, len(c)) if i > 0 and c[i] > c[i-1])
    bull_ratio5 = bull5 / _n5 if _n5 > 0 else 0.0
    # 볼린저 스퀴즈 (밴드폭 최근 20일 최소값 근접)
    atr14 = _atr(h, l, c)
    bb_width = (bb_u - bb_l) / ma20 * 100 if bb_u and bb_l and ma20 else None

    # ── Pre-Rise Score용 추가 피처 (오를 종목 vs 오른 종목 구분) ──────────────
    # 저점 상승: 최근 10일을 절반으로 나눠 앞 절반 최저가보다 뒤 절반 최저가가 높은가
    _lows10 = l[-10:] if len(l) >= 10 else []
    rising_lows = (
        len(_lows10) >= 6 and min(_lows10[:len(_lows10)//2]) < min(_lows10[len(_lows10)//2:])
    )
    # 상승일/하락일 거래량 비율(최근 20일) — 매집은 상승일에 거래량이 더 붙는다
    _n20v = min(20, len(c) - 1)
    _up_vol   = [v[i] for i in range(len(c) - _n20v, len(c)) if i > 0 and i < len(v) and c[i] > c[i - 1]]
    _down_vol = [v[i] for i in range(len(c) - _n20v, len(c)) if i > 0 and i < len(v) and c[i] < c[i - 1]]
    vol_updown_ratio = (
        (sum(_up_vol) / len(_up_vol)) / (sum(_down_vol) / len(_down_vol))
        if _up_vol and _down_vol and sum(_down_vol) > 0 else None
    )
    # 변동성 수렴: 현재 ATR이 10일 전 시점 ATR보다 충분히 줄었는가
    atr14_prior = _atr(h[:-10], l[:-10], c[:-10]) if len(c) >= 24 else None
    atr_contracting = bool(atr14 and atr14_prior and atr14 < atr14_prior * 0.85)
    # 박스권 상단까지 거리 (최근 60일 고가 기준 — 52주보다 짧은 호라이즌의 돌파 기준선)
    box_high = max(h[-60:]) if len(h) >= 60 else (max(h) if h else None)
    distance_to_box_top = ((box_high - latest) / latest * 100) if box_high and latest else None
    # 최근 5일 가격 변동폭 — 작을수록 "아직 가격에 반영 안 됨"
    recent5_range_pct = (
        (max(c[-5:]) - min(c[-5:])) / min(c[-5:]) * 100
        if len(c) >= 5 and min(c[-5:]) > 0 else None
    )

    return {
        "ma5":  _ma(c, 5), "ma20": ma20, "ma60": ma60, "ma120": _ma(c, 120),
        "rsi14": _rsi(c), "atr14": atr14, "mdd20": _mdd(c),
        "volumeRatio20": (v[-1]/vm20 if v and vm20 else None),      # 당일 제외 거래량 기준
        "volumeValue": (latest * v_latest_row[-1] if latest and v_latest_row else None),
        "distanceToMa20": ((latest - ma20)/ma20*100 if latest and ma20 else None),
        "distanceToMa60": ((latest - ma60)/ma60*100 if latest and ma60 else None),
        "recentMomentum5": _momentum(c, 5), "recentMomentum20": _momentum(c, 20),
        "distanceTo52wHigh": ((latest - h52)/h52*100 if latest and h52 else None),
        "bbPercentB": bb_b, "consecutiveUpDays": float(consec), "gapUpPct": gap,
        "bullRatio5": round(bull_ratio5, 2),
        "bbWidth": round(bb_width, 2) if bb_width else None,
        "atr14Pct": round(atr14 / latest * 100, 2) if atr14 and latest else None,
        "latest": latest,
        "risingLows": rising_lows,
        "volumeUpDownRatio": round(vol_updown_ratio, 2) if vol_updown_ratio else None,
        "atrContracting": atr_contracting,
        "distanceToBoxTop": round(distance_to_box_top, 2) if distance_to_box_top is not None else None,
        "recent5RangePct": round(recent5_range_pct, 2) if recent5_range_pct is not None else None,
    }


_MODE_WEIGHTS: dict[str, dict[str, float]] = {
    "conservative": {"riskScore":0.35,"entryScore":0.20,"rrScore":0.15,"momentumScore":0.15,"qualityScore":0.10,"newsRiskPenalty":0.05,"upsideScore":0.0},
    "balanced":     {"upsideScore":0.25,"riskScore":0.25,"rrScore":0.20,"momentumScore":0.15,"entryScore":0.10,"newsRiskPenalty":0.05,"qualityScore":0.0},
    "aggressive":   {"upsideScore":0.35,"momentumScore":0.25,"rrScore":0.15,"entryScore":0.10,"riskScore":0.10,"newsRiskPenalty":0.05,"qualityScore":0.0},
}

_HORIZON_BANDS: dict[str, dict] = {
    "short": {"stop": 0.961, "target": 1.060, "min_rr": 1.5},
    "swing": {"stop": 0.935, "target": 1.130, "min_rr": 1.8},
    "mid":   {"stop": 0.905, "target": 1.220, "min_rr": 2.0},
}

_MODE_RISK   = {"conservative": 0.85, "balanced": 1.0, "aggressive": 1.20}
_MODE_REWARD = {"conservative": 0.80, "balanced": 1.0, "aggressive": 1.30}


def _sub_scores(ind: dict) -> dict[str, float]:
    rsi = ind.get("rsi14"); mdd = ind.get("mdd20"); d20 = ind.get("distanceToMa20")
    d60 = ind.get("distanceToMa60"); mom5 = ind.get("recentMomentum5")
    mom20 = ind.get("recentMomentum20"); vr = ind.get("volumeRatio20")
    bb_b = ind.get("bbPercentB"); cup = ind.get("consecutiveUpDays")
    d52 = ind.get("distanceTo52wHigh")

    up = 50.0
    if mom5:  up += max(-15.0, min(20.0, mom5*1.5))
    if mom20: up += max(-10.0, min(15.0, mom20*0.8))
    if d60 and d60 > 0: up += min(8.0, d60*0.4)
    if d52 and -2.0 <= d52 <= 0: up += 8.0
    upsideScore = max(0.0, min(100.0, up))

    risk = 60.0
    if mdd: risk += max(-20.0, min(15.0, 15.0 + mdd*1.2))
    if rsi:
        if rsi > 80:   risk -= 20.0
        elif rsi > 70: risk -= 10.0
        elif 40 <= rsi <= 65: risk += 8.0
    if bb_b and bb_b > 1.0: risk -= 10.0
    if cup and cup >= 5: risk -= 8.0
    riskScore = max(0.0, min(100.0, risk))

    mom = 50.0
    if mom5:  mom += max(-12.0, min(18.0, mom5*1.2))
    if mom20: mom += max(-8.0,  min(12.0, mom20*0.6))
    if d20 and d20 > 0: mom += min(10.0, d20*0.5)
    if vr and vr >= 2.0: mom += 10.0
    momentumScore = max(0.0, min(100.0, mom))

    ent = 50.0
    if d20 is not None:
        if   -5.0 <= d20 <= 3.0:  ent += 25.0
        elif -8.0 <= d20 < -5.0:  ent += 15.0
        elif  3.0 < d20 <= 8.0:   ent += 5.0
        elif d20 > 8.0:            ent -= 15.0
        elif d20 < -10.0:          ent -= 10.0
    entryScore = max(0.0, min(100.0, ent))

    rr = 50.0
    if d20 is not None and d60 is not None:
        pot = d60 - d20
        if pot > 5:    rr += min(20.0, pot*1.0)
        elif pot < 0:  rr -= min(20.0, abs(pot)*0.8)
    rrScore = max(0.0, min(100.0, rr))

    qual = 50.0
    if mdd and mdd > -15.0: qual += 15.0
    if d60 and d60 > -5.0:  qual += 15.0
    if rsi and 30 <= rsi <= 70: qual += 10.0
    qualityScore = max(0.0, min(100.0, qual))

    news = 0.0
    if rsi:
        if rsi > 80: news = 15.0
        elif rsi > 75: news = 8.0

    return {"upsideScore": round(upsideScore,1), "riskScore": round(riskScore,1),
            "momentumScore": round(momentumScore,1), "entryScore": round(entryScore,1),
            "rrScore": round(rrScore,1), "qualityScore": round(qualityScore,1), "newsRiskPenalty": round(news,1)}


# ── Setup Score: "오른 종목"이 아니라 "오를 종목"을 찾기 위한 선행 신호 점수 ──────
#
# _sub_scores()/_final_score()는 가격이 이미 움직인 뒤의 추세·리스크를 점수화한다.
# 이 점수는 반대로 "가격이 크게 움직이기 전에 먼저 정렬되는 신호"(매집·변동성 수렴·
# 눌림목·섹터 선행·수급·재료)를 따로 점수화해서, 급등 후 추격 매수를 거르고 준비
# 단계의 후보를 골라내는 데 쓴다. 가중치는 의도적으로 사람이 읽을 수 있는 정수로
# 두고(15/12/10/8/7/5/-15/-8), 이 백테스트 구간에 맞춰 최적화하지 않았다 — 신호
# 자체가 미래 수익과 상관이 있는지를 scripts/backtest_pre_rise_score.py로 검증한다.
#
# ⚠️ 2026-06-29 검증 결과(docs/validation/pre_rise_score_validation_{kr,us}.json):
# 이 점수가 높을수록 실제로 더 올랐다는 증거가 없다(US Spearman -0.098, KR -0.008).
# 그래서 "setup_score"(셋업/준비 신호 관찰값)라고만 부르고, "오를 확률"이나 "매수
# 우선순위"처럼 들리는 이름·문구는 쓰지 않는다. 추천 필터/순위/EV에도 연결하지
# 않았다 — 순수 표시·진단용이다.

def overextension_risk(ind: dict) -> tuple[float, list[str]]:
    """이미 과도하게 움직인 종목의 위험도(0~40, 높을수록 위험). 추격매수 경고용.

    "이미 움직였다"는 사실 자체가 아니라 "단기간에 너무 멀리 갔다"를 본다 — 강하게
    계속 가는 추세 종목을 무조건 깎으면 안 된다는 피드백을 반영해, 임계값을 꽤 높게
    잡았다(단기 +20%, 이격 +15%, 갭 +8%, RSI 75). 이 점수가 높다고 "팔아야 한다"는
    뜻이 아니라 "신규 추격 진입은 위험하다"는 뜻이다.
    """
    risk = 0.0
    reasons: list[str] = []
    mom5 = ind.get("recentMomentum5")
    d20 = ind.get("distanceToMa20")
    gap = ind.get("gapUpPct")
    rsi = ind.get("rsi14")

    if mom5 is not None and mom5 >= 20.0:
        risk += 15.0
        reasons.append(f"최근5일 +{mom5:.1f}% 급등")
    if d20 is not None and d20 >= 15.0:
        risk += 10.0
        reasons.append(f"20일선 대비 +{d20:.1f}% 이격")
    if gap is not None and gap >= 8.0:
        risk += 10.0
        reasons.append(f"갭상승 +{gap:.1f}%")
    if rsi is not None and rsi >= 75.0:
        risk += 8.0
        reasons.append(f"RSI {rsi:.0f} 과열")
    return round(min(40.0, risk), 1), reasons


def setup_score(
    ind: dict,
    supply_row: dict | None = None,
    sector_lead_gap: float | None = None,
    dart_row: dict | None = None,
    news_penalty: float = 0.0,
) -> dict[str, Any]:
    """오를 종목(준비 단계) 셋업 점수. 0~100 근방, 음수 가능(과열 위험이 크면).

    "오를 확률"이 아니다 — 백테스트로 미래 수익률과의 상관을 확인했지만 유의미한
    신호를 못 찾았다(모듈 상단 주석 참고). 어떤 준비 신호가 관찰됐는지 보여주는
    진단용 값으로만 쓴다.

    sector_lead_gap: 섹터 평균 모멘텀 - 이 종목 모멘텀. 양수가 크면 "섹터는 강한데
    이 종목은 아직 안 움직임"(섹터 후발 후보).
    """
    rsi = ind.get("rsi14")
    mom20 = ind.get("recentMomentum20")
    d20 = ind.get("distanceToMa20")
    d60 = ind.get("distanceToMa60")
    vr = ind.get("volumeRatio20")
    vol_ud = ind.get("volumeUpDownRatio")
    rising_lows = bool(ind.get("risingLows"))
    atr_contracting = bool(ind.get("atrContracting"))
    box_dist = ind.get("distanceToBoxTop")
    range5 = ind.get("recent5RangePct")

    components: dict[str, float] = {}

    # 1) 매집 점수 — 가격은 조용한데 거래량/수급이 먼저 들어옴
    accumulation = 0.0
    quiet_price = (range5 is not None and range5 <= 6.0) or (mom20 is not None and -3.0 <= mom20 <= 8.0)
    if quiet_price and vr is not None and 1.2 <= vr <= 2.2:
        accumulation += 7.0
    if vol_ud is not None and vol_ud >= 1.1:
        accumulation += 4.0
    if rising_lows:
        accumulation += 4.0
    components["accumulationScore"] = round(min(15.0, accumulation), 1)

    # 2) 수렴 점수 — 변동성이 줄면서 박스권 상단이 가까워짐 (돌파 직전)
    convergence = 0.0
    if atr_contracting:
        convergence += 5.0
    if _ma_convergence(ind):
        convergence += 4.0
    if box_dist is not None and 0.5 <= box_dist <= 5.0:
        convergence += 3.0
    components["convergenceScore"] = round(min(12.0, convergence), 1)

    # 3) 눌림목 점수 — 상승 추세 유지하며 조정, RSI 과열 해소
    pullback = 0.0
    uptrend = (d60 is not None and d60 > 0) or (mom20 is not None and mom20 > 5.0)
    cooled = rsi is not None and 38.0 <= rsi <= 62.0
    mild_pullback = d20 is not None and -8.0 <= d20 <= 1.0
    if uptrend and mild_pullback:
        pullback += 6.0
    if cooled:
        pullback += 4.0
    components["pullbackScore"] = round(min(10.0, pullback), 1)

    # 4) 섹터 선행 점수 — 섹터는 강한데 이 종목은 아직 후발
    sector_lead = 0.0
    if sector_lead_gap is not None and sector_lead_gap > 0:
        sector_lead = min(8.0, sector_lead_gap * 0.8)
    components["sectorLeadScore"] = round(sector_lead, 1)

    # 5) 수급 점수 — 기관/외국인 순매수
    supply_score = 0.0
    if supply_row:
        inst5d = supply_row.get("inst5d") or 0.0
        foreign5d = supply_row.get("foreign5d") or 0.0
        if inst5d > 0 and foreign5d > 0:
            supply_score = 7.0
        elif inst5d > 0 or foreign5d > 0:
            supply_score = 4.0
    components["supplyScore"] = round(supply_score, 1)

    # 6) 재료 점수 — 실적/재무 개선
    catalyst = 0.0
    if dart_row:
        eps_g = dart_row.get("eps_growth")
        rev_g = dart_row.get("revenue_growth")
        roe = dart_row.get("roe")
        if eps_g and eps_g >= 15: catalyst += 2.0
        if rev_g and rev_g >= 10: catalyst += 1.5
        if roe and roe >= 12: catalyst += 1.5
    catalyst = max(0.0, catalyst - min(3.0, news_penalty * 0.2))
    components["catalystScore"] = round(min(5.0, catalyst), 1)

    risk, risk_reasons = overextension_risk(ind)
    components["overextensionRisk"] = risk

    total = sum(v for k, v in components.items() if k != "overextensionRisk") - risk
    components["totalScore"] = round(total, 1)
    components["overextensionReasons"] = risk_reasons  # type: ignore[assignment]
    return components


def recommendation_bucket(ind: dict, setup: dict[str, Any], pullback_label: str = "") -> tuple[str, str]:
    """추천 후보를 6분류 중 하나로 라벨링. 반환: (버킷, 설명)."""
    risk = setup.get("overextensionRisk", 0.0)
    total = setup.get("totalScore", 0.0)
    box_dist = ind.get("distanceToBoxTop")
    acc = setup.get("accumulationScore", 0.0)
    conv = setup.get("convergenceScore", 0.0)
    sector_lead = setup.get("sectorLeadScore", 0.0)

    if risk >= 15.0:
        return "추격금지", "최근 급등/과열 — 신규 진입 금지, 눌림 또는 재정렬 대기"
    if conv >= 7.0 and box_dist is not None and box_dist <= 3.0:
        return "돌파대기", f"박스권 상단 {box_dist:.1f}% 이내, 변동성 수렴 — 돌파+거래량 확인 시 진입 검토"
    if pullback_label in ("눌림 확인 완료", "눌림 진행 중"):
        return "눌림목대기", "상승 추세 유지하며 조정 중 — 반등 확인 전 매수 금지"
    if sector_lead >= 5.0:
        return "섹터후발", "섹터 전반 강세, 이 종목은 아직 후발 — 대장주 추세 확인 후 검토"
    if acc >= 10.0:
        return "매집의심", "가격은 조용한데 거래량/수급이 먼저 들어옴 — 변화 시작 전 관찰"
    if total >= 20.0:
        return "오늘진입가능", "준비 신호 다수 충족 — 조건부 진입 검토 가능"
    return "관찰후보", "아직 준비 신호 부족 — 관심종목으로만 유지"


# ── Momentum Continuation Score: setup_score의 반대편 — "이미 움직이지만 계속 갈 후보" ──
#
# 2026-06-29 docs/validation/pre_rise_score_validation_{kr,us}.json 버킷 분석 결과,
# "추격금지"로 분류한 종목들이 오히려 20일 기준 가장 좋은 평균수익을 냈다(US +15.4%,
# 승률 72%). setup_score는 "아직 안 움직인 후보"만 보므로 이런 종목을 구조적으로 놓친다.
# 그래서 정반대 철학의 점수를 따로 둔다 — "이미 움직인 게 나쁜 게 아니라, 건강하게
# 계속 가고 있는지"를 본다. setup_score와 절대 합산하지 않는다(섞으면 안 된다는 피드백).
#
# 다만 추격금지 버킷의 평균 최대역행(MAE)도 가장 컸다(US 20일 -7.3%, KR -9.7%) — 즉
# "평균은 좋지만 변동성도 크다"는 뜻이다. 그래서 이 점수도 "오를 확률"이 아니라
# "건강한 추세 지속 신호 관찰값"으로만 부르고, 검증 전까지 추천 로직에 연결하지 않는다.

def momentum_continuation_score(
    ind: dict,
    supply_row: dict | None = None,
    sector_lead_gap: float | None = None,
) -> dict[str, Any]:
    """이미 움직인 종목 중 "건강하게 계속 갈 가능성"을 점수화. 0~100 근방.

    sector_lead_gap: 섹터 평균 모멘텀 - 이 종목 모멘텀. 음수가 크면 "이 종목이 섹터를
    이끌고 있다"(대장주).
    """
    ma5 = ind.get("ma5"); ma20 = ind.get("ma20"); ma60 = ind.get("ma60")
    d20 = ind.get("distanceToMa20")
    mom5 = ind.get("recentMomentum5")
    mom20 = ind.get("recentMomentum20")
    vr = ind.get("volumeRatio20")
    d52 = ind.get("distanceTo52wHigh")

    components: dict[str, float] = {}

    # 1) 추세 강도 — 정배열 + 20일선 위
    trend = 0.0
    ma_full_align = bool(ma5 and ma20 and ma60 and ma5 > ma20 > ma60)
    if ma_full_align:
        trend += 6.0
    if d20 is not None and d20 > 0:
        trend += min(6.0, d20 * 0.3)
    components["trendStrengthScore"] = round(min(12.0, trend), 1)

    # 2) 상대강도 — 최근 모멘텀
    rel = 0.0
    if mom20 is not None and mom20 > 0:
        rel += min(10.0, mom20 * 0.5)
    if mom5 is not None and mom5 > 0:
        rel += min(5.0, mom5 * 0.5)
    components["relativeStrengthScore"] = round(min(15.0, rel), 1)

    # 3) 신고가 근접 — 52주 고가 대비 거리
    near_high = 0.0
    if d52 is not None and -5.0 <= d52 <= 0.5:
        near_high = 8.0
    components["nearHighScore"] = round(near_high, 1)

    # 4) 거래량 동반 — 상승 + 거래량 증가
    vol_confirm = 0.0
    if vr is not None and vr >= 1.5 and mom5 is not None and mom5 > 0:
        vol_confirm = 7.0
    elif vr is not None and vr >= 1.2 and mom5 is not None and mom5 > 0:
        vol_confirm = 3.0
    components["volumeConfirmationScore"] = round(vol_confirm, 1)

    # 5) 섹터 대장주 — 이 종목이 섹터 평균보다 강함
    sector_leader = 0.0
    if sector_lead_gap is not None and sector_lead_gap < 0:
        sector_leader = min(8.0, abs(sector_lead_gap) * 0.8)
    components["sectorLeaderScore"] = round(sector_leader, 1)

    # 6) 수급 지속 — 기관/외국인 순매수
    supply_score = 0.0
    if supply_row:
        inst5d = supply_row.get("inst5d") or 0.0
        foreign5d = supply_row.get("foreign5d") or 0.0
        if inst5d > 0 and foreign5d > 0:
            supply_score = 8.0
        elif inst5d > 0 or foreign5d > 0:
            supply_score = 4.0
    components["supplyContinuationScore"] = round(supply_score, 1)

    components["totalScore"] = round(sum(components.values()), 1)
    return components


def _final_score(ind: dict, mode: str, horizon: str) -> float:
    sub = _sub_scores(ind)
    w = _MODE_WEIGHTS.get(mode, _MODE_WEIGHTS["balanced"])
    final = sum(sub[k]*v for k, v in w.items() if k != "newsRiskPenalty") - sub["newsRiskPenalty"]*w.get("newsRiskPenalty", 0.05)

    rsi = ind.get("rsi14"); d20 = ind.get("distanceToMa20"); d60 = ind.get("distanceToMa60")
    mdd = ind.get("mdd20"); vr = ind.get("volumeRatio20"); bb_b = ind.get("bbPercentB")
    cup = ind.get("consecutiveUpDays"); gap = ind.get("gapUpPct"); d52 = ind.get("distanceTo52wHigh")
    mom5 = ind.get("recentMomentum5")

    if horizon == "short":
        if d20 and abs(d20) > 5.0: final -= 5.0
        if mom5 and mom5 > 0: final += min(5.0, mom5*0.5)
        if rsi and rsi > 80: final -= 8.0
    elif horizon == "swing":
        if d20 and -15.0 <= d20 <= -3.0: final += 5.0
        if d60 and d60 > -10.0: final += 3.0
    elif horizon == "mid":
        if d60 and d60 > -5.0: final += 6.0
        if mdd and mdd > -15.0: final += 4.0

    if mode == "aggressive":
        if rsi and rsi > 80: final -= 12.0
        if mom5 and mom5 > 15.0: final -= 8.0
    if cup and cup >= 5 and vr and vr < 0.7: final -= 12.0
    if rsi and rsi > 80 and bb_b and bb_b > 1.0: final -= 15.0
    if gap and gap >= 15.0: final -= 15.0
    if d52 and -2.0 <= d52 <= 0 and vr and vr >= 2.0: final += 6.0
    if mode == "conservative":
        if rsi and 40 <= rsi <= 60: final += 5.0
        if d20 and -3.0 <= d20 <= 2.0: final += 4.0
    return max(0.0, min(100.0, round(final, 1)))


def _decide_timing(score: float, ind: dict, mode: str, horizon: str, ev: float | None) -> tuple[str, str, str]:
    """
    진입 타이밍 판단.
    반환: (decisionBucket, timingLabel, timingReason)

    decisionBucket:
      "오늘 진입"   — 지금이 최적 구간 (MA 근처 진입 / 신고가 돌파 / 스퀴즈 돌파)
      "대기 관찰"   — 1~수일 후 더 나은 진입 예상
      "기다림"      — 조건 미충족, 중기 대기
      "보류"        — EV 음수(보수) 또는 과열
    """
    d20 = ind.get("distanceToMa20")
    d60 = ind.get("distanceToMa60")
    rsi = ind.get("rsi14")
    mom5 = ind.get("recentMomentum5")
    mom20 = ind.get("recentMomentum20")
    bb_b = ind.get("bbPercentB")
    bb_squeeze = ind.get("bbSqueeze", False)
    ma_conv = _ma_convergence(ind)
    vr = ind.get("volumeRatio20")
    d52 = ind.get("distanceTo52wHigh")
    atr_pct = ind.get("atr14Pct")  # ATR/현재가 비율

    # ── 보류 조건
    if ev is not None and ev < 0 and mode == "conservative":
        return "보류", "매수 보류", "EV 음수 — 기댓값 불리"
    if rsi and rsi >= 80 and not (d52 and d52 >= -1.0 and vr and vr >= 2.0):
        # RSI 과열이어도 신고가 돌파+거래량이면 예외
        return "보류", "과열 대기", f"RSI {rsi:.0f} 과열 — 눌림 확인 후 재진입"
    if bb_b and bb_b > 1.0 and not bb_squeeze:
        return "보류", "과열 대기", "볼린저 상단 돌파 — 추격 금지"

    # ── 오늘 진입 Case 1: 52주 신고가 실제 돌파 (위에 매물 없음)
    # d52 >= 0 = 신고가 갱신 또는 초과, 위에 매물 없음 → 추격 가능
    if d52 is not None and d52 >= 0 and vr is not None and vr >= 1.5:
        if mode == "conservative":
            return "대기 관찰", "신고가 돌파 관찰", f"52주 신고가 돌파 — 보수형은 거래량 추가 확인 후 분할 진입"
        reason = f"52주 신고가 돌파 (d52 +{d52:.1f}%) + 거래량 {vr:.1f}x — 위에 매물 없음"
        return "오늘 진입", "신고가 돌파", reason

    # 신고가 근접 (3% 이내): 돌파 직전 — 대기 관찰로 처리
    if d52 is not None and -3.0 <= d52 < 0 and vr is not None and vr >= 1.3:
        reason = f"52주 신고가 {abs(d52):.1f}% 이내 — 돌파 확인 후 진입 고려"
        return "대기 관찰", "신고가 근접", reason

    # ── 오늘 진입 Case 2: 볼린저 스퀴즈 방향 확정
    if bb_squeeze and bb_b is not None and bb_b > 0.6 and score >= 55:
        reason = f"볼린저 스퀴즈 발산 (B% {bb_b:.2f}) — 상단 방향 확정"
        return "오늘 진입", "스퀴즈 돌파", reason

    # ── 오늘 진입 Case 3: 20일선 근처 + 조건 충족
    entry_zone = d20 is not None and -5.0 <= d20 <= 5.0
    trend_ok = (mom5 is not None and mom5 >= 0) or (mom20 is not None and mom20 >= 0)
    score_ok = score >= 60

    if score_ok and entry_zone and trend_ok:
        if ma_conv:
            return "오늘 진입", "수렴 진입", "이격도 수렴 완성 — 최적 진입 타이밍"
        if d20 is not None and -3.0 <= d20 <= 3.0:
            return "오늘 진입", "즉시 진입", f"20일선 {d20:+.1f}% — 최적 진입 구간"
        return "오늘 진입", "조건부 진입", "점수·추세·진입가 조건 충족"

    # ── 오늘 진입 Case 4: 이격도 수렴 + 모멘텀 전환
    if ma_conv and mom5 is not None and mom5 >= 0 and score >= 55:
        return "오늘 진입", "수렴 진입", "이격도 수렴 중 모멘텀 반등"

    # ── 대기 관찰: 눌리는 중 or 위에 있어서 눌림 기다리는 중
    falling = mom5 is not None and mom5 < 0
    above_ma = d20 is not None and d20 > 5.0
    approaching = d20 is not None and -10.0 <= d20 <= -2.0

    if approaching and falling and score >= 50:
        if horizon == "short":
            reason = f"단기 하락 중 ({mom5:+.1f}%), 1~2일 내 지지 확인 예정"
            return "대기 관찰", "1~2일 후 진입", reason
        elif horizon == "swing":
            reason = f"20일선 {d20:+.1f}%, 3~5일 후 반등 기대"
            return "대기 관찰", "3~5일 후 진입", reason
        else:
            reason = f"20일선 {d20:+.1f}%, 중기 지지선 테스트 — 다음 주 진입"
            return "대기 관찰", "다음 주 진입", reason

    if above_ma and score >= 50:
        if atr_pct and d20:
            pullback_days = max(3, int(d20 / max(atr_pct * 0.5, 0.1)))  # ATR로 눌림 소요 기간 추정
            if pullback_days <= 3:
                return "대기 관찰", "1~2일 후 진입", f"20일선 {d20:+.1f}% — ATR 기준 단기 눌림 가능"
            elif pullback_days <= 7:
                return "대기 관찰", "3~5일 후 진입", f"20일선 {d20:+.1f}% — ATR 기준 {pullback_days}일 눌림 예상"
        return "대기 관찰", "눌림 대기", f"20일선 {d20:+.1f}% 위 — 가격 조정 후 진입"

    if score >= 55 and not entry_zone:
        return "대기 관찰", "진입 조건 대기", "점수 충족, 진입 구간 도달 대기"

    return "기다림", "관망", "점수·추세 조건 미충족"


def _price_band(score: float, current: float, mode: str, horizon: str, ind: dict | None = None,
                 atr_mult_override: dict[str, tuple[float, float]] | None = None,
                 market: str = "kr",
                 ) -> tuple[float, float, float, float | None, str, float, int, bool]:
    band = _HORIZON_BANDS[horizon]
    rf = _MODE_RISK[mode]; rwf = _MODE_REWARD[mode]
    entry = current

    # ATR 기반 손절가/목표가 — horizon별 차등 배수 (달성 가능성 최적화)
    # short: RR=2.3, swing: RR=3.0, mid: RR=2.75
    # atr_mult_override: scripts/backtest_price_band_design.py가 대안 배수를 검증할 때 씀
    _ATR_MULT = atr_mult_override or {"short": (1.2, 2.8), "swing": (1.5, 4.5), "mid": (2.0, 5.5)}
    _stop_mult, _target_mult = _ATR_MULT.get(horizon, (1.5, 4.5))
    atr14 = ind.get("atr14") if ind else None
    if atr14 and atr14 > 0 and current > 0:
        atr_stop = round(entry - atr14 * _stop_mult)
        atr_target = round(entry + atr14 * _target_mult)
        # ATR 손절이 합리적 범위(-1.5% ~ -15%) 내에 있으면 ATR 우선
        atr_pct = (entry - atr_stop) / entry * 100
        if 1.5 <= atr_pct <= 15.0:
            stop = atr_stop
            target = atr_target
        else:
            stop = round(entry * (1.0 - (1.0 - band["stop"]) * rf))
            target = round(entry * (1.0 + (band["target"] - 1.0) * rwf))
    else:
        stop = round(entry * (1.0 - (1.0 - band["stop"]) * rf))
        target = round(entry * (1.0 + (band["target"] - 1.0) * rwf))
    # 승률: strategy_win_rates.json 에서 로드 (가상운용 누적 시 자동 보정)
    _rates_path = ROOT / "reports" / "strategy_win_rates.json"
    try:
        _rates_doc = json.loads(_rates_path.read_text(encoding="utf-8")) if _rates_path.exists() else {}
    except Exception:
        _rates_doc = {}
    # `winRates` contains the observed rate for sufficiently sampled strategies
    # and only uses a default during cold start. The API blocks those unverified
    # cold-start rows from becoming executable trades.
    _market_rates = (_rates_doc.get("byMarket") or {}).get(str(market or "kr").lower()) or {}
    _defaults  = _rates_doc.get("defaultRates", {})
    _sample_counts = _market_rates.get("sampleCounts", {})
    _rate_key  = f"{mode}_{horizon}"
    _min_samples = int(_rates_doc.get("minSamplesForUpdate") or 20)
    wr_samples = int(_sample_counts.get(_rate_key) or 0)

    # 실측 승률은 observedWinRates에서만 읽는다. `winRates`는 표본이 모자라면
    # 하드코딩 기본값으로 채워져 나오므로 측정값과 구분이 안 된다.
    #
    # 그리고 `x or default`를 쓰면 **실측 0.0%가 falsy라서 기본값으로 바뀐다** —
    # 즉 "한 번도 못 이긴 전략"이 화면에 52.5%로 뜬다(KR conservative_mid 실측).
    # 반드시 None 검사로 분기해야 한다.
    _observed = _market_rates.get("observedWinRates", {}).get(_rate_key)
    wr_measured = _observed is not None and wr_samples >= _min_samples
    if wr_measured:
        base = float(_observed)
    else:
        base = float(_defaults.get(f"{horizon}_base") or 0.505)
    scale = float(_defaults.get(f"{horizon}_scale") or 0.14)
    prob  = max(0.01, min(0.99, base + (score - 50.0) / 50.0 * scale))

    # ── 국면 조건부 EV ────────────────────────────────────────────────
    # 2026-07-29 실측: 예측 목표도달률 24.9% vs 실제 13.6%. 밴드를 바꿔도
    # 괴리가 **커지기만** 했다(손절 1.5σ에서 이론 33.3% vs 실제 2.9%).
    # 원인은 밴드 기하학이 아니라 **국면 드리프트**다 — 하락장에서는 목표를
    # 어디 두든 안 닿는다.
    #
    # 15년 워크포워드(82,251건)가 국면별 승률을 이미 갖고 있다:
    #     BULL 41.8% · SIDE 41.8% · BEAR 31.3%   (풀링 40.8%)
    #
    # ⚠️ 이 보정은 **EV에만** 건다. `prob`(화면에 뜨는 확률)은 실측값
    #    그대로 둔다 — 처음엔 prob를 곱했다가 기존 정직성 테스트 4개가
    #    잡아냈다("표시 확률은 실측과 정확히 같아야 한다"). 화면 숫자를
    #    보정하면 "실측 기반 38.0%"라는 라벨이 거짓이 된다.
    # ⚠️ **2026-07-30 정정: 이전 값(BEAR 0.313)은 거꾸로였다.** 15년 전략 재현
    # (앱과 같은 ATR 밴드·선착순 청산·왕복비용)으로 호라이즌별 승률을 다시 냈고,
    # 라이브 clean window(72건)도 같은 순서를 말한다(두 독립 출처 일치).
    # 기계적으로도 납득된다 — 손절이 ATR 1.2~2.0배로 좁아 **추세 없는 구간에서
    # 잡음에 털린다.** 이전 값의 출처였던 앙상블 표는 **라벨이 섞인 원장** 위에서
    # 계산된 것이었다(2026-07-30에 통일).
    #
    # ⚠️ **표는 시장별로 다르고 순서가 정반대다.** 그래서 승률표를 여기 두지 않고
    # `regime_source`가 시장별 모듈(`regime_kr.WIN_RATES` / `regime_us.WIN_RATES`)에서
    # 꺼내오게 한다 — **값을 주석이나 다른 파일에 복제하지 말 것.** 복제해 둔 표가
    # 판정과 어긋나는 사고를 이 레포는 이미 두 번 겪었다.
    # `_price_band`는 미장 생성기도 import해 쓰는 함수인데, 2026-07-30까지 이
    # 블록이 표를 **국장 것으로 고정**해 두고 KOSPI 국면을 읽고 있었다 —
    # 즉 미장 EV가 국장 국면·국장 승률표로 보정됐다. 미장에서 가장 나쁜 국면은
    # BULL인데 국장 표는 BULL에 두 번째로 높은 승률을 매긴다. 정확히 거꾸로다.
    #
    # 배수는 **1.0을 넘지 않는다** — 표가 현재 상장 종목만으로 만들어져
    # 생존편향이 있으므로, 불리한 국면만 깎고 유리한 쪽으로는 올리지 않는다.
    _ev_prob = prob
    _regime_applied = None
    try:
        import regime_source as _rs
        _rg = str(_rs.latest(str(ROOT), market)[0] or "").upper()
        _mult = _rs.ev_multiplier(market, _rg, horizon)
        if _mult != 1.0:
            # 하한을 두지 않는다 — 실측 0%는 0%로 남아야 한다.
            _ev_prob = min(0.99, max(0.0, prob * _mult))
        _regime_applied = _rg
    except Exception:
        pass

    ev = None
    rr = None
    min_rr = _HORIZON_BANDS[horizon].get("min_rr", 1.5)
    if entry > 0 and stop > 0 and target > entry:
        rew      = (target - entry) / entry * 100
        risk_pct = abs((entry - stop) / entry * 100)
        if risk_pct > 0:
            rr = round(rew / risk_pct, 2)
            ev = round(_ev_prob * rew - (1 - _ev_prob) * risk_pct - TRADE_COST_PCT, 2)
            # 최소 RR 미달이면 EV 신뢰도 표시
            if rr < min_rr:
                ev = round(ev * 0.7, 2)   # 패널티 적용

    # 타이밍 판단
    if ind is not None:
        decision, timing_label, timing_reason = _decide_timing(score, ind, mode, horizon, ev)
    else:
        decision = "오늘 진입" if score >= 60 else ("대기 관찰" if score >= 50 else "기다림")
        timing_label, timing_reason = "", ""
    return entry, stop, target, ev, decision, prob, wr_samples, wr_measured


def _primary_profile(ind: dict[str, Any]) -> tuple[str, str, str]:
    """Assign one operational profile to a candidate before it is ranked.

    The previous pipeline re-ranked the same universe nine times, allowing a
    symbol to appear as conservative, balanced, and aggressive simultaneously.
    This classifier makes the strategy label describe the candidate's strongest
    actual setup. The later score and quality filters still decide whether it
    is publishable.
    """
    rsi = _num(ind.get("rsi14"))
    d20 = _num(ind.get("distanceToMa20"))
    d60 = _num(ind.get("distanceToMa60"))
    mom5 = _num(ind.get("recentMomentum5"))
    volume = _num(ind.get("volumeRatio20"))
    mdd = _num(ind.get("mdd20"))
    distance_52w = _num(ind.get("distanceTo52wHigh"))

    candidates: list[tuple[float, str, str, str]] = []
    for mode in MODES:
        for horizon in HORIZONS:
            score = _final_score(ind, mode, horizon)
            reasons: list[str] = []

            if mode == "conservative":
                if rsi is not None and 40 <= rsi <= 65:
                    score += 6.0
                    reasons.append("stable RSI")
                else:
                    score -= 6.0
                if d20 is not None and -4 <= d20 <= 3:
                    score += 5.0
                    reasons.append("near MA20")
                if (volume is not None and volume >= 1.5) or (mom5 is not None and mom5 > 5.0):
                    score -= 14.0
            elif mode == "aggressive":
                if volume is not None and volume >= 1.2:
                    score += 14.0
                    reasons.append("volume expansion")
                else:
                    score -= 10.0
                if mom5 is not None and mom5 > 2.0:
                    score += 10.0
                    reasons.append("short momentum")
                if distance_52w is not None and distance_52w >= -3.0:
                    score += 3.0
                    reasons.append("near breakout")
            else:
                if d20 is not None and -12 <= d20 <= 6:
                    score += 3.0
                    reasons.append("balanced entry zone")

            if horizon == "short":
                if d20 is not None and abs(d20) <= 5 and mom5 is not None and mom5 >= 0:
                    score += 12.0
                    reasons.append("short entry timing")
                else:
                    score -= 8.0
            elif horizon == "swing":
                if d20 is not None and -15 <= d20 <= -2 and (d60 is None or d60 >= -10):
                    score += 12.0
                    reasons.append("swing pullback")
                else:
                    score -= 6.0
            else:
                if (d60 is None or d60 >= -5) and (mdd is None or mdd >= -15) and (mom5 is None or abs(mom5) <= 3):
                    score += 10.0
                    reasons.append("mid-term trend")
                else:
                    score -= 10.0

            candidates.append((score, mode, horizon, ", ".join(reasons) or "best profile score"))

    score, mode, horizon, reason = max(
        candidates,
        key=lambda item: (item[0], item[1] == "balanced", item[2] == "swing"),
    )
    return mode, horizon, reason


def _fmt_krw(v: float) -> str:
    return f"{int(v):,}원"


def _ma_convergence(ind: dict) -> bool:
    """5/20/60일선 이격도 수렴 여부"""
    d20 = ind.get("distanceToMa20"); d60 = ind.get("distanceToMa60")
    ma5 = ind.get("ma5"); ma20 = ind.get("ma20")
    if d20 is None or d60 is None:
        return False
    d5 = (ma5 - ma20) / ma20 * 100 if ma5 and ma20 and ma20 > 0 else None
    within = abs(d20) <= 4.0 and abs(d60) <= 6.0
    if d5 is not None:
        within = within and abs(d5) <= 3.0
    vals = [v for v in [d5, d20, d60] if v is not None]
    spread = max(vals) - min(vals) if len(vals) >= 2 else 999
    return within and spread <= 5.0


def _strategy_tags(ind: dict) -> str:
    tags = []
    rsi = ind.get("rsi14"); d20 = ind.get("distanceToMa20")
    vr = ind.get("volumeRatio20"); mom5 = ind.get("recentMomentum5")
    mom20 = ind.get("recentMomentum20"); mdd = ind.get("mdd20"); d60 = ind.get("distanceToMa60")
    bb_b = ind.get("bbPercentB"); cup = ind.get("consecutiveUpDays"); gap = ind.get("gapUpPct")
    d52 = ind.get("distanceTo52wHigh")
    # 이격도 수렴 (우선 체크)
    if _ma_convergence(ind) and (not rsi or rsi < 75):
        tags.append("이격도 수렴")
    if d20 and -8 <= d20 <= 3 and (not rsi or rsi < 80): tags.append("눌림목 매수")
    if vr and vr >= 1.5: tags.append("거래대금 증가")
    if (mom5 and mom5 > 3) or (mom20 and mom20 > 8): tags.append("모멘텀 강세")
    if mdd and mdd > -12 and (not d60 or d60 > -8): tags.append("안정형")
    if (rsi and rsi >= 80) or (bb_b and bb_b > 1) or (gap and gap >= 15) or (cup and cup >= 5 and vr and vr < 0.7):
        tags.append("주의")
    return " | ".join(tags) if tags else "판단 대기"


def _load_sector_map() -> dict[str, str]:
    """섹터 맵 로드: {symbol: sector}"""
    sector: dict[str, str] = {}
    for path in [ROOT / "data" / "sector_map_kr.csv"]:
        for row in _read_csv(path):
            sym = str(row.get("symbol", "")).strip()
            s   = str(row.get("sector", "")).strip()
            if sym and s and s != "Unknown":
                sector[sym] = s
                sector[sym.lstrip("0")] = s
    return sector


def _sector_concentration(symbols: list[str], sector_map: dict[str, str]) -> dict[str, Any]:
    """추천 종목의 섹터 집중도 계산. 50% 이상이면 경고."""
    from collections import Counter
    sectors = [sector_map.get(s, sector_map.get(s.lstrip("0"), "Unknown")) for s in symbols]
    total = len(symbols)
    if total == 0:
        return {"warning": False, "topSector": "", "topPct": 0}
    cnt = Counter(sectors)
    top_sector, top_n = cnt.most_common(1)[0]
    top_pct = round(top_n / total * 100, 1)
    return {
        "warning": top_pct >= 50,
        "topSector": top_sector,
        "topPct": top_pct,
        "distribution": dict(cnt),
        "diversificationScore": round(100 - top_pct, 1),
    }


def _load_dart_financial_data() -> dict[str, dict[str, Any]]:
    """DART 재무 데이터 로드 (PEG, ROE, 부채비율, 영업이익률)"""
    dart: dict[str, dict[str, Any]] = {}
    path = ROOT / "reports" / "dart_financial_data_kr.csv"
    for row in _read_csv(path):
        sym  = str(row.get("symbol", "")).strip()
        year = str(row.get("year", "")).strip()
        if not sym:
            continue
        # 가장 최신 연도 우선
        existing = dart.get(sym)
        if existing is None or year > str(existing.get("year", "")):
            dart[sym] = {
                "roe":              _num(row.get("roe")),
                "debt_ratio":       _num(row.get("debt_ratio")),
                "operating_margin": _num(row.get("operating_margin")),
                "net_margin":       _num(row.get("net_margin")),
                "revenue_growth":   _num(row.get("revenue_growth")),
                "eps_growth":       _num(row.get("eps_growth")),
                "per":              _num(row.get("per")),
                "pbr":              _num(row.get("pbr")),
                "peg":              _num(row.get("peg")),
                "quality_score":    _num(row.get("quality_score")),
                "value_score":      _num(row.get("value_score")),
                "growth_score":     _num(row.get("growth_score")),
                "year": year,
            }
            dart[sym.lstrip("0")] = dart[sym]
    return dart


def _peg_tag(dart_row: dict | None) -> tuple[bool, str]:
    """
    PEG 기반 저평가 성장주 판단.
    PEG = PER / EPS성장률
    PEG < 1.0 → 저평가 성장주 (성장 대비 싸다)
    PEG 1.0~1.5 → 적정
    PEG > 2.0 → 고평가
    """
    if not dart_row:
        return False, ""
    peg = dart_row.get("peg")
    roe = dart_row.get("roe")
    eps_g = dart_row.get("eps_growth")
    op_m = dart_row.get("operating_margin")
    debt = dart_row.get("debt_ratio")

    reasons = []

    # PEG 기반 (데이터 있을 때)
    if peg is not None and peg > 0:
        if peg < 1.0:
            reasons.append(f"PEG {peg:.2f} (저평가)")
        elif peg > 2.0:
            return False, f"PEG {peg:.2f} 고평가"

    # ROE 기반
    if roe and roe >= 15:
        reasons.append(f"ROE {roe:.1f}%")

    # 영업이익률
    if op_m and op_m >= 15:
        reasons.append(f"영업이익률 {op_m:.1f}%")

    # 성장성
    if eps_g and eps_g >= 15:
        reasons.append(f"EPS성장 {eps_g:.1f}%")

    # 재무 안정성 (부채비율)
    if debt and debt > 200:
        return False, f"부채비율 {debt:.0f}% 과다"

    is_undervalued = len(reasons) >= 2
    return is_undervalued, " · ".join(reasons) if reasons else ""


def _load_market_regime() -> dict[str, Any]:
    """KR 마켓 레짐 — 판정은 `regime_kr`에 **위임**한다.

    ⚠️ 2026-07-30까지 이 함수는 판정식(MA20 이격 + 5일 모멘텀)을 **자기 안에
    복제**해 두고 있었다. 그래서 `regime_kr`을 검증된 정의(trend60+거래량)로
    고쳤을 때 정작 추천을 만드는 이 경로는 옛 정의로 남았다. 15년 KOSPI로
    두 정의를 맞춰보니 **일치가 46.2%**(3,621일 중 1,949일 불일치)였고,
    검증정의가 SIDE(최악, 승률 0.368~0.386)로 본 653일을 옛 정의는
    BULL(0.433~0.438)로 불러 **EV를 1.13~1.19배 부풀렸다** — 하필 가장
    나쁜 국면에서 낙관 쪽으로 틀리는 방향이었다.

    **판정식을 다시 여기 적지 말 것.** 값이 필요하면 `regime_kr`을 고친다.
    """
    import regime_kr as _rk

    path = ROOT / "data" / "market" / "ohlcv" / "kr_KOSPI_daily.csv"
    rows = _read_csv(path)
    source = "kr_KOSPI_daily.csv"
    if not rows:
        path = ROOT / "data" / "market" / "benchmark_daily.csv"
        rows = [r for r in _read_csv(path) if str(r.get("benchmark", "")).upper() == "KOSPI"]
        source = "benchmark_daily.csv"
    rows.sort(key=lambda r: str(r.get("date") or r.get("Date") or ""))
    # (date, close, volume) — 폴백 소스도 같은 판정 함수를 거치게 한다.
    series = []
    for r in rows:
        c = _num(r.get("close") or r.get("Close"))
        if c is None:
            continue
        series.append((str(r.get("date") or r.get("Date") or "")[:10], c,
                       _num(r.get("volume") or r.get("Volume")) or 0.0))
    if not series:
        return {"regime": "SIDE", "label": "횡보장", "scoreAdjust": 0.0,
                "description": "데이터 부족", "source": source}

    regime, label, detail = _rk.regime_from_rows(series)
    t60 = detail.get("trend60")
    vr = detail.get("volRatio")
    desc = (f"KOSPI 60일 추세 {t60:+.1f}%" if t60 is not None
            else f"KOSPI 20일선 {detail.get('distToMa20', 0):+.1f}%")
    if vr is not None:
        desc += f", 거래량비 {vr:.2f}"
    return {
        "regime": regime, "label": label,
        "scoreAdjust": _rk.SCORE_ADJUST.get(regime, 0.0),
        "description": desc,
        "kospiLatest": round(series[-1][1], 0),
        "distToMa20": detail.get("distToMa20"),
        "trend60": t60, "volRatio": vr,
        "definition": detail.get("definition"),
        "asOf": detail.get("asOf") or series[-1][0],
        "source": source,
    }


# ── KIS 현재가 로드

def _load_kis_prices() -> dict[str, float]:
    prices: dict[str, float] = {}
    for p in [
        REPORTS / "kis_current_price_kr.csv",
        DATA_STOCKAPP / "kis_current_price_kr.csv",
        REPORTS / "intraday_realtime_snapshot_kr.csv",
    ]:
        for row in _read_csv(p):
            sym = str(row.get("symbol", "")).strip().lstrip("0") or str(row.get("symbol", "")).strip()
            # 원래 심볼도 저장
            sym_raw = str(row.get("symbol", "")).strip()
            price = _num(row.get("currentPrice") or row.get("current_price") or row.get("last_price"))
            ok = str(row.get("ok", "")).lower() in {"true", "1", "yes"}
            if price and price > 0 and ok:
                prices[sym_raw] = price
                prices[sym_raw.lstrip("0")] = price
    return prices


# ── 심볼 이름 맵 (watchlist, holdings, symbol master에서)

def _load_name_map() -> dict[str, str]:
    names: dict[str, str] = {}
    # sector_map_kr.csv 우선 — 102종목 전체 이름 포함
    for row in _read_csv(ROOT / "data" / "sector_map_kr.csv"):
        sym  = str(row.get("symbol", "")).strip()
        name = str(row.get("name", "")).strip()
        if sym and name:
            names[sym] = name
            names[sym.lstrip("0")] = name
    # watchlist/holdings으로 보완
    for path in [
        ROOT / "watchlist_kr.csv",
        ROOT / "data" / "watchlist_kr.csv",
        ROOT / "holdings_kr.csv",
        ROOT / "data" / "holdings_kr.csv",
    ]:
        for row in _read_csv(path):
            sym  = str(row.get("symbol") or row.get("종목코드") or "").strip()
            name = str(row.get("name") or row.get("종목명") or "").strip()
            if sym and name and sym not in names:
                names[sym] = name
    return names


# ══════════════════════════════════════════════
# A-1: 뉴스/공시 감성 점수 (newsRiskPenalty 실제화)
# ══════════════════════════════════════════════

# 리스크 키워드 → 감점 / 호재 키워드 → 가산
_RISK_KEYWORDS: list[tuple[str, float]] = [
    # 매우 위험
    ("유상증자", -15.0), ("증자", -10.0), ("전환사채", -12.0), ("CB발행", -12.0),
    ("신주인수권", -10.0), ("BW발행", -10.0), ("관리종목", -20.0), ("상장폐지", -25.0),
    ("감자", -20.0), ("횡령", -20.0), ("배임", -18.0), ("불성실공시", -15.0),
    ("감사의견", -12.0), ("소송", -8.0), ("영업손실", -8.0), ("적자전환", -10.0),
    ("부도", -25.0), ("워크아웃", -20.0), ("법정관리", -25.0),
    # 경미한 위험
    ("주식분산", -5.0), ("지분변동", -4.0), ("최대주주변경", -6.0),
    ("임원보수", -3.0), ("스톡옵션", -3.0),
    # 매크로/실적 리스크
    ("어닝쇼크", -12.0), ("실적쇼크", -12.0), ("실적 하회", -10.0), ("가이던스 하향", -8.0),
    ("금리인상", -6.0), ("긴축", -5.0), ("관세", -6.0), ("무역분쟁", -5.0),
    ("환율 급등", -5.0), ("원/달러 급등", -5.0), ("인플레이션", -4.0),
]
_POSITIVE_KEYWORDS: list[tuple[str, float]] = [
    # 매우 긍정
    ("수주", +8.0), ("공급계약", +8.0), ("대형계약", +10.0), ("FDA승인", +12.0),
    ("임상성공", +10.0), ("흑자전환", +8.0), ("최대실적", +10.0), ("자사주매입", +6.0),
    ("배당증가", +5.0), ("배당확대", +5.0), ("자사주소각", +8.0),
    # 경미한 긍정
    ("수출증가", +4.0), ("매출증가", +3.0), ("영업이익증가", +5.0),
    ("신제품", +3.0), ("기술이전", +4.0), ("MOU", +3.0), ("협약", +2.0),
    # 매크로/실적 호재
    ("어닝서프라이즈", +10.0), ("실적 상회", +8.0), ("가이던스 상향", +7.0),
    ("금리인하", +5.0), ("금리 동결", +3.0), ("무역합의", +5.0),
    ("IPO 수혜", +4.0), ("신규상장", +3.0), ("MSCI 편입", +6.0),
    ("코스피 편입", +5.0), ("코스닥 편입", +4.0),
]


def _load_news_sentiment() -> dict[str, float]:
    """
    공시/뉴스 CSV에서 종목별 감성 점수 계산.
    반환: {symbol: news_penalty}  — 양수 = 리스크, 음수 = 호재
    (generate_kr_recommendations에서 newsRiskPenalty에 직접 반영)
    """
    scores: dict[str, list[float]] = {}

    def _score_text(text: str) -> float:
        s = 0.0
        for kw, v in _RISK_KEYWORDS:
            if kw in text:
                s += v
        for kw, v in _POSITIVE_KEYWORDS:
            if kw in text:
                s += v
        return s

    # 공시 데이터 (종목코드 직접 연결)
    for path in [ROOT / "data" / "disclosures" / "disclosures_kr.csv",
                 REPORTS / "disclosures_kr.csv"]:
        for row in _read_csv(path):
            sym = str(row.get("symbol", "")).strip()
            title = str(row.get("title", ""))
            if not sym or not title:
                continue
            s = _score_text(title)
            if s != 0:
                scores.setdefault(sym, []).append(s)
                scores.setdefault(sym.lstrip("0"), []).append(s)

    # 뉴스 데이터 (종목코드 있는 것만)
    for path in [REPORTS / "news_summary_kr.csv", REPORTS / "news_cards_kr.csv"]:
        for row in _read_csv(path):
            sym = str(row.get("종목코드", "") or row.get("symbol", "")).strip()
            title = str(row.get("제목", "") or row.get("title", "") or row.get("3줄요약", ""))
            if not sym or not title or sym == "종목":
                continue
            s = _score_text(title)
            if s != 0:
                scores.setdefault(sym, []).append(s)

    # 종목별 평균 → 감점 변환 (양수 = 리스크 감점)
    result: dict[str, float] = {}
    for sym, vals in scores.items():
        avg = sum(vals) / len(vals)
        # 리스크: 감점 (0~20), 호재: 감점 완화 (-5~0)
        penalty = max(-5.0, min(20.0, -avg))
        result[sym] = round(penalty, 1)
    return result


# ══════════════════════════════════════════════
# A-2: 재무 데이터 연결 (저평가 성장주 태그)
# ══════════════════════════════════════════════

def _load_financial_data() -> dict[str, dict[str, Any]]:
    """
    v93_company_integrated_kr.csv + v92_company_integrated_kr.csv에서
    종목별 재무 지표 로드.
    반환: {symbol: {roe, per, pbr, value_score, growth_score, stability_score}}
    """
    fin: dict[str, dict[str, Any]] = {}
    for path in [
        REPORTS / "v93_company_integrated_kr.csv",
        REPORTS / "v92_company_integrated_kr.csv",
        REPORTS / "v92_company_clean_kr.csv",
    ]:
        for row in _read_csv(path):
            sym = str(row.get("종목코드", "") or row.get("symbol", "")).strip()
            if not sym:
                continue
            roe = _num(row.get("ROE"))
            per = _num(row.get("PER"))
            pbr = _num(row.get("PBR"))
            value_score = _num(row.get("가치점수") or row.get("value_score"))
            growth_score = _num(row.get("성장점수") or row.get("growth_score"))
            stability_score = _num(row.get("안정성점수") or row.get("stability_score"))
            total_score = _num(row.get("종합점수") or row.get("total_score"))
            # 이미 있으면 더 나은 데이터(값이 있는)로 업데이트
            existing = fin.get(sym, {})
            fin[sym] = {
                "roe": roe if roe is not None else existing.get("roe"),
                "per": per if per is not None else existing.get("per"),
                "pbr": pbr if pbr is not None else existing.get("pbr"),
                "value_score": value_score if value_score is not None else existing.get("value_score"),
                "growth_score": growth_score if growth_score is not None else existing.get("growth_score"),
                "stability_score": stability_score if stability_score is not None else existing.get("stability_score"),
                "total_score": total_score if total_score is not None else existing.get("total_score"),
            }
            fin[sym.lstrip("0")] = fin[sym]
    return fin


def _is_undervalued_growth(sym: str, fin_map: dict[str, dict]) -> tuple[bool, str]:
    """
    저평가 성장주 판단:
    - ROE > 10% (수익성)
    - 가치점수 > 55 또는 PBR < 2.0
    - 성장점수 > 55 (있을 경우)
    반환: (해당 여부, 근거)
    """
    data = fin_map.get(sym) or fin_map.get(sym.lstrip("0")) or {}
    roe = data.get("roe")
    per = data.get("per")
    pbr = data.get("pbr")
    value_score = data.get("value_score")
    growth_score = data.get("growth_score")

    if not data:
        return False, ""

    reasons = []
    score = 0

    if roe is not None and roe > 10:
        reasons.append(f"ROE {roe:.1f}%")
        score += 2
    if roe is not None and roe > 15:
        score += 1  # 추가 가산

    if value_score is not None and value_score > 55:
        reasons.append(f"가치{value_score:.0f}점")
        score += 1
    elif pbr is not None and pbr < 2.0:
        reasons.append(f"PBR {pbr:.1f}")
        score += 1

    if growth_score is not None and growth_score > 55:
        reasons.append(f"성장{growth_score:.0f}점")
        score += 1

    if per is not None and per < 15:
        reasons.append(f"PER {per:.1f}")
        score += 1

    return score >= 2, " · ".join(reasons) if reasons else ""


# ══════════════════════════════════════════════
# A-3: 기관/외국인 순매수 신호
# ══════════════════════════════════════════════

# predictions.csv는 GitHub Actions 파이프라인이 아니라 별도 로컬 Streamlit 앱(app.py)이
# 채워주는 파일이라, 자동화가 안 돌면 기관/외국인 순매수 신호가 조용히 옛 데이터로 멈춘다.
# 신호가 며칠 전 포지셔닝인데 "오늘" 보정으로 쓰이면 거꾸로 신뢰를 깎으므로, 정해진 기간보다
# 오래된 행은 아예 무시한다(가산점/감점 없음 — neutral 취급).
_SUPPLY_DATA_MAX_AGE_DAYS = 5


def _load_supply_data_from_kr_supply_flow() -> dict[str, dict[str, Any]]:
    """data/kr_supply_flow.csv (scripts/refresh_kr_supply_flow.py가 KIS API로 직접 채움) —
    predictions.csv보다 우선하는 깨끗한 소스. 없거나 비었으면 빈 dict 반환."""
    path = ROOT / "data" / "kr_supply_flow.csv"
    if not path.exists():
        return {}
    cutoff = (datetime.now() - timedelta(days=_SUPPLY_DATA_MAX_AGE_DAYS)).date().isoformat()
    supply: dict[str, dict[str, Any]] = {}
    stale_count = 0
    for row in _read_csv(path):
        sym = str(row.get("symbol", "")).strip()
        as_of = str(row.get("asOf", ""))[:10]
        if not sym:
            continue
        if as_of and as_of < cutoff:
            stale_count += 1
            continue
        score = _num(row.get("signalScore")) or 0.0
        inst5d = _num(row.get("institution5d"))
        foreign5d = _num(row.get("foreign5d"))
        signal = (
            "STRONG_BUY" if (inst5d or 0) > 0 and (foreign5d or 0) > 0 else
            "SELL_PRESSURE" if (inst5d or 0) < 0 and (foreign5d or 0) < 0 else
            "INST_BUY" if (inst5d or 0) > 0 else
            "FOREIGN_BUY" if (foreign5d or 0) > 0 else "NEUTRAL"
        )
        supply[sym] = {
            "inst5d": inst5d, "foreign5d": foreign5d,
            "inst20d": _num(row.get("institution20d")), "foreign20d": _num(row.get("foreign20d")),
            "signal": signal, "signal_score": round(score, 1),
        }
        supply[sym.lstrip("0")] = supply[sym]
    if stale_count:
        print(f"  kr_supply_flow.csv: {stale_count}건이 {_SUPPLY_DATA_MAX_AGE_DAYS}일 이상 오래되어 제외됨")
    return supply


def _load_supply_data() -> dict[str, dict[str, Any]]:
    """
    종목별 최신 기관/외국인 순매수 로드. data/kr_supply_flow.csv(KIS 직접 조회)를
    우선하고, 없으면 predictions.csv(레거시 로컬 앱이 채우던 파일)로 폴백한다.
    반환: {symbol: {inst5d, foreign5d, inst20d, foreign20d, signal}}
    """
    fresh = _load_supply_data_from_kr_supply_flow()
    if fresh:
        return fresh

    supply: dict[str, dict[str, Any]] = {}

    # predictions.csv — 종목별 가장 최신 행만 사용
    pred_path = ROOT / "predictions.csv"
    if not pred_path.exists():
        return supply

    latest_by_sym: dict[str, dict] = {}
    for row in _read_csv(pred_path):
        mkt = str(row.get("market", "")).lower()
        if "한국" not in mkt and mkt != "kr":
            continue
        sym = str(row.get("ticker") or row.get("symbol") or "").strip()
        if not sym:
            continue
        created = str(row.get("created_at", ""))
        existing = latest_by_sym.get(sym)
        if existing is None or created > str(existing.get("created_at", "")):
            latest_by_sym[sym] = row

    cutoff = (datetime.now() - timedelta(days=_SUPPLY_DATA_MAX_AGE_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    stale_count = 0
    for sym, row in list(latest_by_sym.items()):
        created = str(row.get("created_at", ""))
        if created and created < cutoff:
            stale_count += 1
            del latest_by_sym[sym]
    if stale_count:
        print(f"  수급 데이터 {stale_count}건이 {_SUPPLY_DATA_MAX_AGE_DAYS}일 이상 오래되어 제외됨 (predictions.csv 갱신 필요)")

    for sym, row in latest_by_sym.items():
        inst5d = _num(row.get("kis_institution_5d"))
        foreign5d = _num(row.get("kis_foreign_5d"))
        inst20d = _num(row.get("kis_institution_20d"))
        foreign20d = _num(row.get("kis_foreign_20d"))

        # 순매수 신호 판단
        signal = "NEUTRAL"
        signal_score = 0.0
        if inst5d is not None and inst5d > 0:
            signal_score += 1.0
        if inst20d is not None and inst20d > 0:
            signal_score += 1.0
        if foreign5d is not None and foreign5d > 0:
            signal_score += 1.0
        if foreign20d is not None and foreign20d > 0:
            signal_score += 0.5
        # 기관+외국인 동시 순매수
        if inst5d and inst5d > 0 and foreign5d and foreign5d > 0:
            signal = "STRONG_BUY"
            signal_score += 2.0
        elif inst5d and inst5d > 0:
            signal = "INST_BUY"
        elif foreign5d and foreign5d > 0:
            signal = "FOREIGN_BUY"
        elif inst5d and inst5d < 0 and foreign5d and foreign5d < 0:
            signal = "SELL_PRESSURE"
            signal_score -= 2.0

        supply[sym] = {
            "inst5d": inst5d, "foreign5d": foreign5d,
            "inst20d": inst20d, "foreign20d": foreign20d,
            "signal": signal, "signal_score": round(signal_score, 1),
        }
        supply[sym.lstrip("0")] = supply[sym]

    return supply


def _supply_score_adjust(sym: str, supply_map: dict) -> tuple[float, str]:
    """수급 신호 → 점수 가산/감점, 태그 반환"""
    data = supply_map.get(sym) or supply_map.get(sym.lstrip("0")) or {}
    if not data:
        return 0.0, ""
    signal = data.get("signal", "NEUTRAL")
    score = data.get("signal_score", 0.0)
    adjust = min(8.0, max(-8.0, score * 2.0))
    label = {
        "STRONG_BUY": "기관+외국인 동반매수",
        "INST_BUY": "기관 순매수",
        "FOREIGN_BUY": "외국인 순매수",
        "SELL_PRESSURE": "기관+외국인 순매도",
        "NEUTRAL": "",
    }.get(signal, "")
    return adjust, label


# ── 메인 생성 로직

def _load_ohlcv_all() -> dict[str, list[dict]]:
    """모든 KR OHLCV 파일 로드 → {symbol: rows}"""
    result: dict[str, list[dict]] = {}
    for path in kr_close_files(OHLCV_DIR):
        m = re.match(r"kr_(\w+)_daily\.csv", path.name)
        if not m:
            continue
        sym = m.group(1)
        rows = _read_csv(path)
        rows.sort(key=lambda r: str(r.get("date") or r.get("Date") or ""))
        if len(rows) >= MIN_OHLCV_ROWS:
            result[sym] = rows
    return print(f"  OHLCV 로드: {len(result)}종목") or result  # type: ignore[func-returns-value]


_INDEX_SYMBOLS = {"KOSPI", "KOSDAQ", "KRX", "KRX100", "KOSPI200", "KOSDAQ150"}
# 우선주("삼성전자우", "현대차2우B")·SPAC("OO스팩")는 종목코드만으로 구분이 안 되어
# 종목명 접미사로 방어적으로 걸러낸다 (1차 방어선).
_PREFERRED_SHARE_NAME_RE = re.compile(r"\d?우[A-Z]?$")
# 2차 방어선: scripts/refresh_kr_listing_status.py가 FinanceDataReader StockListing('KRX')의
# Dept 컬럼(관리종목/SPAC/투자주의환기종목 분류, 시장 전체 단일 호출)으로 채우는 실제 거래소
# 분류 — 이름 패턴으로 못 잡는 경우(우선주가 아닌데 관리종목 지정된 경우 등)를 잡아낸다.
_EXCLUDED_SYMBOLS_CSV = ROOT / "data" / "kr_excluded_symbols.csv"


def _is_preferred_or_spac_name(name: str) -> bool:
    name = (name or "").strip()
    if not name:
        return False
    if "스팩" in name:
        return True
    return bool(_PREFERRED_SHARE_NAME_RE.search(name))


def _load_excluded_symbols() -> set[str]:
    if not _EXCLUDED_SYMBOLS_CSV.exists():
        return set()
    return {str(row.get("symbol", "")).strip() for row in _read_csv(_EXCLUDED_SYMBOLS_CSV) if row.get("symbol")}


def _load_ohlcv_all_quiet() -> dict[str, list[dict]]:
    name_map = _load_name_map()
    excluded = _load_excluded_symbols()
    private_basis = os.environ.get("MONE_PRIVATE_KR_SESSION")
    result: dict[str, list[dict]] = {}
    for path in kr_close_files(OHLCV_DIR):
        m = re.match(r"kr_(\w+)_daily\.csv", path.name)
        if not m:
            continue
        sym = m.group(1)
        # 지수/벤치마크 파일 제외 (KOSPI, KOSDAQ 등 숫자가 아닌 심볼)
        if not sym.isdigit() or len(sym) != 6 or sym in _INDEX_SYMBOLS:
            continue
        if _is_preferred_or_spac_name(name_map.get(sym, "")) or sym in excluded:
            continue
        rows = _read_csv(path)
        rows.sort(key=lambda r: str(r.get("date") or r.get("Date") or ""))
        if len(rows) >= MIN_OHLCV_ROWS:
            if private_basis and (rows[-1].get("date") != private_basis or rows[-1].get("source") != KIS_CLOSE_SOURCE):
                continue
            result[sym] = rows
    return result


def _configured_scan_coverage(ohlcv_all: dict[str, list[dict]]) -> dict[str, Any]:
    """Expose whether the advertised candidate universe was actually scanned.

    Recommendation generation must never silently present a partial OHLCV cache
    as a whole-market scan. This metric is operational evidence only; it does
    not relax any trading filter or fabricate a recommendation.
    """
    # The root file is the weekly job's canonical, current universe.  The
    # data/ copy is a legacy snapshot and can be much older/larger, so use it
    # only as a fallback rather than making a healthy scan look incomplete.
    configured_rows = _read_csv(ROOT / "candidate_universe_kr.csv")
    if not configured_rows:
        configured_rows = _read_csv(ROOT / "data" / "candidate_universe_kr.csv")

    configured: set[str] = set()
    for row in configured_rows:
        symbol = re.sub(r"\D", "", str(row.get("symbol") or row.get("ticker") or row.get("code") or "")).zfill(6)
        if symbol.isdigit() and len(symbol) == 6:
            configured.add(symbol)
    covered = configured.intersection(ohlcv_all)
    missing = configured - covered
    total = len(configured)
    ratio = len(covered) / total if total else 0.0
    return {
        "configuredUniverseSymbols": total,
        "ohlcvEligibleSymbols": len(covered),
        "coverageRatio": round(ratio, 4),
        "status": "OK" if ratio >= 0.9 else "PARTIAL_COVERAGE" if covered else "NO_COVERAGE",
        "missingSymbols": len(missing),
        "minimumHistoryRows": MIN_OHLCV_ROWS,
    }


def generate_recommendations() -> dict[str, Any]:
    now = datetime.now(timezone.utc).isoformat()
    print(f"[{now}] KR 추천 파일 생성 시작")

    ohlcv_all = _load_ohlcv_all_quiet()
    kis_prices = {} if os.environ.get("MONE_PRIVATE_KR_SESSION") else _load_kis_prices()
    name_map = _load_name_map()
    regime = _load_market_regime()
    news_sentiment = _load_news_sentiment()
    fin_data = _load_financial_data()        # v93 company 기반
    dart_data = _load_dart_financial_data()  # DART API 기반 (더 정확)
    supply_data = _load_supply_data()
    sector_map = _load_sector_map()

    print(f"  OHLCV: {len(ohlcv_all)}종목, KIS 현재가: {len(kis_prices)}종목")
    print(f"  뉴스감성: {len(news_sentiment)}종목, 재무(v93): {len(fin_data)//2}종목, DART: {len(dart_data)//2}종목")
    print(f"  수급: {len(supply_data)//2}종목, 섹터맵: {len(sector_map)//2}종목")
    print(f"  마켓 레짐: {regime['label']} ({regime['description']})")

    regime_adjust = regime.get("scoreAdjust", 0.0)
    regime_label = regime.get("label", "횡보장")
    regime_type = regime.get("regime", "SIDE")

    # 최소 점수 기준 — 7중 필터가 품질 보장하므로 레짐 기준 완화
    # BEAR: 횡단면 RS 딥검증(project_cross_sectional_rs_dispersion)에서 약세장은
    # 롱/인버스/횡단면/회복 전 프레임에서 초과수익 없음이 확인됨 → 공격형 전면차단 외에
    # 보수/균형형도 사실상 "예외적으로 뛰어난 셋업만" 통과하도록 바를 크게 높인다.
    min_score_by_regime = {"BULL": 50.0, "SIDE": 55.0, "BEAR": 72.0}
    min_score_global = min_score_by_regime.get(regime_type, 65.0)

    # 전체 종목 스코어 계산
    all_scored: list[dict] = []
    for sym, rows in ohlcv_all.items():
        ind = indicators(rows)
        latest = ind.get("latest")
        if not latest or latest <= 0:
            continue
        current = kis_prices.get(sym) or kis_prices.get(sym.lstrip("0")) or latest
        ind["latest"] = current
        ma20 = ind.get("ma20")
        if ma20:
            ind["distanceToMa20"] = (current - ma20) / ma20 * 100
        # ROE 주입 (qualityScore 계산에 사용)
        fin = fin_data.get(sym) or fin_data.get(sym.lstrip("0")) or {}
        if fin.get("roe") is not None:
            ind["roe"] = fin["roe"]
        score_bal = _final_score(ind, "balanced", "swing")
        all_scored.append({
            "symbol": sym,
            "name": name_map.get(sym, sym),
            "as_of_date": max((str(row.get("date") or row.get("Date") or "")[:10] for row in rows), default=""),
            "current": current,
            "ind": ind,
            "score_base": score_bal,
            "price_source": "kis" if kis_prices.get(sym) or kis_prices.get(sym.lstrip("0")) else "ohlcv",
        })

    all_scored.sort(key=lambda x: x["score_base"], reverse=True)

    # 섹터 선행 점수용: 섹터 평균 모멘텀 - 종목 모멘텀 (양수가 크면 "섹터는 강한데 이 종목은 후발")
    _sector_mom: dict[str, list[float]] = {}
    for c in all_scored:
        sec = sector_map.get(c["symbol"]) or sector_map.get(c["symbol"].lstrip("0")) or "Unknown"
        mom20 = c["ind"].get("recentMomentum20")
        if mom20 is not None:
            _sector_mom.setdefault(sec, []).append(mom20)
    _sector_avg_mom = {sec: sum(vals) / len(vals) for sec, vals in _sector_mom.items() if len(vals) >= 3}
    for c in all_scored:
        sec = sector_map.get(c["symbol"]) or sector_map.get(c["symbol"].lstrip("0")) or "Unknown"
        own_mom = c["ind"].get("recentMomentum20")
        sector_avg = _sector_avg_mom.get(sec)
        c["ind"]["sectorLeadGap"] = round(sector_avg - own_mom, 2) if sector_avg is not None and own_mom is not None else None

    results: dict[str, int] = {}
    filter_stages: dict[str, dict[str, int]] = {}
    ev_filtered = 0
    regime_filtered = 0
    REPORTS.mkdir(parents=True, exist_ok=True)

    for mode in MODES:
        # 약세장에서는 공격형 비활성화
        if regime_type == "BEAR" and mode == "aggressive":
            # 빈 파일만 생성
            for horizon in HORIZONS:
                out_path = REPORTS / f"mone_v36_final_recommendations_kr_{mode}_{horizon}.csv"
                _write_csv(out_path, [], force=True)
                tv_path = REPORTS / f"mone_v36_final_trade_validation_kr_{mode}_{horizon}.csv"
                _write_csv(tv_path, [], force=True)
                results[f"{mode}_{horizon}"] = 0
                filter_stages[f"{mode}_{horizon}"] = {"MARKET_MODE_DISABLED": len(all_scored)}
            print(f"  [{mode:12s}] 약세장으로 비활성화")
            continue

        for horizon in HORIZONS:
            stages = Counter()
            rows_out: list[dict] = []
            scored_combo: list[tuple[float, dict]] = []
            for c in all_scored:
                ind = c["ind"]
                base_score = _final_score(ind, mode, horizon)
                # 마켓 레짐 보정 (강세: +5, 약세: -8)
                adj_score = max(0.0, min(100.0, base_score + regime_adjust))
                scored_combo.append((adj_score, base_score, c))
            scored_combo.sort(key=lambda x: x[0], reverse=True)

            # 섹터 다양성 — 같은 섹터 최대 N종목 (편중 방지)
            _MAX_PER_SECTOR = {"conservative": 2, "balanced": 3, "aggressive": 4}.get(mode, 3)
            _sector_counts: dict[str, int] = {}

            # BEAR: 보수/균형형도 노출 자체를 줄인다 (완전차단은 아니지만 소수 예외 셋업만)
            top_n_effective = 4 if regime_type == "BEAR" else TOP_N

            count = 0
            for adj_score, base_score, c in scored_combo:
                if count >= top_n_effective:
                    break
                # 최소 점수 필터 (레짐별)
                if adj_score < min_score_global:
                    regime_filtered += 1
                    stages["REGIME_SCORE_FLOOR"] += 1
                    continue

                sym = c["symbol"]
                current = c["current"]
                ind = c["ind"]
                primary_mode, primary_horizon, profile_reason = _primary_profile(ind)
                if (mode, horizon) != (primary_mode, primary_horizon):
                    stages["PROFILE_MISMATCH"] += 1
                    continue

                # ── 7중 필터 (v3: 정확도 최적화) ──────────────────────────
                _ma5 = ind.get("ma5"); _ma20 = ind.get("ma20"); _ma60 = ind.get("ma60")
                _rsi = ind.get("rsi14")
                _vr  = ind.get("volumeRatio20")
                _d20 = ind.get("distanceToMa20")
                _atr14 = ind.get("atr14")
                _bull5 = ind.get("bullRatio5", 0.0)

                # 필터 A: MA 추세 확인 — 완전 정배열 OR (MA5>MA20 + MA60 낙폭 -10% 이내)
                # 완전 정배열 요구 시 추천 수 급감 → 눌림목 후 반등 중인 종목도 포함
                _ma_full_align = _ma5 and _ma20 and _ma60 and _ma5 > _ma20 > _ma60
                _ma_partial = (_ma5 and _ma20 and _ma5 > _ma20 and
                               _ma60 and _ma20 > _ma60 * 0.90)  # MA20이 MA60의 90% 이상
                if not (_ma_full_align or _ma_partial):
                    stages["MA_TREND"] += 1
                    continue

                # 필터 B: RSI 구간 — mode별 차등 (완화)
                _rsi_lo = {"conservative": 38, "balanced": 35, "aggressive": 30}.get(mode, 35)
                _rsi_hi_default = {"conservative": 72, "balanced": 75, "aggressive": 78}.get(mode, 75)
                # 팩터 회귀 기반 조정값 적용 (factor_filter_adjuster.py 생성)
                _rsi_hi = float(_FACTOR_ADJ.get(f"rsi_upper_{mode}", _rsi_hi_default))
                if _rsi is None or not (_rsi_lo <= _rsi <= _rsi_hi):
                    stages["RSI_RANGE"] += 1
                    continue

                # 필터 C: 거래량 — mode별 최소 비율 (당일 제외 VR 기준)
                _min_vr_default = {"conservative": 0.7, "balanced": 0.5, "aggressive": 0.3}.get(mode, 0.5)
                _min_vr = float(_FACTOR_ADJ.get(f"min_vr_{mode}", _min_vr_default))
                if _vr is None or _vr < _min_vr:
                    stages["VOLUME"] += 1
                    continue

                # 필터 D: 이격도 — horizon별 허용 범위
                _d20_max_default = {"short": 10, "swing": 12, "mid": 15}.get(horizon, 12)
                _d20_max = float(_FACTOR_ADJ.get(f"d20_max_{horizon}", _d20_max_default))
                _d20_min = {"short": -12, "swing": -18, "mid": -22}.get(horizon, -18)
                if _d20 is None or _d20 > _d20_max or _d20 < _d20_min:
                    stages["MA20_DISTANCE"] += 1
                    continue

                # 필터 E: 손익비 — horizon별 ATR 배수로 계산
                _stop_mult_e = {"short": 1.2, "swing": 1.5, "mid": 2.0}.get(horizon, 1.5)
                _tgt_mult_e  = {"short": 2.8, "swing": 4.5, "mid": 5.5}.get(horizon, 4.5)
                if _atr14 and _atr14 > 0 and current > 0:
                    _pre_rr = _tgt_mult_e / _stop_mult_e  # RR = target_mult/stop_mult (항상 2.0+)
                    if _pre_rr < 2.0:
                        stages["RISK_REWARD"] += 1
                        continue

                # 필터 F: 양봉 품질 — 최근 5일 중 최소 비율 (하락 추세 종목 제거)
                _min_bull = {"conservative": 0.4, "balanced": 0.4, "aggressive": 0.2}.get(mode, 0.4)
                if _bull5 < _min_bull:
                    stages["BULL_CANDLE_QUALITY"] += 1
                    continue

                # 필터 G: 과도한 갭업 제거 (추격 방지)
                _gap = ind.get("gapUpPct")
                if _gap and _gap >= 12.0:
                    stages["GAP_CHASE_RISK"] += 1
                    continue

                # 필터 H: 섹터 다양성 — 같은 섹터 최대 _MAX_PER_SECTOR 종목
                _sec = sector_map.get(sym, sector_map.get(sym.lstrip("0"), "Unknown")) or "Unknown"
                if _sector_counts.get(_sec, 0) >= _MAX_PER_SECTOR:
                    stages["SECTOR_LIMIT"] += 1
                    continue
                # ─────────────────────────────────────────────────────────

                entry, stop, target, ev, decision, wr_prob, wr_samples, wr_measured = _price_band(
                    adj_score, current, mode, horizon, ind, market="kr"
                )

                # EV 음수 필터링 (보수형은 엄격, 균형/공격은 경고만)
                if ev is not None and ev < 0:
                    if mode == "conservative":
                        ev_filtered += 1
                        stages["NEGATIVE_EV"] += 1
                        continue
                    decision = "기다림"

                # 타이밍 상세
                _, timing_label, timing_reason = _decide_timing(adj_score, ind, mode, horizon, ev)

                # A-1: 뉴스/공시 감성 점수 반영
                news_penalty = news_sentiment.get(sym, news_sentiment.get(sym.lstrip("0"), 0.0))

                # A-3: 기관/외국인 수급 점수 반영
                supply_adjust, supply_label = _supply_score_adjust(sym, supply_data)

                # 최종 조정 점수 (뉴스 감점 + 수급 가산)
                adj_score_final = max(0.0, min(100.0, adj_score - news_penalty + supply_adjust))

                # 자가보정 루프: 검증된 승률(wr_prob)을 표본수 가중치로 confidence에 자동 반영
                # 표본 100건 이상이면 가중치 최대(1.0), 그 미만은 선형 축소 → 초기엔 영향 미미, 누적될수록 신뢰
                wr_weight = min(wr_samples / 100.0, 1.0)
                if wr_weight > 0:
                    wr_score_equiv = (wr_prob - 0.5) * 200.0  # 0.35~0.65 → -30~+30
                    adj_score_final = max(0.0, min(100.0, adj_score_final + wr_score_equiv * wr_weight * 0.3))

                # A-2: 저평가 성장주 — DART 데이터 우선, fallback → v93 company
                dart_row = dart_data.get(sym) or dart_data.get(sym.lstrip("0"))
                if dart_row:
                    is_undervalued, fin_reason = _peg_tag(dart_row)
                    # DART에서 ROE도 업데이트
                    if dart_row.get("roe") is not None:
                        ind["roe"] = dart_row["roe"]
                else:
                    is_undervalued, fin_reason = _is_undervalued_growth(sym, fin_data)

                sub = _sub_scores(ind)
                tags_list = []
                if _ma_convergence(ind) and (not ind.get("rsi14") or ind["rsi14"] < 75):
                    tags_list.append("이격도수렴")
                d20 = ind.get("distanceToMa20")
                rsi = ind.get("rsi14")
                if d20 and -8 <= d20 <= 3 and (not rsi or rsi < 80):
                    tags_list.append("눌림목매수")
                if supply_label:
                    tags_list.append(supply_label)
                if is_undervalued:
                    tags_list.append("저평가성장주")
                vr = ind.get("volumeRatio20")
                if vr and vr >= 1.5:
                    tags_list.append("거래대금증가")
                mom5 = ind.get("recentMomentum5")
                mom20 = ind.get("recentMomentum20")
                if (mom5 and mom5 > 3) or (mom20 and mom20 > 8):
                    tags_list.append("모멘텀강세")
                if news_penalty >= 10.0:
                    tags_list.append("공시주의")
                if not tags_list:
                    tags_list.append("안정형")
                tags = " | ".join(tags_list)

                # Self-Correction v2 적용 (7-F)
                _corr_applied = False
                _corr_confidence = 0.0
                _corr_summary = ""
                _corr_version = 0
                _raw_entry, _raw_stop, _raw_target = entry, stop, target
                _raw_model_score = adj_score_final
                _raw_score_components = {
                    "upsideScore": sub["upsideScore"],
                    "momentumScore": sub["momentumScore"],
                    "riskScore": sub["riskScore"],
                    "entryScore": sub["entryScore"],
                    "rrScore": sub["rrScore"],
                    "qualityScore": sub["qualityScore"],
                }
                try:
                    import sys as _sys, os as _os
                    _backend = _os.path.join(_os.path.dirname(__file__), "..", "mone-web-app", "backend")
                    if _backend not in _sys.path:
                        _sys.path.insert(0, _backend)
                    from app.engine.self_correction_v2 import apply_correction as _apply_corr
                    _corr = _apply_corr(_raw_score_components, entry, target, stop, "kr", mode, horizon)
                    if _corr.get("correctionApplied"):
                        entry  = int(_corr["adjustedEntry"])
                        target = int(_corr["adjustedTarget"])
                        stop   = int(_corr["adjustedStop"])
                        _corr_applied = True
                    _corr_confidence = _corr.get("correctionConfidence", 0.0)
                    _corr_summary = _corr.get("correctionSummary", "")
                    _corr_version = _corr.get("appliedCorrectionVersion", 0)
                except Exception:
                    pass

                rr = round((target - entry) / max(entry - stop, 1), 2) if stop < entry else None
                rank_score = adj_score_final
                ev_negative = ev is not None and ev < 0
                ma_conv = _ma_convergence(ind)
                fin_info = fin_data.get(sym) or fin_data.get(sym.lstrip("0")) or {}
                supply_info = supply_data.get(sym) or supply_data.get(sym.lstrip("0")) or {}
                setup = setup_score(
                    ind, supply_row=supply_info or None, sector_lead_gap=ind.get("sectorLeadGap"),
                    dart_row=dart_row, news_penalty=news_penalty,
                )
                setup_bucket, setup_reason = recommendation_bucket(ind, setup)
                # 2026-06-29 검증: US에서는 약하지만 일관된 양의 신호(Spearman +0.05, 분위별
                # 단조증가) 확인됐지만 KR은 신호 없음(거의 0, high 분위가 mid보다도 못함) —
                # docs/validation/momentum_continuation_score_validation_{kr,us}.json 참고.
                # KR도 일단 표시는 하되(추세정렬/거래량 등 객관적 사실이라 보여주는 것 자체는
                # 무해함), "검증된 신호"라고 부르지 않는다.
                momentum = momentum_continuation_score(
                    ind, supply_row=supply_info or None, sector_lead_gap=ind.get("sectorLeadGap"),
                )
                row = {
                    "market": "kr",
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
                    # 대기 관찰용 예상 진입가 (현재가보다 1~3% 낮은 수준)
                    "expectedEntryPrice": _fmt_krw(round(current * 0.98)) if decision == "대기 관찰" else "",
                    "newEntryDecision": "조건부 진입" if adj_score_final >= 55 and not ev_negative else "대기",
                    "holderDecision": "보유자는 목표가·손절가 대응",
                    "buyTiming": "조건부 매수 등록" if decision == "오늘 진입" else "기준가 도달 대기",
                    "sellTiming": "목표가 도달 시 분할익절 / 손절가 이탈 시 종료 / 보유기간 종료 시 재검토",
                    "entry": _fmt_krw(entry),
                    "stop":  _fmt_krw(stop),
                    "target": _fmt_krw(target),
                    "rawEntry": _raw_entry,
                    "rawStop": _raw_stop,
                    "rawTarget": _raw_target,
                    "rawModelScore": round(_raw_model_score, 4),
                    "scoreComponentsJson": json.dumps(_raw_score_components, ensure_ascii=True, sort_keys=True),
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
                    "modelScore": round(adj_score_final, 1),
                    "expectedPrice": _fmt_krw(round(current * (1 + (adj_score_final/100 - 0.5) * 0.1))),
                    "opportunityScore": round(sub["upsideScore"] * 0.6 + sub["momentumScore"] * 0.4, 1),
                    "entryScore": round(sub["entryScore"], 1),
                    "riskScore": round(sub["riskScore"], 1),
                    "eventRiskScore": round(news_penalty, 1),
                    "newsReliabilityScore": round(50 - news_penalty, 1),
                    "newsRiskPenalty": round(news_penalty, 1),
                    "newsSentimentSource": "keyword" if news_sentiment.get(sym) is not None else "none",
                    "finalRankScore": round(adj_score_final, 1),
                    "finalScore": round(adj_score_final, 1),
                    "baseScore": round(base_score, 1),
                    "upsideScore": sub["upsideScore"],
                    "momentumScore": sub["momentumScore"],
                    "rrScore": sub["rrScore"],
                    "qualityScore": sub["qualityScore"],
                    "expectedValue": ev if ev is not None else "",
                    "evNegative": ev_negative,
                    "rrActual": rr if rr is not None else "",
                    "maConvergence": ma_conv,
                    # 재무 데이터 (DART 우선, v93 fallback)
                    "roe": dart_row.get("roe", "") if dart_row else fin_info.get("roe", ""),
                    "per": dart_row.get("per", "") if dart_row else fin_info.get("per", ""),
                    "pbr": dart_row.get("pbr", "") if dart_row else fin_info.get("pbr", ""),
                    "peg": dart_row.get("peg", "") if dart_row else "",
                    "debtRatio": dart_row.get("debt_ratio", "") if dart_row else "",
                    "operatingMargin": dart_row.get("operating_margin", "") if dart_row else "",
                    "revenueGrowth": dart_row.get("revenue_growth", "") if dart_row else "",
                    "epsGrowth": dart_row.get("eps_growth", "") if dart_row else "",
                    "finValueScore": dart_row.get("value_score", fin_info.get("value_score", "")) if dart_row else fin_info.get("value_score", ""),
                    "finGrowthScore": dart_row.get("growth_score", fin_info.get("growth_score", "")) if dart_row else fin_info.get("growth_score", ""),
                    "finQualityScore": dart_row.get("quality_score", "") if dart_row else "",
                    "isUndervaluedGrowth": is_undervalued,
                    "finReason": fin_reason,
                    # 섹터
                    "sector": sector_map.get(sym, sector_map.get(sym.lstrip("0"), "")),
                    # 수급 데이터
                    "instBuy5d": supply_info.get("inst5d", ""),
                    "foreignBuy5d": supply_info.get("foreign5d", ""),
                    "supplySignal": supply_info.get("signal", "NEUTRAL"),
                    "supplyScoreAdj": supply_adjust,
                    "surgeLabel": tags,
                    "eventBadges": " | ".join(filter(None, [
                        "EV음수" if ev_negative else "",
                        "이격도수렴" if ma_conv else "",
                        supply_label if supply_label else "",
                        "저평가성장주" if is_undervalued else "",
                        "공시주의" if news_penalty >= 10 else "",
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
                    "dataStatus": "NORMAL" if c["price_source"] == "kis" else "PARTIAL",
                    "priceSource": c["price_source"],
                    "currentPrice": current,
                    "generatedAt": now,
                    # Self-Correction v2 메타데이터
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
                    # Momentum Continuation Score — setup_score와 반대 철학("이미 움직이지만
                    # 건강하게 계속 갈 후보"). US만 검증됨(docs/validation/ 참고), KR은 참고용.
                    "momentumContinuationScore": momentum["totalScore"],
                    "trendStrengthScore": momentum["trendStrengthScore"],
                    "relativeStrengthScore": momentum["relativeStrengthScore"],
                    "nearHighScore": momentum["nearHighScore"],
                    "volumeConfirmationScore": momentum["volumeConfirmationScore"],
                    "sectorLeaderScore": momentum["sectorLeaderScore"],
                    "supplyContinuationScore": momentum["supplyContinuationScore"],
                }
                _sector_counts[_sec] = _sector_counts.get(_sec, 0) + 1
                rows_out.append(row)
                count += 1

            # 섹터 집중도 경고
            sector_check = _sector_concentration([r["symbol"] for r in rows_out], sector_map)
            if sector_check["warning"]:
                print(f"    [WARN] Sector concentration: {sector_check['topSector']} {sector_check['topPct']}%")

            key = f"{mode}_{horizon}"
            # 데이터가 정상 로드된 완결 실행(all_scored 있음)에서 0건이면 = "오늘 이 조합엔 후보 없음"이므로
            # 옛 파일을 보존하지 말고 비운다(force=True). 안 그러면 약세장 등으로 0건일 때 과거 시점의
            # stale 기준가 추천이 그대로 서빙됨(BEAR aggressive는 이미 force=True로 처리). 단 데이터 로드
            # 자체가 실패(all_scored 비었음)면 보존해 안전망 유지.
            _write_force = bool(all_scored)
            out_path = REPORTS / f"mone_v36_final_recommendations_kr_{mode}_{horizon}.csv"
            _write_csv(out_path, rows_out, force=_write_force)
            results[key] = len(rows_out)
            filter_stages[key] = {**stages, "PUBLISHED": len(rows_out),
                                  "NOT_REACHED_AFTER_LIMIT": len(scored_combo) - len(rows_out) - sum(stages.values())}
            print(f"  [{mode:12s}/{horizon:5s}] {len(rows_out):2d}종목 → {out_path.name}")

            # trade_validation 파일도 생성
            tv_path = REPORTS / f"mone_v36_final_trade_validation_kr_{mode}_{horizon}.csv"
            tv_rows = [{**r, "validationStatus": "PENDING", "validationDate": ""} for r in rows_out]
            _write_csv(tv_path, tv_rows, force=_write_force)

    # 상태 파일 업데이트
    scan_coverage = _configured_scan_coverage(ohlcv_all)
    status = {
        "generatedAt": now,
        "source": "ohlcv_quant_scanner",
        "symbols": len(ohlcv_all),
        "kisSymbols": len(kis_prices),
        "newsSentimentSymbols": len(news_sentiment),
        "financialSymbols": len(fin_data) // 2,
        "supplySymbols": len(supply_data) // 2,
        "scanCoverage": scan_coverage,
        "marketRegime": regime,
        "evFiltered": ev_filtered,
        "regimeFiltered": regime_filtered,
        "results": results,
        "filterStages": filter_stages,
    }
    (REPORTS / "kr_recommendation_gen_status.json").write_text(
        json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    total = sum(results.values())
    print(f"[{now}] 완료: {total}건 생성 (EV음수 제외 {ev_filtered}건, 레짐필터 {regime_filtered}건)")
    return status


if __name__ == "__main__":
    generate_recommendations()
